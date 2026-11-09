"""The web UI's MCP page: the servers in mcp.toml, whether each is up, its tools and their
tiers, sign-in for oauth servers, and a way to make a tool's tier stricter.

Nothing here waits on a server while a page loads. The page asks for `views`, which reads
mcp.toml and the running bridge (the one the chats use) as they are; the first view starts
the bridge in the background, and Reconnect and Sign in run in the background too. The page
says "connecting" or "signing in" until they finish.

The rules for tiers (`set_tier`):
- Making a tool stricter (toward trade, which asks before every call) is always allowed.
- Making it looser (trade to read, say) needs `confirm`, the page's ticked box.
- A tool the server hides (read_only is on and the server doesn't say it only reads, or the
  tools list leaves it out) can't be given a tier here: the page never shows hidden tools.
- On Robinhood's server, a tool Robinhood doesn't mark read-only (its order tools) can't be
  loosened from the browser at all, and read_only itself is never changed here.
A change is written to mcp.toml (see `connectors/mcpfile.py`) and applied to the running
bridge at once, so a tool made stricter stops running unasked in open chats too.

Secrets are never shown: a ${NAME} is listed by name, with where it was found.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..connectors import mcpfile
from ..connectors.mcp import (
    LOGIN_TIMEOUT,
    TIER_RANK,
    McpBridge,
    McpConfigError,
    McpServerConfig,
    find_secret,
    load_mcp_config,
    tool_name,
)
from ..tools.registry import Tier

ROBINHOOD_HOST = "robinhood.com"


@dataclass(frozen=True)
class ToolView:
    name: str
    tier: Tier | None  # what it runs at now; None when hidden
    source: str  # where the tier comes from, in words
    read_only_hint: bool
    hidden: str = ""  # why the agent doesn't get it ("" when it does)
    can_loosen: bool = True
    running: Tier | None = None  # the running bridge's tier, when it differs from the file


@dataclass(frozen=True)
class ServerView:
    name: str
    transport: str
    where: str  # the command and its arguments, or the URL without its query
    status: str  # up, down, connecting, idle (not connected yet), new (not in the bridge)
    error: str = ""
    tools: tuple[ToolView, ...] = ()
    oauth: bool = False
    signed_in: str = ""  # for oauth servers: in words
    secrets: tuple[tuple[str, str], ...] = ()  # (name, where it's found, or "missing")
    read_only: bool = False
    robinhood: bool = False
    wildcard: Tier | None = None  # tiers = { "*" = ... }


@dataclass
class Login:
    server: str
    started: datetime
    url: str = ""
    done: bool = False
    error: str = ""


@dataclass(frozen=True)
class TierChange:
    server: str
    tool: str
    old: Tier
    new: Tier

    @property
    def looser(self) -> bool:
        return TIER_RANK[self.new] < TIER_RANK[self.old]


@dataclass
class McpPanel:
    """What the MCP page shows and does. `bridge` gives the process's shared bridge, not
    yet started (it raises McpConfigError for a broken file); `store` holds oauth tokens
    (the OS keychain); `open_browser` opens the sign-in page on this machine; `keychain`
    raises when there's no keychain to save a sign-in in."""

    path: Path
    bridge: Callable[[], McpBridge]
    store: Any
    open_browser: Callable[[str], Any]
    log_dir: Path | None = None
    keychain: Callable[[], Any] = lambda: None
    environ: Mapping[str, str] | None = None
    keyring_get: Callable[[str, str], str | None] | None = None
    login_timeout: float = LOGIN_TIMEOUT
    load: Callable[[], list[McpServerConfig]] | None = None  # mcp.toml and plugins' servers
    login: Login | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _reconnecting: set[str] = field(default_factory=set)
    _starting: bool = False
    _bridge: McpBridge | None = None

    # -- reading -------------------------------------------------------------------------
    def read(self) -> tuple[list[McpServerConfig], str, str]:
        """The servers in mcp.toml, the file's digest, and what's wrong with it ("")."""
        seen = mcpfile.digest(self.path)
        try:
            return (self.load() if self.load is not None else load_mcp_config(self.path)), seen, ""
        except McpConfigError as exc:
            return [], seen, str(exc)

    def _running(self) -> McpBridge | None:
        """The shared bridge, started in the background on first use."""
        if self._bridge is None:
            try:
                self._bridge = self.bridge()
            except McpConfigError:
                return None
        bridge = self._bridge
        with self._lock:
            if not bridge.started and not self._starting:
                self._starting = True
                threading.Thread(target=self._start, args=(bridge,), daemon=True).start()
        return bridge

    def _start(self, bridge: McpBridge) -> None:
        try:
            bridge.start()
        finally:
            self._starting = False

    def busy(self) -> bool:
        """Whether something is still going on (connecting or signing in)."""
        bridge = self._bridge
        connecting = bridge is not None and any(s.connecting for s in bridge.states.values())
        signing = self.login is not None and not self.login.done
        return self._starting or bool(self._reconnecting) or connecting or signing

    def views(self) -> tuple[list[ServerView], str, str]:
        configs, seen, problem = self.read()
        bridge = self._running() if configs else None
        return [self._view(c, bridge) for c in configs], seen, problem

    def _view(self, config: McpServerConfig, bridge: McpBridge | None) -> ServerView:
        state = bridge.states.get(config.name) if bridge is not None else None
        if config.name in self._reconnecting or (state is not None and state.connecting):
            status, error = "connecting", ""
        elif state is None:
            status, error = ("new", "") if bridge is not None and bridge.started else ("idle", "")
        elif state.up:
            status, error = "up", ""
        elif state.error:
            status, error = "down", state.mask(state.error)
        else:
            status, error = ("connecting", "") if self._starting else ("idle", "")
        tools: list[ToolView] = []
        robinhood = _is_robinhood(config)
        for info in state.tools if state is not None else []:
            name, hint = info["name"], bool(info["read_only_hint"])
            if tool_name(config.name, name) is None:
                why = "skipped: the name has characters agent tools can't use"
                tools.append(ToolView(name, None, "", hint, why, False))
                continue
            if not config.shows(name, hint):
                why = (
                    "hidden: read_only is on and the server doesn't say it only reads"
                    if config.read_only and not hint
                    else "hidden: not in this server's tools list"
                )
                tools.append(ToolView(name, None, "", hint, why, False))
                continue
            tier = config.tier_for(name, hint)
            if name in config.tiers:
                source = "set in mcp.toml"
            elif "*" in config.tiers:
                source = 'every tool ("*")'
            elif config.read_only and hint:
                source = "read-only server: the server says it only reads"
            else:
                source = "no tier yet: asks before every call"
            running = state.config.tier_for(name, hint) if state is not None else None
            tools.append(
                ToolView(
                    name,
                    tier,
                    source,
                    hint,
                    can_loosen=not (robinhood and not hint),
                    running=running if running is not None and running != tier else None,
                )
            )
        return ServerView(
            name=config.name,
            transport=config.transport,
            where=_where(config),
            status=status,
            error=error,
            tools=tuple(tools),
            oauth=config.oauth,
            signed_in=self._signed_in(config.name) if config.oauth else "",
            secrets=tuple(
                (
                    n,
                    find_secret(
                        config.name, n, self._env(), self.keyring_get, bare=not config.origin
                    )[1]
                    or "missing",
                )
                for n in config.secret_names()
            ),
            read_only=config.read_only,
            robinhood=robinhood,
            wildcard=config.tiers.get("*"),
        )

    def _env(self) -> Mapping[str, str]:
        import os

        return os.environ if self.environ is None else self.environ

    def _signed_in(self, server: str) -> str:
        try:
            data = json.loads(self.store.get(server) or "{}")
        except (ValueError, TypeError):
            data = {}
        if not isinstance(data, dict) or not data.get("tokens"):
            return "not signed in"
        expires = data.get("expires_at")
        if isinstance(expires, int | float) and expires < time.time():
            return "signed in (the access token has expired; it's refreshed on connect)"
        return "signed in"

    # -- doing ---------------------------------------------------------------------------
    def _config(self, server: str) -> McpServerConfig:
        configs, _, problem = self.read()
        if problem:
            raise ValueError(problem)
        match = next((c for c in configs if c.name == server), None)
        if match is None:
            raise ValueError(f"no server {server!r} in {self.path}")
        return match

    def reconnect(self, server: str) -> str:
        """Connect a server again (as mcp.toml says now), in the background."""
        try:
            config = self._config(server)
        except ValueError as exc:
            return f"Nothing done: {exc}."
        bridge = self._running()
        if bridge is None:
            return "Nothing done: the MCP bridge couldn't be opened."
        with self._lock:
            if server in self._reconnecting:
                return f"Already reconnecting {server}."
            self._reconnecting.add(server)
        threading.Thread(target=self._reconnect, args=(bridge, config), daemon=True).start()
        return f"Reconnecting {server}. This page shows when it's done."

    def _reconnect(self, bridge: McpBridge, config: McpServerConfig) -> None:
        try:
            bridge.reconnect(config.name, config)
        except Exception:
            pass  # the server's row says what went wrong
        finally:
            self._reconnecting.discard(config.name)

    def sign_in(self, server: str) -> str:
        """`opentrader mcp login` for one server: forget its old sign-in, open the sign-in
        page in a browser on this machine, wait (in the background) for the page to come
        back to 127.0.0.1, save the tokens in the keychain, then reconnect the server."""
        try:
            config = self._config(server)
        except ValueError as exc:
            return f"Nothing done: {exc}."
        if not config.oauth:
            return f"Nothing done: {server} doesn't use oauth = true."
        with self._lock:
            if self.login is not None and not self.login.done:
                return f"Already signing in to {self.login.server}. Finish that first."
            self.login = login = Login(server, datetime.now(UTC))
        threading.Thread(target=self._sign_in, args=(config, login), daemon=True).start()
        return (
            f"Signing in to {server}: a browser window opens on this machine. Finish there "
            f"within {self.login_timeout / 60:.0f} minutes."
        )

    def _sign_in(self, config: McpServerConfig, login: Login) -> None:
        def opened(url: str) -> None:
            login.url = url
            try:
                self.open_browser(url)
            except Exception:
                pass  # the page shows the link too

        try:
            self.keychain()  # the tokens are kept there; refuse before forgetting the old ones
            self.store.delete(config.name)  # a fresh sign-in, as `mcp login` does
            bridge = McpBridge(
                [config],
                environ=self.environ,
                keyring_get=self.keyring_get,
                log_dir=self.log_dir,
                oauth_store=self.store,
                login=opened,
                connect_timeout=self.login_timeout + 30,
            ).start()
            try:
                login.error = bridge.errors().get(config.name, "")
            finally:
                bridge.close()
        except Exception as exc:
            login.error = f"{type(exc).__name__}: {exc}"
        finally:
            login.done = True
        if not login.error:
            running = self._running()
            if running is not None:
                self._reconnecting.add(config.name)
                self._reconnect(running, config)

    def set_tier(self, server: str, tool: str, tier: str, confirm: bool, seen: str) -> TierChange:
        """Change one tool's tier (see the module's rules). Raises ValueError with what to
        do when it isn't allowed or the file couldn't be changed."""
        try:
            new = Tier(tier)
        except ValueError:
            raise ValueError(f"{tier!r} isn't a tier") from None
        config = self._config(server)
        bridge = self._bridge
        state = bridge.states.get(server) if bridge is not None else None
        info = next((t for t in state.tools if t["name"] == tool), None) if state else None
        if info is None:
            raise ValueError(
                f"{server} has no tool {tool!r} that opentrader has seen. Connect it first: "
                "its tools, and whether they only read, come from the server"
            )
        hint = bool(info["read_only_hint"])
        if not config.shows(tool, hint) or tool_name(server, tool) is None:
            raise ValueError(f"{tool} is hidden on {server}; its tier can't be set here")
        old = config.tier_for(tool, hint)
        change = TierChange(server, tool, old, new)
        if change.looser:
            if _is_robinhood(config) and not hint:
                raise ValueError(
                    f"{tool} isn't marked read-only by Robinhood, and could trade real money "
                    "outside opentrader's risk checks. It can't be loosened from the browser"
                )
            if not confirm:
                raise ValueError(
                    f"{tool} would run without asking ({old.value} to {new.value}). Tick the "
                    "box to confirm that you trust it to"
                )
        if old == new and tool in config.tiers:
            return change
        mcpfile.set_tier(self.path, server, tool, new, seen, plugin=bool(config.origin))
        if state is not None and bridge is not None:
            # only this tool's tier changes in the running bridge; anything else edited in
            # the file by hand waits for a reconnect, as it would for a restart
            bridge.set_tiers(server, {**state.config.tiers, tool: new})
        return change


def _is_robinhood(config: McpServerConfig) -> bool:
    host = urlsplit(config.url or "").hostname or ""
    return host == ROBINHOOD_HOST or host.endswith("." + ROBINHOOD_HOST)


def _where(config: McpServerConfig) -> str:
    if config.command:
        return " ".join([config.command, *config.args])
    url = urlsplit(config.url or "")
    host = url.hostname or ""
    port = f":{url.port}" if url.port else ""
    return f"{url.scheme}://{host}{port}{url.path}"  # no user, password or query
