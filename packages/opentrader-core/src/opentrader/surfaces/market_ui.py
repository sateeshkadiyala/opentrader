"""The web UI's Marketplace: the plugin host, the accounts this desk uses (which mark their
plugins as in use), and putting a plugin on this desk or taking it off. Nothing here installs
or removes a package."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from ..plugins import PluginHost


@dataclass(frozen=True)
class MarketPanel:
    host: Callable[[], PluginHost]  # built fresh for each page, as the loaders are
    refs: Callable[[], Sequence[str]] = lambda: ()  # this desk's broker and data refs
    # (plugin id, on) -> (worked, what happened); None: the page can't change the desk
    switch: Callable[[str, bool], tuple[bool, str]] | None = None
    # (automation, job name, at, days) -> what happened; None: the page can't add jobs
    add_automation: Callable[[str, str, str, str], str] | None = None
