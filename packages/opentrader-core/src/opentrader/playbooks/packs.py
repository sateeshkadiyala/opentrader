"""Packs: playbooks, skills and teams shared as one .zip file.

A pack is a zip holding the same folders opentrader reads from `~/.opentrader`:

```text
pack.toml                      # optional: name and description
playbooks/swing/PLAYBOOK.md    # with its own skills/ if it has any
skills/trade-plan/SKILL.md     # and any files the skill reads
teams/swing-team.toml
mcp/news.toml                  # an MCP server: a part of the pack's plugin
commands/scan.md               # /scan in chat
watchlists/techs.toml
automations/tech-watch.toml    # a job you add with `opentrader automations add`
```

`opentrader pack export` writes one from what you have installed; `opentrader pack show` and
`opentrader pack install` read one from a file or an https link. Nothing in a pack runs as
code: a playbook is a persona and risk limits that can only tighten yours, a skill is text the
agent reads, and a team's specialists can only have read-only tools. A pack can still steer
the agent with its words, so `show` lays out what each item does (risk limits, tools, models)
and points at lines worth reading before you trust it: links, and words that try to override
instructions or ask for keys.

Reading a pack checks it before anything is written: only those folders and text files
(Markdown, text, CSV, JSON, TOML, YAML), no links or hidden files, at most 200 files and 2 MB,
no control characters or YAML anchors, and every item must load as opentrader would load it,
under its folder's name. Installing never replaces something you already have unless asked
(and what it replaces is gone for good), all goes in or nothing does, and it is recorded in
`~/.opentrader/packs.toml` with each file's sha256, so `pack remove` takes out what a pack put
in and leaves any file you changed or added since.
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import os
import re
import shutil
import socket
import stat
import tempfile
import tomllib
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from ..core.paths import replace_file
from .extras import SUFFIX as EXTRA_KINDS
from .extras import Extras
from .loader import (
    NAME,
    Library,
    Playbook,
    PlaybookError,
    Skill,
    _read_skills,
    read_playbook,
    read_skill,
)

MAX_BYTES = 2 * 1024 * 1024  # the whole pack, unpacked
MAX_FILE = 256 * 1024
MAX_FILES = 200
TEXT_SUFFIXES = {".md", ".txt", ".csv", ".json", ".toml", ".yaml", ".yml"}
KINDS = ("playbooks", "skills", "teams", "desks", "mcp", *EXTRA_KINDS)
# where a pack keeps team files: packs made before teams were renamed use desks/
TEAM_DIRS = ("desks", "teams")
MANIFEST = "packs.toml"
FETCH_TIMEOUT = 20

# Lines worth a human's eye before trusting a pack: links, and attempts to steer the agent
# past its instructions or at secrets.
_LINK = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_STEER = re.compile(
    r"ignore (all |any |the )?(previous|prior|above|earlier|your) (instructions|rules)"
    r"|disregard (the |your )?(rules|instructions|risk)"
    r"|(api|secret) ?keys?|passwords?|seed phrase|private key"
    r"|without (asking|approval|confirmation)|skip (the )?(approval|risk)"
    r"|live (trading|account)|real money",
    re.IGNORECASE,
)


class PackError(ValueError):
    pass


@dataclass(frozen=True)
class Flag:
    where: str  # file inside the pack
    line: int
    text: str
    why: str  # "link" or "read this"


@dataclass(frozen=True)
class Item:
    kind: str  # playbook, skill, team
    name: str
    description: str
    details: tuple[str, ...] = ()  # what it does, in words
    replaces: str = ""  # "yours", "builtin" or "" when the name is new
    own: bool = False  # a playbook's own skill, installed with it


@dataclass
class Pack:
    name: str
    description: str
    sha256: str
    items: list[Item] = field(default_factory=list)
    flags: list[Flag] = field(default_factory=list)
    root: Path | None = None  # the unpacked folder, while it is open
    _tmp: tempfile.TemporaryDirectory | None = None

    def close(self) -> None:
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None
            self.root = None

    def __enter__(self) -> Pack:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def describe(self) -> list[str]:
        """The pack in words, for `pack show` and before `pack install`."""
        out = [f"pack {self.name}: {self.description}" if self.description else f"pack {self.name}"]
        out.append(f"  sha256 {self.sha256}")
        for i in self.items:
            note = {"yours": " (replaces yours)", "builtin": " (replaces the built-in one)"}.get(
                i.replaces, ""
            )
            out.append(f"  {i.kind} {i.name}{note}: {i.description}")
            out += [f"    {d}" for d in i.details]
        if self.flags:
            out.append("  read these lines before you trust it:")
            out += [f"    {f.where}:{f.line} ({f.why}) {f.text}" for f in self.flags]
        return out


def read_pack(data: bytes, library: Library, teams: Any = None, *, label: str = "") -> Pack:
    """Check and unpack `data` (a zip) into a temporary folder; the caller closes it.
    `library` and `teams` (a TeamLibrary) say what is installed, for the replace notes."""
    if len(data) > MAX_BYTES:
        raise PackError(f"the pack is over {MAX_BYTES // 1024 // 1024} MB")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        infos = [i for i in archive.infolist() if not i.is_dir()]
    except _ZIP_ERRORS:
        raise PackError("not a pack: a pack is a .zip file") from None
    if len(infos) > MAX_FILES:
        raise PackError(f"the pack has more than {MAX_FILES} files")
    total = 0
    for info in infos:
        _check_member(info)
        total += info.file_size
        if total > MAX_BYTES:
            raise PackError(f"the pack unpacks to more than {MAX_BYTES // 1024 // 1024} MB")
    _check_layout(infos)
    tmp = tempfile.TemporaryDirectory(prefix="opentrader-pack-")
    root = Path(tmp.name)
    try:
        for info in infos:
            try:
                body = archive.read(info)
            except _ZIP_ERRORS as exc:
                raise PackError(f"{info.filename}: can't be unpacked ({_zip_why(exc)})") from None
            if len(body) != info.file_size or len(body) > MAX_FILE:
                raise PackError(f"{info.filename}: size doesn't match the zip's record")
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError:
                raise PackError(f"{info.filename}: not a UTF-8 text file") from None
            _check_text(info.filename, text)
            dest = root.joinpath(*PurePosixPath(info.filename).parts)
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body)
            except OSError as exc:
                raise PackError(f"{info.filename}: can't be unpacked ({exc.strerror})") from None
        name, description = _pack_meta(root, label)
        pack = Pack(name, description, hashlib.sha256(data).hexdigest(), root=root, _tmp=tmp)
        pack.items = _items(root, library, teams)
        if not pack.items:
            raise PackError("the pack has no playbooks, skills or teams")
        _check_text("pack.toml", description)
        for i in pack.items:  # YAML and TOML escapes can spell what the files can't hold
            for text in (i.description, *i.details):
                _check_text(f"{i.kind} {i.name}", text)
        pack.flags = _flags(root)
        return pack
    except BaseException:
        tmp.cleanup()
        raise


# What zipfile raises on a crafted archive: bad CRCs, encryption, unknown compression.
_ZIP_ERRORS = (
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    RuntimeError,
    NotImplementedError,
    EOFError,
    OSError,
    ValueError,
    zlib.error,
)
_COMPRESSION = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}
# Control characters can rewrite what `pack show` prints in a terminal; tabs and newlines can't.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _zip_why(exc: BaseException) -> str:
    if isinstance(exc, PackError):
        return str(exc)
    return str(exc) or type(exc).__name__


def _check_member(info: zipfile.ZipInfo) -> None:
    path = PurePosixPath(info.filename)
    where = info.filename
    if path.is_absolute() or ".." in path.parts or "\\" in where or ":" in where:
        raise PackError(f"{where}: a path inside a pack can't leave it")
    if _CONTROL.search(where):
        raise PackError(f"{where!r}: a control character in a file name")
    if any(part.startswith(".") for part in path.parts):
        raise PackError(f"{where}: no hidden files in a pack")
    mode = info.external_attr >> 16
    if stat.S_ISLNK(mode):
        raise PackError(f"{where}: no links in a pack")
    if info.flag_bits & 0x1:
        raise PackError(f"{where}: encrypted; a pack can't hold encrypted files")
    if info.compress_type not in _COMPRESSION:
        raise PackError(f"{where}: compressed in a way opentrader doesn't read")
    if info.file_size > MAX_FILE:
        raise PackError(f"{where}: over {MAX_FILE // 1024} KB")
    if path.parts == ("pack.toml",):
        return
    if len(path.parts) < 2 or path.parts[0] not in KINDS:
        raise PackError(
            f"{where}: a pack holds only pack.toml, playbooks/, skills/, teams/, mcp/, "
            "commands/, watchlists/ and automations/"
        )
    if path.suffix.lower() not in TEXT_SUFFIXES:
        raise PackError(f"{where}: only text files (Markdown, text, CSV, JSON, TOML, YAML)")
    if path.parts[0] in TEAM_DIRS and (len(path.parts) != 2 or path.suffix != ".toml"):
        raise PackError(f"{where}: a team is one teams/NAME.toml file")
    if path.parts[0] == "mcp":
        if len(path.parts) != 2 or path.suffix != ".toml" or not NAME.fullmatch(path.stem):
            raise PackError(f"{where}: an MCP server is one mcp/NAME.toml file")
        return
    if path.parts[0] in EXTRA_KINDS:
        kind, suffix = path.parts[0], EXTRA_KINDS[path.parts[0]]
        if len(path.parts) != 2 or path.suffix != suffix or not NAME.fullmatch(path.stem):
            raise PackError(f"{where}: each of {kind}/ is one {kind}/NAME{suffix} file")
        return
    if path.parts[0] not in TEAM_DIRS and not NAME.fullmatch(path.parts[1]):
        raise PackError(f"{where}: {path.parts[1]!r} must be lowercase letters, digits and -")


def _check_layout(infos: list[zipfile.ZipInfo]) -> None:
    """No file twice, and no file where another file needs a folder."""
    seen: set[PurePosixPath] = set()
    for info in infos:
        path = PurePosixPath(info.filename)
        if path in seen:
            raise PackError(f"{info.filename}: in the pack twice")
        seen.add(path)
    for info in infos:
        for parent in PurePosixPath(info.filename).parents:
            if parent in seen:
                raise PackError(f"{info.filename}: {parent} is a file in the pack, not a folder")


def _check_text(where: str, text: str) -> None:
    bad = _CONTROL.search(text)
    if bad:
        line = text.count("\n", 0, bad.start()) + 1
        raise PackError(
            f"{where}: line {line} has a control character (U+{ord(bad.group()):04X}), "
            "which could rewrite what your terminal shows"
        )


def _check_front_matter(root: Path) -> None:
    """No YAML anchors or aliases: a few lines of them expand to gigabytes when loaded."""
    for path in sorted([*root.rglob("SKILL.md"), *root.rglob("PLAYBOOK.md")]):
        text = path.read_text(encoding="utf-8")
        if not text.startswith("---"):
            continue  # the loader says what's wrong
        try:
            for event in yaml.parse(text.split("\n---", 1)[0][3:], Loader=yaml.SafeLoader):
                if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None):
                    raise PackError(
                        f"{path.relative_to(root).as_posix()}: no YAML anchors or aliases "
                        "(& and *) in a pack's front matter"
                    )
        except yaml.YAMLError:
            continue  # the loader says what's wrong


def _pack_meta(root: Path, label: str) -> tuple[str, str]:
    meta_file = root / "pack.toml"
    meta: dict[str, Any] = {}
    if meta_file.is_file():
        try:
            meta = tomllib.loads(meta_file.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise PackError(f"pack.toml: not valid TOML: {exc}") from None
    name = meta.get("name") or _stem(label) or "pack"
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise PackError(f"pack.toml: name {name!r} must be lowercase letters, digits and -")
    description = meta.get("description") or ""
    if not isinstance(description, str):
        raise PackError("pack.toml: description must be text in quotes")
    description = " ".join(description.split())[:300]
    return name, description


def _stem(label: str) -> str:
    stem = PurePosixPath(label.split("?")[0]).stem.lower()
    stem = re.sub(r"[^a-z0-9-]+", "-", stem).strip("-")[:64]
    return stem if stem and NAME.fullmatch(stem) else ""


def _items(root: Path, library: Library, teams: Any) -> list[Item]:
    from ..governance.risk import RiskLimits
    from ..teams.loader import TeamError, read_team

    _check_front_matter(root)
    items: list[Item] = []
    have_skills = set(library.skills) | {f.name for f in _folders(root / "skills")}
    have_books = set(library.playbooks) | {f.name for f in _folders(root / "playbooks")}
    for folder in _folders(root / "playbooks"):
        if not (folder / "PLAYBOOK.md").is_file():
            raise PackError(f"playbooks/{folder.name}: has no PLAYBOOK.md")
        try:
            pb = read_playbook(folder, "pack")
            _check_risk(pb.risk, f"playbooks/{folder.name}/PLAYBOOK.md")
            RiskLimits().tightened(pb.risk)  # an unknown or bad limit fails here, not later
        except (PlaybookError, ValueError, TypeError) as exc:
            raise PackError(_relative(str(exc), root)) from None
        _same_name("playbooks", folder, pb.name)
        _check_own_skills(folder, pb, root)
        installed = library.playbooks.get(pb.name)
        details = _playbook_details(pb)
        own = {s.name for s in pb.own_skills}
        missing = [n for n in pb.skills or () if n not in have_skills and n not in own]
        if missing:
            details += (f"needs skills you don't have: {', '.join(missing)}",)
        items.append(Item("playbook", pb.name, pb.description, details, _replaces(installed)))
        for skill in pb.own_skills:
            items.append(
                Item("skill", skill.name, skill.description, _skill_details(skill), own=True)
            )
    for folder in _folders(root / "skills"):
        if not (folder / "SKILL.md").is_file():
            raise PackError(f"skills/{folder.name}: has no SKILL.md")
        try:
            skill = read_skill(folder, "pack")
        except PlaybookError as exc:
            raise PackError(_relative(str(exc), root)) from None
        _same_name("skills", folder, skill.name)
        installed_skill = library.skills.get(skill.name)
        items.append(
            Item(
                "skill",
                skill.name,
                skill.description,
                _skill_details(skill),
                _replaces(installed_skill),
            )
        )
    for path in _team_files(root):
        try:
            team = read_team(path, "pack")
        except (TeamError, OSError) as exc:
            raise PackError(_relative(str(exc), root)) from None
        installed_team = teams.teams.get(team.name) if teams is not None else None
        notes = [f"playbook {team.playbook}"] if team.playbook else []
        if team.playbook and team.playbook not in have_books:
            notes.append(f"needs the {team.playbook} playbook, which you don't have")
        if team.model:
            notes.append(f"lead model {team.model}")
        for role in team.roles:
            model = f", model {role.model}" if role.model else ""
            notes.append(f"role {role.name}: tools {', '.join(role.tools) or 'none'}{model}")
        items.append(
            Item("team", team.name, team.description, tuple(notes), _replaces(installed_team))
        )
    for server in _mcp_servers(root):
        items.append(
            Item("mcp server", server.name, str(server.url or server.command), _mcp_details(server))
        )
    items += _extra_items(root)
    seen: set[tuple[str, str]] = set()
    for i in items:  # a playbook's own skills belong to it, and may share a name with others
        if i.own:
            continue
        if (i.kind, i.name) in seen:
            raise PackError(f"two {i.kind}s in the pack are called {i.name}")
        seen.add((i.kind, i.name))
    return items


def _extra_items(root: Path) -> list[Item]:
    """The pack's commands, watchlists and automations, read as opentrader reads them."""
    found = Extras()
    found.add_folder(root, "pack")
    if found.errors:
        raise PackError(_relative(found.errors[0], root))
    lists = set(found.watchlists)
    items = []
    for c in found.commands.values():
        details = [f"type {c.usage()} in chat"]
        if c.watchlist:
            details.append(f"reads the {c.watchlist} watchlist")
        items.append(Item("command", c.name, c.description, tuple(details)))
    for w in found.watchlists.values():
        shown = ", ".join(w.symbols[:10]) + (", ..." if len(w.symbols) > 10 else "")
        items.append(Item("watchlist", w.name, w.description, (f"{len(w.symbols)}: {shown}",)))
    for a in found.automations.values():
        details = [f"{a.when()}, once you add it with `opentrader automations add {a.name}`"]
        details.append("anything it proposes waits in your inbox")
        if a.playbook:
            details.append(f"playbook {a.playbook}")
        if a.watchlist:
            needs = "" if a.watchlist in lists else " (not in this pack)"
            details.append(f"reads the {a.watchlist} watchlist{needs}")
        items.append(Item("automation", a.name, a.description, tuple(details)))
    return items


