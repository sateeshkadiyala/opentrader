"""Playbooks (trading personas) and skills (SKILL.md instructions loaded on demand)."""

from .loader import (
    BUILTIN_DIR,
    ENTRY_POINT_GROUP,
    Library,
    Playbook,
    PlaybookError,
    Skill,
    load_library,
    read_playbook,
    read_skill,
    system_prompt,
)
from .tools import skill_tools

__all__ = [
    "BUILTIN_DIR",
    "ENTRY_POINT_GROUP",
    "Library",
    "Playbook",
    "PlaybookError",
    "Skill",
    "load_library",
    "read_playbook",
    "read_skill",
    "skill_tools",
    "system_prompt",
]
