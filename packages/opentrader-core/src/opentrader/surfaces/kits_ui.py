"""The web UI's starter kits, for Get started: every kit, the one in use and its readiness
checklist, and setting one up. Setting one up never touches risk limits, keys or live trading."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ..kits import Item, Kit


@dataclass(frozen=True)
class KitPanel:
    kits: Callable[[], Sequence[Kit]]
    chosen: Callable[[], str | None]
    checklist: Callable[[Kit], Sequence[Item]]
    # set a kit up: what changed, in words; None: this UI can't (a hosted desk)
    use: Callable[[str], Sequence[str]] | None = None