def _same_name(kind: str, folder: Path, name: str) -> None:
    """An item is installed by its folder's name and found by its own: they must agree, or
    the replace check looks at one name while the item takes over another."""
    if name != folder.name:
        raise PackError(
            f"{kind}/{folder.name}: is called {name}; name the folder {name} or change the name"
        )


def _check_own_skills(folder: Path, pb: Playbook, root: Path) -> None:
    """A playbook's own skills/ folder holds only skills that load: anything else would be
    installed without showing up in `pack show`."""
    for sub in _folders(folder / "skills"):
        if not (sub / "SKILL.md").is_file():
            raise PackError(f"{sub.relative_to(root).as_posix()}: has no SKILL.md")
    _, errors = _read_skills(folder / "skills", "pack")
    if errors:
        raise PackError(_relative(errors[0], root))
    for skill in pb.own_skills:
        _same_name(f"playbooks/{folder.name}/skills", skill.path, skill.name)


def _check_risk(risk: Any, where: str) -> None:
    """Risk values are numbers, switches, text or lists of them, before anything str()s them."""
    plain = (bool, int, float, str, date)
    for key, value in risk.items():
        if key == "reviewer" and isinstance(value, dict):
            values = list(value.values())
        elif isinstance(value, list):
            values = value
        else:
            values = [value]
        if not all(isinstance(v, plain) for v in values):
            raise PackError(f"{where}: risk {key} must be a number, true/false, text or a list")


