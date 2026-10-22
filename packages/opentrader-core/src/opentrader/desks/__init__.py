"""Desks: a lead trader and the specialists it can consult (see `loader` and `consult`)."""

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
    BUILTIN_DESKS,
    ORDER_TOOLS,
    READ_ONLY_TOOLS,
    DeskConfig,
    DeskError,
    DeskLibrary,
    Role,
    load_desks,
    read_desk,
)

__all__ = [
    "BUILTIN_DESKS",
    "CONSULT_TIMEOUT",
    "MAX_CONSULTS_PER_TURN",
    "MAX_CONSULT_STEPS",
    "ORDER_TOOLS",
    "READ_ONLY_TOOLS",
    "Consult",
    "ConsultError",
    "Consults",
    "DeskConfig",
    "DeskError",
    "DeskLibrary",
    "Role",
    "lead_prompt",
    "load_desks",
    "read_desk",
    "role_registry",
    "specialist_prompt",
]
