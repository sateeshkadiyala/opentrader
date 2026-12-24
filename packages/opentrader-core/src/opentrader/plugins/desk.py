"""The desk: which plugins are on it.

The desk is the workspace a session runs in. `~/.opentrader/desk.toml` lists the plugins on
it, by id (`opentrader plugins` shows them):

```toml
plugins = ["alpaca", "csv", "email", "paper", "starter", "yfinance"]
```

With no file every installed plugin is on, which is how opentrader worked before desks had a
file. Once there is one, only the plugins it lists are on, so a package installed later stays
off until it is added (`opentrader plugins enable ID`, or Add to desk in the Marketplace):
installing a package never runs its code by itself. Your own files (Yours) are always on.

A plugin that is off is never imported. Its connectors aren't loaded, and opening one says
which plugin to turn on; its playbooks, skills and teams aren't offered. That is enforced
where connectors and the library are loaded (`connector_filter`, `library_filter`), not in a
page or a menu.

A desk file that can't be read stops whatever needs it with an error, rather than turning
every plugin on.
"""

from __future__ import annotations

import os
import tempfile
import threading
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO, Any

from ..core.paths import replace_file
from ..playbooks.extras import SUFFIX as FILE_KINDS
from .host import (
    SHIPPED_DIR,
    YOURS,
    PackageSource,
    pack_id,
    package_ids,
    package_manifest,
)
from .manifest import PLUGIN_ID, ManifestError, read_manifest

DESK_FILE = "desk.toml"
HEADER = (
    "# The plugins on this desk. Only these load; one installed later stays off until you\n"
    "# add it with `opentrader plugins enable ID` or Add to desk in the Marketplace.\n"
)


_THREADS = threading.Lock()  # the web UI serves in threads, and flock is per process
LOCK_FILE = ".desk.lock"


@contextmanager
def desk_lock(home: Path) -> Iterator[None]:
    """Hold this desk for one read, change and write of desk.toml, against other threads and
    other opentrader processes (the CLI and the web UI at once), so two switches can't undo
    each other. A sidecar file is locked, since desk.toml itself is replaced on every write."""
    with _THREADS:
        home.mkdir(parents=True, exist_ok=True)
        with open(home / LOCK_FILE, "a+", encoding="utf-8") as fh:
            _lock(fh)
            try:
                yield
            finally:
                _unlock(fh)


def _lock(fh: IO[str]) -> None:
    try:
        import fcntl
    except ImportError:  # Windows
        import msvcrt

        fh.seek(0)  # every process locks the same first byte
        # LK_LOCK retries for about 10 seconds, then raises OSError
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)  # type: ignore[attr-defined]
        return
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)


def _unlock(fh: IO[str]) -> None:
    try:
        import fcntl
    except ImportError:  # Windows
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
        return
    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class DeskFileError(Exception):
    """desk.toml is there but can't be used. Nothing that needs plugins runs until it's fixed."""


@dataclass(frozen=True)
class DeskFile:
    plugins: frozenset[str] | None = None  # None: no file, so every installed plugin is on

    def has(self, plugin_id: str) -> bool:
        return plugin_id == YOURS or self.plugins is None or plugin_id in self.plugins


def desk_path(home: Path) -> Path:
    return home / DESK_FILE


def read_desk(home: Path | None) -> DeskFile:
    """This desk's plugins. No home or no file: every plugin is on."""
    if home is None:
        return DeskFile()
    path = desk_path(home)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return DeskFile()
    except (OSError, UnicodeDecodeError) as exc:
        raise DeskFileError(f"{path} can't be read ({exc}); fix or remove it") from None
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise DeskFileError(f"{path} is not valid TOML ({exc}); fix or remove it") from None
    unknown = set(data) - {"plugins"}
    if unknown:
        raise DeskFileError(f"{path}: unknown keys {', '.join(sorted(unknown))}")
    plugins = data.get("plugins")
    if not isinstance(plugins, list) or not all(isinstance(p, str) for p in plugins):
        raise DeskFileError(f'{path}: plugins must be a list of plugin ids, such as ["paper"]')
    bad = [p for p in plugins if not PLUGIN_ID.fullmatch(p)]
    if bad:
        raise DeskFileError(f"{path}: {bad[0]!r} is not a plugin id")
    return DeskFile(frozenset(plugins))


