"""Packs: playbooks, skills and desks shared as one .zip file.

A pack is a zip holding the same folders opentrader reads from `~/.opentrader`:

```text
pack.toml                      # optional: name and description
playbooks/swing/PLAYBOOK.md    # with its own skills/ if it has any
skills/trade-plan/SKILL.md     # and any files the skill reads
desks/swing-desk.toml
```

`opentrader pack export` writes one from what you have installed; `opentrader pack show` and
`opentrader pack install` read one from a file or an https link. Nothing in a pack runs as
code: a playbook is a persona and risk limits that can only tighten yours, a skill is text the
agent reads, and a desk's specialists can only have read-only tools. A pack can still steer
the agent with its words, so `show` lays out what each item does (risk limits, tools, models)
and points at lines worth reading before you trust it: links, and words that try to override
instructions or ask for keys.

Reading a pack checks it before anything is written: only those folders and text files
(Markdown, text, CSV, JSON, TOML, YAML), no links or hidden files, at most 200 files and 2 MB,
and every item must load as opentrader would load it. Installing never replaces something you
already have unless asked, and is recorded in `~/.opentrader/packs.toml`, so `pack remove`
takes out exactly what a pack put in.
"""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import stat
import tempfile
import tomllib
import urllib.request
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .loader import NAME, Library, Playbook, PlaybookError, Skill, read_playbook, read_skill

MAX_BYTES = 2 * 1024 * 1024  # the whole pack, unpacked
MAX_FILE = 256 * 1024
MAX_FILES = 200
TEXT_SUFFIXES = {".md", ".txt", ".csv", ".json", ".toml", ".yaml", ".yml"}
KINDS = ("playbooks", "skills", "desks")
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
    kind: str  # playbook, skill, desk
    name: str
    description: str
    details: tuple[str, ...] = ()  # what it does, in words
    replaces: str = ""  # "yours", "builtin" or "" when the name is new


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


def read_pack(data: bytes, library: Library, desks: Any = None, *, label: str = "") -> Pack:
    """Check and unpack `data` (a zip) into a temporary folder; the caller closes it.
    `library` and `desks` (a DeskLibrary) say what is installed, for the replace notes."""
    if len(data) > MAX_BYTES:
        raise PackError(f"the pack is over {MAX_BYTES // 1024 // 1024} MB")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise PackError("not a pack: a pack is a .zip file") from None
    infos = [i for i in archive.infolist() if not i.is_dir()]
    if len(infos) > MAX_FILES:
        raise PackError(f"the pack has more than {MAX_FILES} files")
    total = 0
    for info in infos:
        _check_member(info)
        total += info.file_size
        if total > MAX_BYTES:
            raise PackError(f"the pack unpacks to more than {MAX_BYTES // 1024 // 1024} MB")
    tmp = tempfile.TemporaryDirectory(prefix="opentrader-pack-")
    root = Path(tmp.name)
    try:
        for info in infos:
            body = archive.read(info)
            if len(body) != info.file_size or len(body) > MAX_FILE:
                raise PackError(f"{info.filename}: size doesn't match the zip's record")
            try:
                body.decode("utf-8")
            except UnicodeDecodeError:
                raise PackError(f"{info.filename}: not a UTF-8 text file") from None
            dest = root.joinpath(*PurePosixPath(info.filename).parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body)
        name, description = _pack_meta(root, label)
        pack = Pack(name, description, hashlib.sha256(data).hexdigest(), root=root, _tmp=tmp)
        pack.items = _items(root, library, desks)
        if not pack.items:
            raise PackError("the pack has no playbooks, skills or desks")
        pack.flags = _flags(root)
        return pack
    except BaseException:
        tmp.cleanup()
        raise


def _check_member(info: zipfile.ZipInfo) -> None:
    path = PurePosixPath(info.filename)
    where = info.filename
    if path.is_absolute() or ".." in path.parts or "\\" in where or ":" in where:
        raise PackError(f"{where}: a path inside a pack can't leave it")
    if any(part.startswith(".") for part in path.parts):
        raise PackError(f"{where}: no hidden files in a pack")
    mode = info.external_attr >> 16
    if stat.S_ISLNK(mode):
        raise PackError(f"{where}: no links in a pack")
    if info.file_size > MAX_FILE:
        raise PackError(f"{where}: over {MAX_FILE // 1024} KB")
    if path.parts == ("pack.toml",):
        return
    if len(path.parts) < 2 or path.parts[0] not in KINDS:
        raise PackError(f"{where}: a pack holds only pack.toml, playbooks/, skills/ and desks/")
    if path.suffix.lower() not in TEXT_SUFFIXES:
        raise PackError(f"{where}: only text files (Markdown, text, CSV, JSON, TOML, YAML)")
    if path.parts[0] == "desks" and (len(path.parts) != 2 or path.suffix != ".toml"):
        raise PackError(f"{where}: a desk is one desks/NAME.toml file")
    if path.parts[0] != "desks" and not NAME.match(path.parts[1]):
        raise PackError(f"{where}: {path.parts[1]!r} must be lowercase letters, digits and -")