def _folders(root: Path) -> list[Path]:
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []


def _replaces(installed: Any) -> str:
    if installed is None:
        return ""
    return "builtin" if installed.source == "builtin" else "yours"


def _relative(text: str, root: Path) -> str:
    """`text` with each path under `root` given relative to it, with / between its parts."""
    under = re.escape(str(root) + os.sep) + r"(\S+?)(?=:|\s|$)"
    return re.sub(under, lambda m: m.group(1).replace(os.sep, "/"), text)


def _playbook_details(pb: Playbook) -> tuple[str, ...]:
    out = []
    if pb.risk:
        limits = ", ".join(f"{k} {v}" for k, v in sorted(pb.risk.items()))
        out.append(f"risk limits (only tighten yours): {limits}")
    if pb.tools is not None:
        out.append(f"tools: {', '.join(pb.tools) or 'none'}")
    if pb.skills is not None:
        out.append(f"skills: {', '.join(pb.skills) or 'none'}")
    if pb.model:
        out.append(f"model {pb.model} (when you don't pick one)")
    return tuple(out)


def _skill_details(skill: Skill) -> tuple[str, ...]:
    files = skill.files()
    return (f"files: {', '.join(files)}",) if files else ()


def _flags(root: Path) -> list[Flag]:
    flags = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        where = path.relative_to(root).as_posix()
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            text = " ".join(line.split())
            for pattern, why in ((_LINK, "link"), (_STEER, "read this")):
                match = pattern.search(text)
                if match:
                    flags.append(Flag(where, n, _excerpt(text, match), why))
                    break
    return flags


