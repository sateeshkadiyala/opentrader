"""Playbooks and skills, read from folders of Markdown files.

A **skill** is a folder with a `SKILL.md`: YAML front matter with a `name` and a
`description`, then the instructions. Only the name and description go into the system
prompt; the agent loads the instructions with the `load_skill` tool when a task calls for
them, and can read other files in the folder with `read_skill_file`.

A **playbook** is a trading persona: a folder with a `PLAYBOOK.md` whose front matter can name
the skills and tools it uses, a default model, and risk limits. The body is the persona,
added to the system prompt. A playbook's risk limits can only tighten the user's own, never
loosen them. A playbook folder may hold its own `skills/`.

Folders are read in order, later ones replacing earlier ones by name: the built-in library,
then plugins (the `opentrader.playbooks` entry point group, each giving a folder with
`skills/` and `playbooks/`), then `~/.opentrader/skills` and `~/.opentrader/playbooks`.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint, entry_points
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "opentrader.playbooks"
BUILTIN_DIR = Path(__file__).parent / "library"
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")  # use NAME.fullmatch: $ would allow a newline
PLAYBOOK_KEYS = {"name", "description", "skills", "tools", "model", "risk"}


class PlaybookError(ValueError):
    pass


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    instructions: str
    path: Path  # the skill's folder
    source: str = "builtin"

    def files(self) -> list[str]:
        """Other files in the skill's folder, relative to it."""
        return sorted(
            p.relative_to(self.path).as_posix()
            for p in self.path.rglob("*")
            if p.is_file() and p.name != "SKILL.md" and not p.name.startswith(".")
        )


@dataclass(frozen=True)
class Playbook:
    name: str
    description: str
    persona: str
    path: Path
    skills: tuple[str, ...] | None = None  # None: every installed skill
    tools: tuple[str, ...] | None = None  # None: every tool
    model: str | None = None
    risk: Mapping[str, Any] = field(default_factory=dict)
    own_skills: tuple[Skill, ...] = ()
    source: str = "builtin"


def split_front_matter(text: str, where: Path) -> tuple[dict[str, Any], str]:
    """Split `---` YAML front matter from the Markdown body."""
    if not text.startswith("---"):
        raise PlaybookError(f"{where}: needs YAML front matter between --- lines")
    parts = text.split("\n---", 1)
    if len(parts) != 2:
        raise PlaybookError(f"{where}: the front matter has no closing ---")
    try:
        meta = yaml.safe_load(parts[0][3:]) or {}
    except (yaml.YAMLError, ValueError) as exc:  # ValueError: an int too long to convert
        raise PlaybookError(f"{where}: bad front matter: {exc}") from None
    if not isinstance(meta, dict):
        raise PlaybookError(f"{where}: the front matter must be key: value pairs")
    body = parts[1].split("\n", 1)[1] if "\n" in parts[1] else ""
    return meta, body.strip()


def _name(meta: Mapping[str, Any], folder: Path, where: Path) -> str:
    name = meta.get("name") or folder.name
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise PlaybookError(f"{where}: name {name!r} must be lowercase letters, digits and -")
    return name


def _description(meta: Mapping[str, Any], where: Path) -> str:
    description = meta.get("description")
    if description is not None and not isinstance(description, str):
        raise PlaybookError(f"{where}: description must be text")
    description = (description or "").strip()
    if not description:
        raise PlaybookError(f"{where}: needs a description")
    return description


def _names(value: Any, key: str, where: Path) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise PlaybookError(f"{where}: {key} must be a list of names")
    return tuple(value)


def read_skill(folder: Path, source: str = "builtin") -> Skill:
    where = folder / "SKILL.md"
    meta, body = split_front_matter(where.read_text(encoding="utf-8"), where)
    description = _description(meta, where)
    return Skill(_name(meta, folder, where), description, body, folder, source)


def read_playbook(folder: Path, source: str = "builtin") -> Playbook:
    where = folder / "PLAYBOOK.md"
    meta, body = split_front_matter(where.read_text(encoding="utf-8"), where)
    unknown = set(meta) - PLAYBOOK_KEYS
    if unknown:
        raise PlaybookError(f"{where}: unknown keys {', '.join(sorted(unknown))}")
    description = _description(meta, where)
    risk = meta.get("risk") or {}
    if not isinstance(risk, dict):
        raise PlaybookError(f"{where}: risk must be a table of limits")
    model = meta.get("model")
    own, _ = _read_skills(folder / "skills", source)
    return Playbook(
        name=_name(meta, folder, where),
        description=description,
        persona=body,
        path=folder,
        skills=_names(meta.get("skills"), "skills", where),
        tools=_names(meta.get("tools"), "tools", where),
        model=str(model) if model else None,
        risk=risk,
        own_skills=tuple(own),
        source=source,
    )


