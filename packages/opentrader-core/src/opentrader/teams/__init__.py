"""Teams: a lead trader and the specialists it can consult (see `loader` and `consult`)."""

from .consult import (
    CONSULT_TIMEOUT,
    MAX_CONSULT_STEPS,
    MAX_CONSULTS_PER_TURN,
    Consult,
    ConsultError,
    Consults,
    lead_prompt,
    role_registry,
    specialist_prompt,
)
from .loader import (
    BUILTIN_TEAMS,
    ORDER_TOOLS,
    READ_ONLY_TOOLS,
    Role,
    TeamConfig,
    TeamError,
    TeamLibrary,
    load_teams,
    read_team,
)

__all__ = [
    "BUILTIN_TEAMS",
    "CONSULT_TIMEOUT",
    "MAX_CONSULTS_PER_TURN",
    "MAX_CONSULT_STEPS",
    "ORDER_TOOLS",
    "READ_ONLY_TOOLS",
    "Consult",
    "ConsultError",
    "Consults",
    "TeamConfig",
    "TeamError",
    "TeamLibrary",
    "Role",
    "lead_prompt",
    "load_teams",
    "read_team",
    "role_registry",
    "specialist_prompt",
]