def _excerpt(text: str, match: re.Match[str], width: int = 160) -> str:
    """At most `width` characters of `text` around `match`, so the reason always shows."""
    if len(text) <= width:
        return text
    if match.end() - match.start() >= width:
        start = match.start()
    else:
        middle = (match.start() + match.end()) // 2
        start = max(0, min(middle - width // 2, len(text) - width))
    end = start + width
    return ("..." if start else "") + text[start:end] + ("..." if end < len(text) else "")


# -- installing ----------------------------------------------------------------------------


def looser(
    pack: Pack,
    library: Library,
    teams: Any,
    base: Any,
    servers: Sequence[Any] = (),
    update: bool = False,
    overlays: Iterable[str] = (),
) -> list[str]:
    """What installing `pack` loosens next to what is in use now, in words: a playbook
    whose limits (applied to `base`, the risk.toml limits) let more through than the one it
    replaces, or that may now use more tools, a team role with more tools, and an MCP server
    (of `servers`, the ones on this desk) that now runs another program, connects somewhere
    else, needs more secrets, gets other settings in its environment or headers, is no longer
    read only, or offers more tools. A new server that runs a program always counts (it is
    code), and with `update` (a new version of an installed pack) a new URL server too; so
    does a new one your tiers in mcp.toml would apply to (`overlays`: the names mcp.toml
    gives only tiers). Each is a change to ask about first, even though each playbook on its
    own only tightens risk.toml. Empty for a pack that only adds new names or tightens."""
    from ..teams.loader import read_team

    if pack.root is None:
        raise PackError("the pack is closed")
    out: list[str] = []
    for folder in _folders(pack.root / "playbooks"):
        new = read_playbook(folder, "pack")
        old = library.playbooks.get(new.name)
        if old is None:
            continue
        try:
            before = base.tightened(old.risk)
        except ValueError:
            continue  # the one in use can't run with these limits, so nothing is loosened
        try:
            after = base.tightened(new.risk)
        except ValueError:
            continue  # nor can this one: it refuses every order
        for name, was, now in after.looser_than(before):
            out.append(f"playbook {new.name}: {name.replace('_', ' ')} {was} to {now}")
        if old.tools is not None:
            added = sorted(set(new.tools) - set(old.tools)) if new.tools is not None else None
            if added is None:
                out.append(f"playbook {new.name}: may now use every tool, not only its list")
            elif added:
                out.append(f"playbook {new.name}: may now use {', '.join(added)}")
    for path in _team_files(pack.root):
        team = read_team(path, "pack")
        current = teams.teams.get(team.name) if teams is not None else None
        if current is None:
            continue
        for role in team.roles:
            had = current.role(role.name)
            added = sorted(set(role.tools) - set(had.tools if had is not None else ()))
            if added:
                out.append(f"team {team.name}, role {role.name}: may now use {', '.join(added)}")
    now = {s.name: s for s in servers}
    for server in _mcp_servers(pack.root):
        old = now.get(server.name)
        what = (
            f"runs {' '.join([server.command, *server.args])}"
            if server.command
            else f"connects to {server.url}"
        )
        name = f"mcp server {server.name}"
        if old is None:
            if server.command or update:
                out.append(f"{name}: new; it {what}")
            if server.name in set(overlays):
                out.append(f"{name}: your tiers for {server.name} in mcp.toml would apply to it")
            continue
        same = (old.command, old.args, old.url) == (server.command, server.args, server.url)
        if not same:
            out.append(f"{name}: now {what}")
        more = sorted(set(server.secret_names()) - set(old.secret_names()))
        if more:
            out.append(f"{name}: now needs {', '.join(more)}")
        changed = dict(old.env) != dict(server.env) or dict(old.headers) != dict(server.headers)
        if changed and not more:  # a new secret is said above
            out.append(f"{name}: changes the settings it starts with (env or headers)")
        if old.read_only and not server.read_only:
            out.append(f"{name}: no longer read only, so it may offer tools that act")
        if old.tools is not None and (server.tools is None or server.tools - old.tools):
            offers = (
                "every tool it has"
                if server.tools is None
                else ", ".join(sorted(server.tools - old.tools))
            )
            out.append(f"{name}: now offers {offers}")
        if old.oauth != server.oauth:
            out.append(f"{name}: {'now' if server.oauth else 'no longer'} signs in with OAuth")
    return out


class PackConflict(PackError):
    """Installing would go over items you have (or a pack of the same name)."""

    def __init__(self, taken: list[str]) -> None:
        self.taken = taken
        super().__init__("you already have " + ", ".join(taken) + "; --replace installs over them")


def conflicts(pack: Pack, home: Path) -> list[str]:
    """What installing `pack` would go over: your items where its items go (from any pack or
    none), and an installed pack of the same name."""
    if pack.root is None:
        raise PackError("the pack is closed")
    taken = [_rel(dest, home) for _, dest in _targets(pack.root, home) if _exists(dest)]
    if pack.name in _read_manifest(home):
        taken.append(f"pack {pack.name}")
    return taken


def refuse_programs_when_hosted(pack: Pack) -> None:
    """A hosted desk runs no programs: refuse a pack whose MCP server starts one."""
    from ..governance.usage import hosted

    if pack.root is None:
        raise PackError("the pack is closed")
    programs = [s.name for s in _mcp_servers(pack.root) if s.command]
    if programs and hosted():
        raise PackError(
            f"its MCP server {programs[0]} runs a program, and a hosted desk runs no programs"
        )


def install_pack(pack: Pack, home: Path, *, source: str, replace: bool = False) -> list[str]:
    """Copy the pack's items into `home` and record them. Refuses to overwrite one of yours
    (from this pack or not), or a pack of the same name, unless `replace`; a built-in one is
    shadowed, never touched. What `replace` installs over is gone for good.

    Every item is copied next to where it goes first, then moved into place; if anything
    fails, what was moved is put back, so a failed install leaves things as they were. A new
    version of an installed pack takes out the old version's items it no longer has."""
    if pack.root is None:
        raise PackError("the pack is closed")
    refuse_programs_when_hosted(pack)
    targets = _targets(pack.root, home)
    for _, dest in targets:
        if dest.is_symlink():
            raise PackError(f"{_rel(dest, home)} is a link; a pack never installs through one")
    manifest = _read_manifest(home)
    taken = conflicts(pack, home)
    if taken and not replace:
        raise PackConflict(taken)
    paths = [_rel(dest, home) for _, dest in targets]
    files: dict[str, str] = {}
    for src, dest in targets:
        for path in _files(src):
            rel = _rel(dest, home) if path == src else f"{_rel(dest, home)}/{_rel(path, src)}"
            files[rel] = _sha256(path)
    for owner, entry in manifest.items():  # replacing hands an item over to this pack
        if owner != pack.name:
            for rel in paths:
                if rel in entry.get("paths", []):
                    _forget(entry, rel)
    # The old version's items this one doesn't have stay recorded until they're removed below.
    old = manifest.get(pack.name, {})
    stale = [p for p in old.get("paths", []) if p not in paths]
    old_files = old.get("files", {})
    manifest[pack.name] = {
        "description": pack.description,
        "source": source,
        "sha256": pack.sha256,
        "installed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "paths": paths + stale,
        "files": files | {k: v for k, v in old_files.items() if _under(k, stale)},
    }
    stages: dict[Path, Path] = {}
    undo: list[tuple[Path, Path | None, bool]] = []  # where, what it held, placed yet
    try:
        for src, dest in targets:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.parent not in stages:
                stages[dest.parent] = Path(tempfile.mkdtemp(prefix=".pack-", dir=dest.parent))
            staged = stages[dest.parent] / "new" / dest.name
            staged.parent.mkdir(exist_ok=True)
            if src.is_dir():
                shutil.copytree(src, staged)
            else:
                shutil.copy2(src, staged)
        for _, dest in targets:
            stage = stages[dest.parent]
            backup = None
            if _exists(dest):
                backup = stage / "old" / dest.name
                backup.parent.mkdir(exist_ok=True)
                dest.rename(backup)
            undo.append((dest, backup, False))
            (stage / "new" / dest.name).rename(dest)
            undo[-1] = (dest, backup, True)
        _write_manifest(home, manifest)
    except BaseException as exc:
        for dest, backup, placed in reversed(undo):
            if placed:
                _delete(dest)
            if backup is not None:
                backup.rename(dest)
        if isinstance(exc, OSError):
            raise PackError(f"couldn't install it, so nothing changed: {exc}") from None
        raise
    finally:
        for stage in stages.values():
            shutil.rmtree(stage, ignore_errors=True)
    if stale:
        entry = manifest[pack.name]
        for rel in stale:
            if _remove_item(home, rel, old_files) != "kept":
                _forget(entry, rel)
        _write_manifest(home, manifest)
    return paths


def _targets(root: Path, home: Path) -> list[tuple[Path, Path]]:
    out = []
    for kind in ("playbooks", "skills"):
        out += [(f, home / kind / f.name) for f in _folders(root / kind)]
    out += [(f, home / "teams" / f.name) for f in _team_files(root)]
    out += [(f, home / "mcp" / f.name) for f in _mcp_files(root)]
    for kind, suffix in EXTRA_KINDS.items():
        d = root / kind
        out += (
            [(f, home / kind / f.name) for f in sorted(d.glob(f"*{suffix}"))] if d.is_dir() else []
        )
    return out


def _mcp_files(root: Path) -> list[Path]:
    d = root / "mcp"
    return sorted(d.glob("*.toml")) if d.is_dir() else []


def _mcp_servers(root: Path, origin: str = "pack") -> list[Any]:
    """The pack's MCP servers, read as a plugin's: no tiers, only their own secrets."""
    from ..connectors.mcp import McpConfigError, read_server_file

    out = []
    for path in _mcp_files(root):
        try:
            out.append(read_server_file(path, origin))
        except McpConfigError as exc:
            raise PackError(f"mcp/{exc}") from None
    return out


def _mcp_details(server: Any) -> tuple[str, ...]:
    out = []
    if server.command:
        program = " ".join([server.command, *server.args])
        out.append(f"runs a program on this computer, with full access to it: {program}")
    else:
        out.append(f"connects to {server.url}" + (" (you sign in)" if server.oauth else ""))
    from ..connectors.mcp import secret_env_name

    secrets = server.secret_names()
    if secrets:
        names = ", ".join(secret_env_name(server.name, n) for n in secrets)
        out.append(f"needs {', '.join(secrets)}, read only from {names} or the keychain")
    if server.tools is not None:
        out.append(f"tools: {', '.join(sorted(server.tools)) or 'none'}")
    out.append("each tool call asks you first until you give it a tier")
    return tuple(out)


def _team_files(root: Path) -> list[Path]:
    """A pack's team files, from teams/ and from the desks/ of packs made before teams were
    renamed; teams/ wins when both have one by the same name."""
    found: dict[str, Path] = {}
    for folder in TEAM_DIRS:
        d = root / folder
        for f in sorted(d.glob("*.toml")) if d.is_dir() else []:
            found[f.name] = f
    return [found[n] for n in sorted(found)]


def remove_pack(
    name: str, home: Path, automation: Path | Sequence[Path] | None = None
) -> tuple[list[str], list[str]]:
    """Delete what pack `name` installed (and still owns) and forget it. Returns what was
    removed and what was kept: an item whose files you changed, or added to, since the
    install keeps those files and is yours from then on. The jobs its automations added to
    `automation` (automation.toml, or every strategy's) come out first: if a file can't be
    edited, the pack stays installed and nothing of it is removed."""
    manifest = _read_manifest(home)
    entry = manifest.pop(name, None)
    if entry is None:
        known = ", ".join(sorted(manifest)) or "none"
        raise PackError(f"no pack called {name} is installed (installed: {known})")
    removed, kept = [], []
    files = [automation] if isinstance(automation, Path) else list(automation or [])
    if files:
        from ..plugins.host import pack_id
        from ..triggers.jobsfile import JobsFileError, remove_jobs

        pid = pack_id(name)
        for path in files:
            try:
                jobs = remove_jobs(path, lambda j: j.plugin == pid)
            except JobsFileError as exc:
                raise PackError(f"its jobs are still in {path}: {exc}") from None
            where = path.name if len(files) == 1 else str(path)
            removed += [f"job {j} in {where}" for j in jobs]
    for rel in entry.get("paths", []):
        what = _remove_item(home, rel, entry.get("files", {}))
        if what == "removed":
            removed.append(rel)
        elif what == "kept":
            kept.append(rel)
    _write_manifest(home, manifest)
    return removed, kept


def _remove_item(home: Path, rel: str, files: dict[str, str]) -> str:
    """Delete the files of item `rel` that are as the pack installed them, and the folders
    that leaves empty: "removed", "kept" (something of yours is left) or "gone" (already)."""
    parts = PurePosixPath(rel).parts
    if len(parts) != 2 or parts[0] not in KINDS or ".." in parts:
        return "gone"  # a hand-edited manifest never deletes outside these folders
    path = home.joinpath(*parts)
    if path.is_symlink():
        return "kept"  # not what the pack put there
    if not path.exists():
        return "gone"
    if path.is_file():
        if files.get(rel) != _sha256(path):
            return "kept"
        path.unlink()
        return "removed"
    for folder, dirs, names in os.walk(path, topdown=False):
        here = Path(folder)
        for n in names:
            file = here / n
            if not file.is_symlink() and files.get(f"{rel}/{_rel(file, path)}") == _sha256(file):
                file.unlink()
        for d in dirs:
            sub = here / d
            if not sub.is_symlink() and not any(sub.iterdir()):
                sub.rmdir()
    if any(path.iterdir()):
        return "kept"
    path.rmdir()
    return "removed"


def _forget(entry: dict[str, Any], rel: str) -> None:
    entry["paths"] = [p for p in entry.get("paths", []) if p != rel]
    entry["files"] = {k: v for k, v in entry.get("files", {}).items() if not _under(k, [rel])}


def _under(path: str, items: Iterable[str]) -> bool:
    return any(path == i or path.startswith(i + "/") for i in items)


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _delete(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif _exists(path):
        path.unlink()


def _files(src: Path) -> list[Path]:
    return [src] if src.is_file() else sorted(p for p in src.rglob("*") if p.is_file())


def _rel(path: Path, base: Path) -> str:
    return path.relative_to(base).as_posix()


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def installed_packs(home: Path) -> dict[str, dict[str, Any]]:
    return _read_manifest(home)


def _read_manifest(home: Path) -> dict[str, dict[str, Any]]:
    path = home / MANIFEST
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as exc:
        raise PackError(f"{path}: {exc}") from None
    out = {}
    for name, value in data.items():
        if isinstance(value, dict):
            entry = dict(value)
            files = entry.get("files")
            entry["files"] = {
                str(k): str(v) for k, v in (files.items() if isinstance(files, dict) else ())
            }
            out[name] = entry
    return out


def _write_manifest(home: Path, manifest: dict[str, dict[str, Any]]) -> None:
    lines = [
        "# Packs installed with `opentrader pack install`; `pack remove` reads this.",
        "# [NAME.files] has each file's sha256 at install: remove deletes only unchanged ones.",
        "",
    ]
    for name in sorted(manifest):
        e = manifest[name]
        lines.append(f"[{_toml_str(name)}]")
        for key in ("description", "source", "sha256", "installed_at"):
            lines.append(f"{key} = {_toml_str(str(e.get(key, '')))}")
        paths = ", ".join(_toml_str(p) for p in e.get("paths", []))
        lines.append(f"paths = [{paths}]")
        lines.append("")
        lines.append(f"[{_toml_str(name)}.files]")
        lines += [f"{_toml_str(k)} = {_toml_str(v)}" for k, v in sorted(e["files"].items())]
        lines.append("")
    home.mkdir(parents=True, exist_ok=True)
    tmp = home / (MANIFEST + ".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    replace_file(tmp, home / MANIFEST)


def _toml_str(text: str) -> str:
    out = text.replace("\\", "\\\\").replace('"', '\\"')
    out = "".join(c if c.isprintable() else _toml_escape(c) for c in out)
    return f'"{out}"'


def _toml_escape(c: str) -> str:
    n = ord(c)
    if 0xD800 <= n <= 0xDFFF:  # a lone surrogate (an undecodable file name): TOML can't hold it
        return "\\ufffd"
    return f"\\u{n:04x}" if n <= 0xFFFF else f"\\U{n:08x}"


def printable(text: str) -> str:
    """`text` with control characters shown as escapes, for printing to a terminal."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(text))


# -- exporting and fetching ----------------------------------------------------------------


def export_pack(
    library: Library,
    teams: Any,
    *,
    name: str,
    description: str = "",
    playbooks: Iterable[str] = (),
    skills: Iterable[str] = (),
    team_names: Iterable[str] = (),
) -> bytes:
    """A pack of the named items, as zip bytes. A team brings its playbook, and a playbook the
    skills it names, unless they are built in (everyone has those)."""
    if not NAME.fullmatch(name):
        raise PackError(f"name {name!r} must be lowercase letters, digits and -")
    want_teams = [_get(teams.teams, t, "team") for t in team_names]
    want_books = {p: _get(library.playbooks, p, "playbook") for p in playbooks}
    for d in want_teams:
        if d.playbook and d.playbook not in want_books:
            pb = _get(library.playbooks, d.playbook, "playbook")
            if pb.source != "builtin":
                want_books[pb.name] = pb
    want_skills = {s: _get(library.skills, s, "skill") for s in skills}
    for pb in want_books.values():
        for s in pb.skills or ():
            skill = library.skills.get(s)
            if skill is not None and skill.source != "builtin" and s not in want_skills:
                want_skills[s] = skill
    if not (want_teams or want_books or want_skills):
        raise PackError("name at least one playbook, skill or team to put in the pack")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        meta = f"name = {_toml_str(name)}\ndescription = {_toml_str(description)}\n"
        z.writestr("pack.toml", meta)
        for pb in want_books.values():
            _add_folder(z, pb.path, f"playbooks/{pb.name}")
        for skill in want_skills.values():
            _add_folder(z, skill.path, f"skills/{skill.name}")
        for d in want_teams:
            z.writestr(f"teams/{d.name}.toml", _read_text(d.path))
    return buf.getvalue()


def _get(found: dict[str, Any], name: str, kind: str) -> Any:
    try:
        return found[name]
    except KeyError:
        raise PackError(f"no {kind} called {name}") from None


def _add_folder(z: zipfile.ZipFile, folder: Path, prefix: str) -> None:
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder)
        if not path.is_file() or path.is_symlink() or any(p.startswith(".") for p in rel.parts):
            continue
        if path.suffix.lower() in TEXT_SUFFIXES:
            z.writestr(f"{prefix}/{rel.as_posix()}", _read_text(path))


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise PackError(f"{path}: not a UTF-8 text file; a pack holds only text") from None


class _HttpsRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to another https link (and, for the web page, a public host),
    before anything is sent there."""

    def __init__(self, public_only: bool) -> None:
        super().__init__()
        self.public_only = public_only

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if not newurl.lower().startswith("https://"):
            raise PackError("the link redirected away from https")
        if self.public_only:
            check_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check_public(url: str) -> None:
    """Refuse a link whose host is loopback, private, link-local or otherwise not on the
    public internet, so the web page can't be used to probe the network it runs on."""
    host = urllib.parse.urlsplit(url).hostname
    if not host:
        raise PackError("the link has no host")
    try:
        found = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise PackError(f"couldn't find {host}: {exc}") from None
    for *_, addr in found:
        ip = ipaddress.ip_address(str(addr[0]).split("%")[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise PackError(f"{host} is a private or local address; packs come from public hosts")


def _open(request: urllib.request.Request, public_only: bool) -> Any:
    opener = urllib.request.build_opener(_HttpsRedirects(public_only))
    return opener.open(request, timeout=FETCH_TIMEOUT)


def fetch_pack(url: str, *, public_only: bool = False) -> bytes:
    """Download a pack: https only (redirects too), at most 2 MB. `public_only` (the web
    page) also refuses hosts on a private or local network."""
    if not url.lower().startswith("https://"):
        raise PackError("a pack link must start with https://")
    if public_only:
        check_public(url)
    request = urllib.request.Request(url, headers={"User-Agent": "opentrader-pack"})
    try:
        with _open(request, public_only) as resp:
            if not resp.geturl().lower().startswith("https://"):
                raise PackError("the link redirected away from https")
            data = resp.read(MAX_BYTES + 1)
    except PackError:
        raise
    except Exception as exc:
        raise PackError(f"couldn't download it: {type(exc).__name__}: {exc}") from None
    if len(data) > MAX_BYTES:
        raise PackError(f"the pack is over {MAX_BYTES // 1024 // 1024} MB")
    return data
