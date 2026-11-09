"""Tools that let the agent load a skill's instructions when it needs them, and read your
watchlists."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from ..tools.registry import Tier, tool
from .extras import Watchlist
from .loader import Skill

MAX_FILE_BYTES = 64_000


def skill_tools(skills: Iterable[Skill]) -> list[Callable[..., Any]]:
    by_name = {s.name: s for s in skills}

    def find(name: str) -> Skill:
        try:
            return by_name[name]
        except KeyError:
            known = ", ".join(sorted(by_name)) or "none"
            raise ValueError(f"no skill {name!r} here (available: {known})") from None

    @tool(Tier.READ)
    def load_skill(name: str) -> dict:
        """Load a skill's full instructions. Load one when the task matches its description.

        Args:
            name: The skill's name, from the list in your instructions.
        """
        skill = find(name)
        return {"name": skill.name, "instructions": skill.instructions, "files": skill.files()}

    @tool(Tier.READ)
    def read_skill_file(name: str, path: str) -> dict:
        """Read a reference file that a skill's instructions point to.

        Args:
            name: The skill's name.
            path: The file's path inside the skill, as listed by load_skill.
        """
        skill = find(name)
        root = skill.path.resolve()
        target = (root / path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise ValueError(f"skill {name} has no file {path!r}")
        if target.stat().st_size > MAX_FILE_BYTES:
            raise ValueError(f"{path} is over {MAX_FILE_BYTES // 1000} KB")
        try:
            text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise ValueError(f"{path} is not a text file") from None
        return {"name": name, "path": path, "text": text}

    return [load_skill, read_skill_file]


def watchlist_tools(watchlists: Mapping[str, Watchlist]) -> list[Callable[..., Any]]:
    """`get_watchlist`, so the agent can read the lists of symbols you keep."""
    lists = dict(watchlists)

    @tool(Tier.READ)
    def get_watchlist(name: str = "") -> dict:
        """Read one of the user's watchlists, or list them all when no name is given.

        Args:
            name: The watchlist's name; leave empty to list every watchlist.
        """
        if not name:
            return {
                "watchlists": [
                    {"name": w.name, "description": w.description, "count": len(w.symbols)}
                    for w in sorted(lists.values(), key=lambda w: w.name)
                ]
            }
        found = lists.get(name)
        if found is None:
            known = ", ".join(sorted(lists)) or "none"
            raise ValueError(f"no watchlist {name!r} (available: {known})")
        return {"name": found.name, "description": found.description, "symbols": found.symbols}

    return [get_watchlist]