def _pack_meta(root: Path, label: str) -> tuple[str, str]:
    meta_file = root / "pack.toml"
    meta: dict[str, Any] = {}
    if meta_file.is_file():
        try:
            meta = tomllib.loads(meta_file.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise PackError(f"pack.toml: not valid TOML: {exc}") from None
    name = str(meta.get("name") or _stem(label) or "pack")
    if not NAME.match(name):
        raise PackError(f"pack.toml: name {name!r} must be lowercase letters, digits and -")
    description = " ".join(str(meta.get("description") or "").split())[:300]
    return name, description


def _stem(label: str) -> str:
    stem = PurePosixPath(label.split("?")[0]).stem.lower()
    stem = re.sub(r"[^a-z0-9-]+", "-", stem).strip("-")[:64]
    return stem if stem and NAME.match(stem) else ""


def _items(root: Path, library: Library, desks: Any) -> list[Item]:
    from ..desks.loader import DeskError, read_desk
    from ..governance.risk import RiskLimits

    items: list[Item] = []
    have_skills = set(library.skills) | {f.name for f in _folders(root / "skills")}
    have_books = set(library.playbooks) | {f.name for f in _folders(root / "playbooks")}
    for folder in _folders(root / "playbooks"):
        if not (folder / "PLAYBOOK.md").is_file():
            raise PackError(f"playbooks/{folder.name}: has no PLAYBOOK.md")
        try:
            pb = read_playbook(folder, "pack")
            RiskLimits().tightened(pb.risk)  # an unknown or bad limit fails here, not later
        except (PlaybookError, ValueError, TypeError) as exc:
            raise PackError(_relative(str(exc), root)) from None
        installed = library.playbooks.get(pb.name)
        details = _playbook_details(pb)
        own = {s.name for s in pb.own_skills}
        missing = [n for n in pb.skills or () if n not in have_skills and n not in own]
        if missing:
            details += (f"needs skills you don't have: {', '.join(missing)}",)
        items.append(Item("playbook", pb.name, pb.description, details, _replaces(installed)))
        for skill in pb.own_skills:
            items.append(Item("skill", skill.name, skill.description, _skill_details(skill)))
    for folder in _folders(root / "skills"):
        if not (folder / "SKILL.md").is_file():
            raise PackError(f"skills/{folder.name}: has no SKILL.md")
        try:
            skill = read_skill(folder, "pack")
        except PlaybookError as exc:
            raise PackError(_relative(str(exc), root)) from None
        installed = library.skills.get(skill.name)
        items.append(
            Item(
                "skill", skill.name, skill.description, _skill_details(skill), _replaces(installed)
            )
        )
    desk_dir = root / "desks"
    for path in sorted(desk_dir.glob("*.toml")) if desk_dir.is_dir() else []:
        try:
            desk = read_desk(path, "pack")
        except (DeskError, OSError) as exc:
            raise PackError(_relative(str(exc), root)) from None
        installed = desks.desks.get(desk.name) if desks is not None else None
        details = [f"playbook {desk.playbook}"] if desk.playbook else []
        if desk.playbook and desk.playbook not in have_books:
            details.append(f"needs the {desk.playbook} playbook, which you don't have")
        if desk.model:
            details.append(f"lead model {desk.model}")
        for role in desk.roles:
            model = f", model {role.model}" if role.model else ""
            details.append(f"role {role.name}: tools {', '.join(role.tools) or 'none'}{model}")
        items.append(
            Item("desk", desk.name, desk.description, tuple(details), _replaces(installed))
        )
    return items


def _folders(root: Path) -> list[Path]:
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []


def _replaces(installed: Any) -> str:
    if installed is None:
        return ""
    return "builtin" if installed.source == "builtin" else "yours"


def _relative(text: str, root: Path) -> str:
    return text.replace(str(root) + "/", "")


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
        where = str(path.relative_to(root))
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            text = " ".join(line.split())[:160]
            if _LINK.search(line):
                flags.append(Flag(where, n, text, "link"))
            elif _STEER.search(line):
                flags.append(Flag(where, n, text, "read this"))
    return flags


# -- installing ----------------------------------------------------------------------------


def install_pack(pack: Pack, home: Path, *, source: str, replace: bool = False) -> list[str]:
    """Copy the pack's items into `home` and record them. Refuses to overwrite one of yours
    (from this pack or not) unless `replace`; a built-in one is shadowed, never touched."""
    if pack.root is None:
        raise PackError("the pack is closed")
    targets = _targets(pack.root, home)
    manifest = _read_manifest(home)
    taken = [str(dest.relative_to(home)) for _, dest in targets if dest.exists()]
    if taken and not replace:
        raise PackError("you already have " + ", ".join(taken) + "; --replace installs over them")
    others = {
        p: other
        for other, entry in manifest.items()
        if other != pack.name
        for p in entry.get("paths", [])
    }
    for _, dest in targets:
        owner = others.get(str(dest.relative_to(home)))
        if owner and dest.exists():  # replacing hands it over: the other pack no longer owns it
            manifest[owner]["paths"].remove(str(dest.relative_to(home)))
    for src, dest in targets:
        if dest.is_dir():
            shutil.rmtree(dest)
        elif dest.exists():
            dest.unlink()
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dest)
        else:
            shutil.copy2(src, dest)
    paths = [str(dest.relative_to(home)) for _, dest in targets]
    manifest[pack.name] = {
        "description": pack.description,
        "source": source,
        "sha256": pack.sha256,
        "installed_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "paths": paths,
    }
    _write_manifest(home, manifest)
    return paths