def _read_skills(root: Path, source: str) -> tuple[list[Skill], list[str]]:
    skills, errors = [], []
    if root.is_dir():
        for folder in sorted(p for p in root.iterdir() if (p / "SKILL.md").is_file()):
            try:
                skills.append(read_skill(folder, source))
            except (OSError, PlaybookError) as exc:
                errors.append(str(exc))
    return skills, errors


@dataclass
class Library:
    """Every skill and playbook found, by name."""

    skills: dict[str, Skill] = field(default_factory=dict)
    playbooks: dict[str, Playbook] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def add_folder(self, root: Path, source: str) -> None:
        """Read `root/skills/*/SKILL.md` and `root/playbooks/*/PLAYBOOK.md`."""
        self.add_skills(root / "skills", source)
        self.add_playbooks(root / "playbooks", source)

    def add_skills(self, root: Path, source: str) -> None:
        skills, errors = _read_skills(root, source)
        self.errors.extend(errors)
        for skill in skills:
            self.skills[skill.name] = skill

    def add_playbooks(self, root: Path, source: str) -> None:
        if not root.is_dir():
            return
        for folder in sorted(p for p in root.iterdir() if (p / "PLAYBOOK.md").is_file()):
            try:
                playbook = read_playbook(folder, source)
            except (OSError, PlaybookError) as exc:
                self.errors.append(str(exc))
                continue
            self.playbooks[playbook.name] = playbook

    def get_playbook(self, name: str) -> Playbook:
        try:
            return self.playbooks[name]
        except KeyError:
            known = ", ".join(sorted(self.playbooks)) or "none"
            raise PlaybookError(f"unknown playbook {name!r} (installed: {known})") from None

    def skills_for(self, playbook: Playbook | None) -> list[Skill]:
        """The skills a session can load: the playbook's choice plus its own skills."""
        pool = dict(self.skills)
        if playbook is not None:
            pool.update({s.name: s for s in playbook.own_skills})
            if playbook.skills is not None:
                missing = [n for n in playbook.skills if n not in pool]
                if missing:
                    raise PlaybookError(
                        f"playbook {playbook.name} needs skills that are not installed: "
                        + ", ".join(missing)
                    )
                own = {s.name for s in playbook.own_skills}
                pool = {n: s for n, s in pool.items() if n in playbook.skills or n in own}
        return sorted(pool.values(), key=lambda s: s.name)


def _plugin_folder(ep: EntryPoint) -> Path:
    obj = ep.load()
    value = obj() if callable(obj) else obj
    return Path(value)


def load_library(
    home: Path | None = None, *, eps: Iterable[EntryPoint] | None = None, builtin: bool = True
) -> Library:
    """The built-in library (unless `builtin` is False: its plugin is off this desk), each
    plugin's from the entry points, then yours."""
    library = Library()
    if builtin:
        library.add_folder(BUILTIN_DIR, "builtin")
    for ep in entry_points(group=ENTRY_POINT_GROUP) if eps is None else eps:
        try:
            library.add_folder(_plugin_folder(ep), f"plugin {ep.name}")
        except Exception as exc:  # one broken plugin must not break the rest
            log.warning("failed to load playbooks from %s: %s", ep.name, exc)
            library.errors.append(f"plugin {ep.name}: {type(exc).__name__}: {exc}")
    if home is not None:
        library.add_skills(home / "skills", "yours")
        library.add_playbooks(home / "playbooks", "yours")
    return library


def system_prompt(base: str, playbook: Playbook | None, skills: Iterable[Skill]) -> str:
    """The base prompt, then the playbook's persona, then the index of loadable skills."""
    parts = [base]
    if playbook is not None and playbook.persona:
        parts.append(f"Playbook: {playbook.name}. {playbook.description}\n\n{playbook.persona}")
    index = [f"- {s.name}: {s.description}" for s in skills]
    if index:
        parts.append(
            "Skills you can load with load_skill when a task calls for one:\n" + "\n".join(index)
        )
    return "\n\n".join(parts)