def write_desk(home: Path, desk: DeskFile, installed: Iterable[str]) -> Path:
    """Save the desk. A desk with no file yet starts from every installed plugin, so writing
    one never turns anything off by itself."""
    plugins = sorted(set(installed) if desk.plugins is None else desk.plugins)
    plugins = [p for p in plugins if p != YOURS]
    path = desk_path(home)
    home.mkdir(parents=True, exist_ok=True)
    body = HEADER + "plugins = [" + ", ".join(f'"{p}"' for p in plugins) + "]\n"
    fd, tmp = tempfile.mkstemp(prefix=".desk-", suffix=".tmp", dir=home)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def switch(desk: DeskFile, plugin_id: str, on: bool, installed: Iterable[str]) -> DeskFile:
    """The desk with `plugin_id` turned on or off."""
    current = set(installed) if desk.plugins is None else set(desk.plugins)
    if on:
        current.add(plugin_id)
    else:
        current.discard(plugin_id)
    return DeskFile(frozenset(current))


# -- what the loaders skip -------------------------------------------------------------------


@dataclass(frozen=True)
class Off:
    """What a desk turns off, worked out from manifests and metadata alone (nothing is
    imported), for the connector registry and the library loaders to skip."""

    distributions: Mapping[str, str] = field(default_factory=dict)  # dist name: plugin id
    connectors: Mapping[str, str] = field(default_factory=dict)  # connector id: plugin id
    builtin_library: str | None = None  # the plugin id, when the built-in library is off
    pack_paths: Mapping[str, str] = field(default_factory=dict)  # "playbooks/x": plugin id

    def skips(self, ep: Any) -> bool:
        """Whether an entry point belongs to a plugin that is off: it isn't loaded."""
        dist = getattr(ep, "dist", None)
        return dist is not None and dist.name in self.distributions

    def plugin_of(self, kind_dir: str, name: str) -> str | None:
        """The off pack that installed `kind_dir/name` in your folder, if any."""
        if kind_dir in ("teams", "desks"):
            for d in ("teams", "desks"):
                if (p := self.pack_paths.get(f"{d}/{name}.toml")) is not None:
                    return p
            return None
        if kind_dir == "mcp":
            return self.pack_paths.get(f"mcp/{name}.toml")
        if kind_dir in FILE_KINDS:  # commands/NAME.md, watchlists/NAME.toml, ...
            return self.pack_paths.get(f"{kind_dir}/{name}{FILE_KINDS[kind_dir]}")
        return self.pack_paths.get(f"{kind_dir}/{name}")


def what_is_off(
    desk: DeskFile,
    packages: Sequence[PackageSource],
    packs: Mapping[str, Mapping[str, Any]] = {},  # noqa: B006 - read only
    shipped_dir: Path = SHIPPED_DIR,
) -> Off:
    if desk.plugins is None:
        return Off()
    connectors: dict[str, str] = {}
    builtin_library = None
    shipped_connectors: set[str] = set()
    for path in sorted(shipped_dir.glob("*.toml")):
        try:
            manifest = read_manifest(path)
        except ManifestError:
            continue  # the host reports it
        shipped_connectors |= {c.id for c in manifest.connectors}
        if desk.has(manifest.id):
            continue
        connectors.update({c.id: manifest.id for c in manifest.connectors})
        if manifest.library is not None:
            builtin_library = manifest.id
    distributions: dict[str, str] = {}
    ids = package_ids(packages, shipped_dir)
    for source in packages:
        found = package_manifest(source)
        pid = ids[source.distribution]
        if desk.has(pid):
            continue
        distributions[source.distribution] = pid
        names = {c.id for c in found.connectors} if found is not None else set()
        # an entry point is named for its connector; that covers packages with no manifest
        names |= set(source.entry_points)
        # a package can't claim a connector that ships with opentrader: that one stays
        connectors.update({name: pid for name in names - shipped_connectors})
    pack_paths: dict[str, str] = {}
    for name, entry in packs.items():
        pid = pack_id(name)
        if desk.has(pid):
            continue
        for rel in entry.get("paths", []) or []:
            parts = PurePosixPath(str(rel)).parts
            if len(parts) == 2:
                pack_paths["/".join(parts)] = pid
    return Off(distributions, connectors, builtin_library, pack_paths)
