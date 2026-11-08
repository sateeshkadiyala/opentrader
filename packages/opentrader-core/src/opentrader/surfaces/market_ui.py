"""The web UI's Marketplace: the plugin host, and the accounts this desk uses (which mark
their plugins as in use). Read-only: nothing here installs, enables or removes anything."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ..plugins import PluginHost


@dataclass(frozen=True)
class MarketPanel:
    host: Callable[[], PluginHost]  # built fresh for each page, as the loaders are
    refs: Callable[[], Sequence[str]] = lambda: ()  # this desk's broker and data refs