def _targets(root: Path, home: Path) -> list[tuple[Path, Path]]:
    out = []
    for kind in ("playbooks", "skills"):
        out += [(f, home / kind / f.name) for f in _folders(root / kind)]
    desk_dir = root / "desks"
    if desk_dir.is_dir():
        out += [(f, home / "desks" / f.name) for f in sorted(desk_dir.glob("*.toml"))]
    return out


def remove_pack(name: str, home: Path) -> list[str]:
    """Delete what pack `name` installed (and still owns) and forget it."""
    manifest = _read_manifest(home)
    entry = manifest.pop(name, None)
    if entry is None:
        known = ", ".join(sorted(manifest)) or "none"
        raise PackError(f"no pack called {name} is installed (installed: {known})")
    removed = []
    for rel in entry.get("paths", []):
        parts = PurePosixPath(rel).parts
        if len(parts) != 2 or parts[0] not in KINDS or ".." in parts:
            continue  # a hand-edited manifest never deletes outside the three folders
        path = home.joinpath(*parts)
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()
        else:
            continue
        removed.append(rel)
    _write_manifest(home, manifest)
    return removed


def installed_packs(home: Path) -> dict[str, dict[str, Any]]:
    return _read_manifest(home)


def _read_manifest(home: Path) -> dict[str, dict[str, Any]]:
    path = home / MANIFEST
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError) as exc:
        raise PackError(f"{path}: {exc}") from None
    return {k: dict(v) for k, v in data.items() if isinstance(v, dict)}


def _write_manifest(home: Path, manifest: dict[str, dict[str, Any]]) -> None:
    lines = [
        "# Packs installed with `opentrader pack install`; `pack remove` reads this.",
        "",
    ]
    for name in sorted(manifest):
        e = manifest[name]
        lines.append(f"[{name}]")
        for key in ("description", "source", "sha256", "installed_at"):
            lines.append(f"{key} = {_toml_str(str(e.get(key, '')))}")
        paths = ", ".join(_toml_str(p) for p in e.get("paths", []))
        lines.append(f"paths = [{paths}]")
        lines.append("")
    home.mkdir(parents=True, exist_ok=True)
    tmp = home / (MANIFEST + ".tmp")
    tmp.write_text("\n".join(lines), encoding="utf-8")
    tmp.replace(home / MANIFEST)


def _toml_str(text: str) -> str:
    out = text.replace("\\", "\\\\").replace('"', '\\"')
    out = "".join(c if c.isprintable() else f"\\u{ord(c):04x}" for c in out)
    return f'"{out}"'


# -- exporting and fetching ----------------------------------------------------------------


def export_pack(
    library: Library,
    desks: Any,
    *,
    name: str,
    description: str = "",
    playbooks: Iterable[str] = (),
    skills: Iterable[str] = (),
    desk_names: Iterable[str] = (),
) -> bytes:
    """A pack of the named items, as zip bytes. A desk brings its playbook, and a playbook the
    skills it names, unless they are built in (everyone has those)."""
    if not NAME.match(name):
        raise PackError(f"name {name!r} must be lowercase letters, digits and -")
    want_desks = [_get(desks.desks, d, "desk") for d in desk_names]
    want_books = {p: _get(library.playbooks, p, "playbook") for p in playbooks}
    for d in want_desks:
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
    if not (want_desks or want_books or want_skills):
        raise PackError("name at least one playbook, skill or desk to put in the pack")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        meta = f"name = {_toml_str(name)}\ndescription = {_toml_str(description)}\n"
        z.writestr("pack.toml", meta)
        for pb in want_books.values():
            _add_folder(z, pb.path, f"playbooks/{pb.name}")
        for skill in want_skills.values():
            _add_folder(z, skill.path, f"skills/{skill.name}")
        for d in want_desks:
            z.writestr(f"desks/{d.name}.toml", d.path.read_text(encoding="utf-8"))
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
            z.writestr(f"{prefix}/{rel.as_posix()}", path.read_text(encoding="utf-8"))


def fetch_pack(url: str) -> bytes:
    """Download a pack: https only, at most 2 MB."""
    if not url.lower().startswith("https://"):
        raise PackError("a pack link must start with https://")
    request = urllib.request.Request(url, headers={"User-Agent": "opentrader-pack"})
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as resp:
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
