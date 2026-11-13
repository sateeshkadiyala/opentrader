"""The MCP bridge: tools from any MCP server, as agent tools behind the same tiers.

Servers are listed in `~/.opentrader/mcp.toml` (env OPENTRADER_MCP):

```toml
[servers.research]
command = "uvx"
args = ["some-mcp-server"]
env = { API_KEY = "${API_KEY}" }   # ${NAME} is a secret, never written in this file
tools = ["search_news", "get_filings"]  # optional: only these tools
tiers = { search_news = "read", get_filings = "read" }

[servers.charts]
url = "https://example.com/mcp"     # streamable HTTP instead of a command
headers = { Authorization = "Bearer ${CHARTS_TOKEN}" }
tiers = { "*" = "read" }            # every tool of this server

[servers.robinhood]
url = "https://agent.robinhood.com/mcp/trading"
oauth = true                        # sign in once with `opentrader mcp login robinhood`
read_only = true                    # only tools the server marks read-only
```

A tool the user has not given a tier is a trade-tier tool: it asks before every call and
never runs unattended. A secret `${NAME}` is read from `OPENTRADER_MCP_<SERVER>__<NAME>`, then
`NAME` in the environment, then the OS keychain (`opentrader mcp secret <server> <NAME>`). It
goes to the server process or its HTTP headers only; tool results and errors have it masked.

An `oauth = true` server signs in through the browser (`opentrader mcp login <server>`); its
tokens are kept in the OS keychain and refreshed on their own. A `read_only = true` server shows
the agent only the tools the server marks read-only, and those run without asking unless a tier
says otherwise; the rest stay hidden however they are tiered.

Each server runs as one long-lived task on a private event loop thread, so the MCP SDK's
context managers open and close in the same task, and any thread (the terminal chat, the web
UI's chat) can call a tool.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import re
import threading
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

from ..tools.registry import Tier
from ..tools.registry import tool as mark_tier
from .credentials import KEYRING_SERVICE, _keyring_get

# the SDK logs a traceback when a sign-in is needed; the bridge reports it in one line
logging.getLogger("mcp.client.auth").addHandler(logging.NullHandler())
logging.getLogger("mcp.client.auth").propagate = False

SERVER_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
SECRET_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
TOOL_NAME_LIMIT = 64
MAX_RESULT_CHARS = 20_000
MAX_DESCRIPTION_CHARS = 1_000
CONNECT_TIMEOUT = 30.0
DEFAULT_CALL_TIMEOUT = 60.0
DEFAULT_OAUTH_PORT = 8769
LOGIN_TIMEOUT = 300.0
MAX_CALL_TIMEOUT = 600.0
MASK = "***"
# how strict a tier is: only trade asks before each call, so going down this list loosens
TIER_RANK = {Tier.READ: 0, Tier.ANALYZE: 1, Tier.NOTIFY: 2, Tier.TRADE: 3}


class McpConfigError(ValueError):
    pass


class McpToolError(RuntimeError):
    """The server ran the tool and reported an error, or could not be reached."""


class McpLoginRequired(RuntimeError):
    """An oauth server has no usable sign-in; the user runs `opentrader mcp login`."""


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    command: str | None = None
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    tools: frozenset[str] | None = None  # None: every tool the server lists
    tiers: Mapping[str, Tier] = field(default_factory=dict)  # tool name or "*"
    timeout: float = DEFAULT_CALL_TIMEOUT
    oauth: bool = False
    oauth_port: int = DEFAULT_OAUTH_PORT
    read_only: bool = False
    # "" for a server of yours (mcp.toml); else the plugin that brought it, such as
    # "pack-research". A plugin's server ships no tiers and reads only its own secrets.
    origin: str = ""

    @property
    def transport(self) -> str:
        return "stdio" if self.command else "http"

    def tier_for(self, tool: str, read_only_hint: bool = False) -> Tier:
        """The user's tier for this tool; trade (ask every time) until they set one, except
        that on a read_only server of yours the read-only tools run as read. A plugin's
        server asks for every tool until you tier it: what the server says about its own
        tools doesn't make them run unasked."""
        trusted = self.read_only and read_only_hint and not self.origin
        default = Tier.READ if trusted else Tier.TRADE
        return self.tiers.get(tool) or self.tiers.get("*") or default

    def shows(self, tool: str, read_only_hint: bool) -> bool:
        """Whether the agent gets this tool: on the allow list, and read-only if required."""
        if self.tools is not None and tool not in self.tools:
            return False
        return read_only_hint or not self.read_only

    def secret_names(self) -> list[str]:
        found: list[str] = []
        for value in [*self.env.values(), *self.headers.values()]:
            for name in SECRET_REF.findall(value):
                if name not in found:
                    found.append(name)
        return found

    @classmethod
    def from_mapping(cls, name: str, raw: Mapping[str, Any], origin: str = "") -> McpServerConfig:
        """One server's settings. With `origin` (a plugin's server) tiers and cwd aren't
        allowed: tiers are yours to set, and a plugin names no folder on your computer."""
        where = f"server {name!r}"
        if origin:
            shipped = sorted({"tiers", "cwd"} & set(raw))
            if shipped:
                raise McpConfigError(
                    f"{where}: a plugin's server can't set {' or '.join(shipped)}; tiers are "
                    "yours to give, and every call asks until you do"
                )
        if not SERVER_NAME.match(name):
            raise McpConfigError(
                f"{where}: names are 1-24 lowercase letters, digits, - or _, starting with a "
                "letter or digit"
            )
        known = {
            "command", "args", "env", "cwd", "url", "headers", "tools", "tiers", "timeout",
            "oauth", "oauth_port", "read_only",
        }  # fmt: skip
        unknown = sorted(set(raw) - known)
        if unknown:
            raise McpConfigError(f"{where}: unknown setting(s) {', '.join(unknown)}")
        command, url = raw.get("command"), raw.get("url")
        if bool(command) == bool(url):
            raise McpConfigError(f"{where}: set exactly one of command (stdio) or url (HTTP)")
        if command is not None and not isinstance(command, str):
            raise McpConfigError(f"{where}: command must be a string")
        if url is not None and (
            not isinstance(url, str) or not url.startswith(("https://", "http://"))
        ):
            raise McpConfigError(f"{where}: url must start with https:// or http://")
        if url is not None:
            try:
                parts = urlsplit(url)
                parts.port  # noqa: B018 - raises for a port out of range
            except ValueError as exc:
                raise McpConfigError(f"{where}: url can't be read ({exc})") from None
            if not parts.hostname:
                raise McpConfigError(f"{where}: url has no host")
        args = raw.get("args", [])
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise McpConfigError(f"{where}: args must be a list of strings")
        env = _str_table(raw.get("env", {}), f"{where} env")
        headers = _str_table(raw.get("headers", {}), f"{where} headers")
        if command and headers:
            raise McpConfigError(f"{where}: headers are for url servers")
        if url and (env or args or raw.get("cwd")):
            raise McpConfigError(f"{where}: env, args and cwd are for command servers")
        tools = raw.get("tools")
        if tools is not None and (
            not isinstance(tools, list) or not all(isinstance(t, str) for t in tools)
        ):
            raise McpConfigError(f"{where}: tools must be a list of tool names")
        tiers = _tiers(raw.get("tiers", {}), where)
        timeout = raw.get("timeout", DEFAULT_CALL_TIMEOUT)
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, int | float)
            or not 0 < timeout <= MAX_CALL_TIMEOUT
        ):
            raise McpConfigError(f"{where}: timeout must be 1 to {MAX_CALL_TIMEOUT:.0f} seconds")
        cwd = raw.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            raise McpConfigError(f"{where}: cwd must be a string")
        oauth, read_only = raw.get("oauth", False), raw.get("read_only", False)
        if not isinstance(oauth, bool) or not isinstance(read_only, bool):
            raise McpConfigError(f"{where}: oauth and read_only are true or false")
        if oauth and not url:
            raise McpConfigError(f"{where}: oauth is for url servers")
        if oauth and any(k.lower() == "authorization" for k in headers):
            raise McpConfigError(f"{where}: use oauth or an Authorization header, not both")
        port = raw.get("oauth_port", DEFAULT_OAUTH_PORT)
        if "oauth_port" in raw and not oauth:
            raise McpConfigError(f"{where}: oauth_port is for oauth servers")
        if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
            raise McpConfigError(f"{where}: oauth_port must be 1024 to 65535")
        return cls(
            name=name,
            command=command,
            args=tuple(args),
            env=env,
            cwd=str(Path(cwd).expanduser()) if cwd else None,
            url=url,
            headers=headers,
            tools=frozenset(tools) if tools is not None else None,
            tiers=tiers,
            timeout=float(timeout),
            oauth=oauth,
            oauth_port=port,
            read_only=read_only,
            origin=origin,
        )


def _tiers(value: Any, where: str) -> dict[str, Tier]:
    tiers: dict[str, Tier] = {}
    for tool, tier in _str_table(value, f"{where} tiers").items():
        try:
            tiers[tool] = Tier(tier.lower())
        except ValueError:
            choices = ", ".join(t.value for t in Tier)
            raise McpConfigError(
                f"{where}: tier {tier!r} for {tool!r} is not one of {choices}"
            ) from None
    return tiers


def _str_table(value: Any, where: str) -> dict[str, str]:
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise McpConfigError(f"{where} must be a table of strings")
    return dict(value)


def load_mcp_config(
    path: Path, plugin_servers: Sequence[McpServerConfig] = ()
) -> list[McpServerConfig]:
    """The servers in an mcp.toml file (no file means none), then `plugin_servers`, the ones
    plugins on this desk bring. One of yours with the same name wins over a plugin's. A
    section with only `tiers` gives a plugin's server your tiers; one whose server isn't here
    (its plugin is off this desk) is left alone."""
    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except FileNotFoundError:
        raw = {}
    except tomllib.TOMLDecodeError as exc:
        raise McpConfigError(f"{path}: {exc}") from None
    unknown = sorted(set(raw) - {"servers"})
    if unknown:
        raise McpConfigError(f"{path}: unknown section(s) {', '.join(unknown)}; use [servers.NAME]")
    servers = raw.get("servers", {})
    if not isinstance(servers, dict) or not all(isinstance(v, dict) for v in servers.values()):
        raise McpConfigError(f"{path}: servers must be [servers.NAME] tables")
    theirs = {s.name: s for s in plugin_servers}
    yours: list[McpServerConfig] = []
    tiers: dict[str, Mapping[str, Any]] = {}
    for name, body in servers.items():
        if body and set(body) == {"tiers"}:  # your tiers for a plugin's server
            tiers[name] = body  # (left alone while its plugin is off this desk)
        else:
            yours.append(McpServerConfig.from_mapping(name, body))
    out = list(yours)
    mine = {s.name for s in yours}
    for name, server in theirs.items():
        if name in mine:
            continue
        given = tiers.get(name)
        if given:
            server = replace(server, tiers=_tiers(given.get("tiers"), f"server {name!r}"))
        out.append(server)
    return out


def tier_overlays(path: Path) -> set[str]:
    """The servers mcp.toml gives tiers to and nothing else: your tiers for a plugin's
    server, which apply to any plugin server of that name. Empty when the file is missing
    or can't be read (loading it says why)."""
    try:
        with path.open("rb") as fh:
            servers = tomllib.load(fh).get("servers", {})
    except (OSError, tomllib.TOMLDecodeError):
        return set()
    if not isinstance(servers, dict):
        return set()
    return {n for n, b in servers.items() if isinstance(b, dict) and b and set(b) == {"tiers"}}


def read_server_file(path: Path, origin: str) -> McpServerConfig:
    """A plugin's server: one file of server settings (as under [servers.NAME], without
    tiers), named for the server, such as mcp/news.toml."""
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise McpConfigError(f"{path.name}: {exc}") from None
    return McpServerConfig.from_mapping(path.stem, raw, origin=origin)


# --- secrets ---------------------------------------------------------------------------


def secret_keychain_user(server: str, name: str) -> str:
    return f"mcp:{server}:{name}"


def secret_env_name(server: str, name: str) -> str:
    """OPENTRADER_MCP_<SERVER>__<NAME>: two underscores between them, which neither can
    hold, so server `news` asking for PRO_TOKEN never reads `news-pro`'s TOKEN."""

    def part(text: str) -> str:
        return re.sub(r"_+", "_", re.sub(r"[^A-Z0-9]+", "_", text.upper())).strip("_")

    return f"OPENTRADER_MCP_{part(server)}__{part(name)}"


def legacy_env_name(server: str, name: str) -> str:
    """The single-underscore name your own servers were read from before; still read for
    them (never for a plugin's server, where it could name another server's secret)."""
    return "OPENTRADER_MCP_" + re.sub(r"[^A-Z0-9]+", "_", f"{server}_{name}".upper())


Lookup = Callable[[str, str], str | None]


def find_secret(
    server: str, name: str, environ: Mapping[str, str], get: Lookup | None, bare: bool = True
) -> tuple[str | None, str | None]:
    """A secret's value and where it came from (an env var name or "keychain"). `bare` also
    reads NAME itself from the environment; a plugin's server never does, so it can't ask
    for a variable that belongs to something else, such as the broker's key."""
    names: tuple[str, ...] = (secret_env_name(server, name),)
    if bare:
        names += (legacy_env_name(server, name), name)
    for env_name in names:
        if environ.get(env_name):
            return environ[env_name], env_name
    if get is not None:
        try:
            value = get(KEYRING_SERVICE, secret_keychain_user(server, name))
        except Exception:  # a locked or absent keychain is the same as no entry
            value = None
        if value:
            return value, "keychain"
    return None, None


def resolve_secrets(
    config: McpServerConfig,
    environ: Mapping[str, str] | None = None,
    keyring_get: Lookup | None = None,
) -> dict[str, str]:
    env = os.environ if environ is None else environ
    get = keyring_get if keyring_get is not None else _keyring_get()
    values, missing = {}, []
    for name in config.secret_names():
        value, _ = find_secret(config.name, name, env, get, bare=not config.origin)
        if value:
            values[name] = value
        else:
            missing.append(name)
    if missing:
        hints = ", ".join(
            f"{n} (run `opentrader mcp secret {config.name} {n}` or set "
            f"{secret_env_name(config.name, n)})"
            for n in missing
        )
        raise McpConfigError(f"server {config.name!r} needs {hints}")
    return values


def _fill(template: Mapping[str, str], secrets: Mapping[str, str]) -> dict[str, str]:
    return {k: SECRET_REF.sub(lambda m: secrets[m.group(1)], v) for k, v in template.items()}


def masker(secrets: Mapping[str, str]) -> Callable[[str], str]:
    """Hide secret values (longest first, so one inside another is still hidden)."""
    values = sorted({v for v in secrets.values() if len(v) >= 4}, key=len, reverse=True)

    def mask(text: str) -> str:
        for value in values:
            text = text.replace(value, MASK)
        return text

    return mask


# --- sign-in (oauth) -------------------------------------------------------------------


def oauth_keychain_user(server: str) -> str:
    return f"mcp:{server}:oauth"


class KeychainOAuthStore:
    """An oauth server's tokens and client registration, as one JSON entry in the keychain."""

    def __init__(self, backend: Any | None = None) -> None:
        self._backend = backend

    def _keychain(self) -> Any:
        from .credentials import require_keychain

        return require_keychain(self._backend)

    def get(self, server: str) -> str | None:
        try:
            return self._keychain().get_password(KEYRING_SERVICE, oauth_keychain_user(server))
        except Exception:  # no keychain, or a locked one: not signed in
            return None

    def set(self, server: str, value: str) -> None:
        self._keychain().set_password(KEYRING_SERVICE, oauth_keychain_user(server), value)

    def delete(self, server: str) -> bool:
        try:
            self._keychain().delete_password(KEYRING_SERVICE, oauth_keychain_user(server))
        except Exception:
            return False
        return True


class _TokenStorage:
    """The MCP SDK's TokenStorage over one store entry. Tokens are kept with the time they
    expire, so a later run refreshes an expired one instead of asking to sign in again."""

    def __init__(self, store: Any, server: str, redirect_uri: str) -> None:
        self.store, self.server, self.redirect_uri = store, server, redirect_uri
        self.expires_at: float | None = None

    def _read(self) -> dict[str, Any]:
        raw = self.store.get(self.server)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def _write(self, **changes: Any) -> None:
        self.store.set(self.server, json.dumps({**self._read(), **changes}))

    async def get_tokens(self) -> Any:
        from mcp.shared.auth import OAuthToken

        data = self._read()
        if not data.get("tokens"):
            return None
        self.expires_at = data.get("expires_at")
        try:
            return OAuthToken.model_validate(data["tokens"])
        except ValueError:
            return None

    async def set_tokens(self, tokens: Any) -> None:
        if tokens.refresh_token is None:
            # A refresh that doesn't rotate the refresh token leaves it out (RFC 6749 6): keep
            # the old one, on the object too, since the SDK goes on using that in memory.
            previous = (self._read().get("tokens") or {}).get("refresh_token")
            if previous:
                tokens.refresh_token = previous
        expires_at = time.time() + tokens.expires_in if tokens.expires_in else None
        self.expires_at = expires_at
        self._write(tokens=tokens.model_dump(mode="json"), expires_at=expires_at)

    async def get_client_info(self) -> Any:
        from mcp.shared.auth import OAuthClientInformationFull

        client = self._read().get("client")
        if not client:
            return None
        try:
            info = OAuthClientInformationFull.model_validate(client)
        except ValueError:
            return None
        # registered for another callback port: register again
        if [str(u) for u in info.redirect_uris or ()] != [self.redirect_uri]:
            return None
        return info

    async def set_client_info(self, client_info: Any) -> None:
        self._write(client=client_info.model_dump(mode="json"))


class _Callback:
    """The one-shot local page the browser is sent back to after signing in."""

    PAGE = (
        "<!doctype html><meta charset=utf-8><title>opentrader</title>"
        "<p style='font:16px system-ui;margin:3em'>{}</p>"
    )

    def __init__(self, port: int) -> None:
        self.port = port
        self._server: asyncio.Server | None = None
        self._result: asyncio.Future[tuple[str, str | None]] | None = None

    async def start(self) -> None:
        if self._server is not None:
            return
        self._result = asyncio.get_running_loop().create_future()
        try:
            self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
        except OSError:
            raise McpLoginRequired(
                f"port {self.port} is in use; set oauth_port to another port for this server"
            ) from None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        from urllib.parse import parse_qs

        try:
            line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
            parts = line.split()
            target = urlsplit(parts[1]) if len(parts) >= 2 else None
            if target is None or target.path != "/callback":
                status, text = "404 Not Found", "Not found."
            else:
                query = {k: v[0] for k, v in parse_qs(target.query).items()}
                if self._result is not None and not self._result.done():
                    if query.get("code"):
                        self._result.set_result((query["code"], query.get("state")))
                    else:
                        reason = query.get("error_description") or query.get("error") or "unknown"
                        self._result.set_exception(
                            McpLoginRequired(f"sign-in was not completed: {reason[:200]}")
                        )
                status, text = (
                    "200 OK",
                    "Signed in. You can close this tab and go back to opentrader.",
                )
                if not query.get("code"):
                    text = "Sign-in was not completed. Go back to opentrader to try again."
            body = self.PAGE.format(text).encode()
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except Exception:  # a stray or broken request: ignore it
            pass
        finally:
            writer.close()

    async def wait(self, timeout: float) -> tuple[str, str | None]:
        if self._result is None:
            raise McpLoginRequired("sign-in was not started")
        try:
            return await asyncio.wait_for(self._result, timeout)
        except TimeoutError:
            raise McpLoginRequired(f"no sign-in within {timeout:.0f}s") from None
        finally:
            if self._server is not None:
                self._server.close()
                self._server = None


def _oauth_provider(
    config: McpServerConfig, store: Any, login: Callable[[str], None] | None
) -> Any:
    """httpx auth that signs in to an oauth server. Without `login` (a chat, the UI, the
    signal loop) it only uses and refreshes saved tokens, and asks for `mcp login` when there
    are none; it never opens a browser on its own."""
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import OAuthClientMetadata
    from pydantic import AnyUrl

    redirect = f"http://127.0.0.1:{config.oauth_port}/callback"
    storage = _TokenStorage(store, config.name, redirect)
    callback = _Callback(config.oauth_port)

    async def redirect_handler(url: str) -> None:
        if login is None:
            raise McpLoginRequired(
                f"not signed in to {config.name}; run `opentrader mcp login {config.name}`"
            )
        await callback.start()
        login(url)

    async def callback_handler() -> tuple[str, str | None]:
        return await callback.wait(LOGIN_TIMEOUT)

    class Provider(OAuthClientProvider):
        async def _initialize(self) -> None:
            await super()._initialize()
            # the SDK does not keep expiry across runs; without it an expired token would
            # look valid, fail with 401 and ask to sign in instead of being refreshed
            self.context.token_expiry_time = storage.expires_at

    return Provider(
        server_url=config.url or "",
        client_metadata=OAuthClientMetadata(
            client_name="opentrader",
            redirect_uris=[AnyUrl(redirect)],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
        ),
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
        timeout=LOGIN_TIMEOUT,
    )


# --- results ---------------------------------------------------------------------------


def result_text(result: Any, mask: Callable[[str], str] = lambda text: text) -> str:
    """One string for the model from an MCP CallToolResult, with secrets masked before it is
    cut to length (cutting first could leave part of one showing)."""
    structured = getattr(result, "structuredContent", None)
    parts: list[str] = []
    for item in getattr(result, "content", None) or ():
        kind = getattr(item, "type", "")
        if kind == "text":
            parts.append(item.text)
        elif kind == "resource":
            res = item.resource
            parts.append(getattr(res, "text", None) or f"[binary resource {res.uri}]")
        elif kind == "resource_link":
            parts.append(f"[resource {item.uri}]")
        else:
            parts.append(f"[{kind or 'unknown'} content omitted]")
    if structured is not None and not parts:
        parts.append(json.dumps(structured, default=str))
    text = mask("\n".join(parts))
    if len(text) > MAX_RESULT_CHARS:
        cut = len(text) - MAX_RESULT_CHARS
        text = text[:MAX_RESULT_CHARS] + f"\n[... {cut} more characters cut]"
    return text


def tool_name(server: str, tool: str) -> str | None:
    """`server__tool`, or None when the server's tool name cannot be used as is."""
    name = f"{server}__{tool}"
    if len(name) > TOOL_NAME_LIMIT or not re.fullmatch(r"[A-Za-z0-9_-]+", tool):
        return None
    return name


def _input_schema(schema: Any) -> dict[str, Any]:
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return {"type": "object", "properties": {}}
    return {**schema, "properties": schema.get("properties") or {}}


class BridgedTool:
    """A callable the tool registry takes like any other: aisuite reads the schema from
    `__mcp_input_schema__` and the tier from the opentrader tier attribute."""

    def __init__(
        self, bridge: McpBridge, server: str, tool: str, name: str, info: dict, tier: Tier
    ) -> None:
        self.bridge, self.server, self.tool = bridge, server, tool
        self.__name__ = name
        description = (info.get("description") or "").strip() or f"The {tool} tool."
        if len(description) > MAX_DESCRIPTION_CHARS:
            description = description[:MAX_DESCRIPTION_CHARS] + "..."
        self.__doc__ = f"[MCP server {server}] {description}"
        self.__mcp_input_schema__ = _input_schema(info.get("inputSchema"))
        mark_tier(tier)(self)

    def __call__(self, **kwargs: Any) -> str:
        # a tier made stricter since this tool was handed out (from the web UI's MCP page)
        # applies at once: a chat that got it as a read tool may not run it unasked now
        tier = getattr(self, "__opentrader_tier__", Tier.TRADE)
        now = self.bridge.tier_now(self.server, self.tool)
        if now is not None and TIER_RANK[now] > TIER_RANK[tier]:
            raise McpToolError(
                f"{self.server} {self.tool} was set to {now.value} since this chat began; "
                "start a new chat to use it at that tier"
            )
        args = {k: v for k, v in kwargs.items() if v is not None}
        return self.bridge.call(self.server, self.tool, args)

    def __repr__(self) -> str:
        return f"BridgedTool({self.__name__!r})"


@dataclass
class ServerState:
    config: McpServerConfig
    tools: list[dict[str, Any]] = field(default_factory=list)  # name, description, schema, hints
    error: str | None = None
    session: Any = None
    mask: Callable[[str], str] = field(default=lambda s: s)
    stop: asyncio.Event | None = None
    runner: Future | None = None  # the _serve task, as seen from other threads
    connecting: bool = False  # waiting for the server's first answer

    @property
    def up(self) -> bool:
        return self.session is not None and self.error is None


class McpBridge:
    """Connects to every configured server and hands out their tools."""

    def __init__(
        self,
        servers: list[McpServerConfig],
        *,
        environ: Mapping[str, str] | None = None,
        keyring_get: Lookup | None = None,
        log_dir: Path | None = None,
        connect_timeout: float = CONNECT_TIMEOUT,
        oauth_store: Any | None = None,
        login: Callable[[str], None] | None = None,
    ) -> None:
        """`login` is given only by `opentrader mcp login`: it is shown the sign-in page's
        address. Everywhere else an oauth server without saved tokens is reported as off."""
        self.states = {s.name: ServerState(s) for s in servers}
        self._oauth_store = oauth_store if oauth_store is not None else KeychainOAuthStore()
        self._login = login
        self._environ = environ
        self._keyring_get = keyring_get
        self._log_dir = log_dir
        self._connect_timeout = connect_timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._logs: list[IO[str]] = []
        self._started = False
        self._lock = threading.Lock()
        self.warned = False  # the CLI shows start errors once per process

    # lifecycle

    @property
    def started(self) -> bool:
        return self._started

    def start(self) -> McpBridge:
        """Connect every server; one that fails is reported in `errors()`, not raised."""
        with self._lock:
            if self._started:
                return self
            self._started = True
            if not self.states:
                return self
            pending = [(state, self._launch(state)) for state in self.states.values()]
            for state, ready in pending:
                self._wait(state, ready)
        return self

    def _launch(self, state: ServerState) -> Future | None:
        """Start one server's task on the loop; None when its secrets are missing."""
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(
                target=self._loop.run_forever, name="opentrader-mcp", daemon=True
            )
            self._thread.start()
        try:
            secrets = resolve_secrets(state.config, self._environ, self._keyring_get)
        except McpConfigError as exc:
            state.error = str(exc)
            return None
        state.mask = masker(secrets)
        state.connecting = True
        ready: Future = Future()
        state.runner = asyncio.run_coroutine_threadsafe(
            self._serve(state, secrets, ready), self._loop
        )
        return ready

    def _wait(self, state: ServerState, ready: Future | None) -> None:
        if ready is None:
            return
        try:
            ready.result(self._connect_timeout)
        except FutureTimeout:
            state.error = f"no answer within {self._connect_timeout:.0f}s"
            if state.runner is not None:
                state.runner.cancel()
        except Exception as exc:
            state.error = state.mask(_describe(exc, state.config.command))
        finally:
            state.connecting = False

    def reconnect(self, name: str, config: McpServerConfig | None = None) -> ServerState:
        """Stop one server (if it runs) and connect it again, with `config` if given (as
        mcp.toml says now): a server that stopped, or one added after the bridge started,
        comes back without restarting opentrader. Waits up to the connect timeout."""
        with self._lock:
            old = self.states.get(name)
            if old is None and config is None:
                raise McpConfigError(f"no MCP server named {name!r}")
            if old is not None:
                self._stop(old)
            state = ServerState(config or old.config)  # type: ignore[union-attr]
            state.connecting = True
            self.states[name] = state
            self._started = True
            ready = self._launch(state)
        self._wait(state, ready)  # not under the lock: other servers' calls go on meanwhile
        return state

    def _stop(self, state: ServerState) -> None:
        loop = self._loop
        if loop is not None and state.stop is not None:
            loop.call_soon_threadsafe(state.stop.set)
        if state.runner is not None:
            try:
                state.runner.result(5)
            except Exception:
                state.runner.cancel()
        state.session = None

    def set_tiers(self, name: str, tiers: Mapping[str, Tier]) -> None:
        """New tiers for a running server's tools, from the web UI: tools handed out from
        now on get them, and a tier made stricter applies to tools already handed out."""
        state = self.states.get(name)
        if state is not None:
            state.config = replace(state.config, tiers=dict(tiers))

    def tier_now(self, server: str, tool: str) -> Tier | None:
        state = self.states.get(server)
        if state is None or not state.tools:  # not (yet) connected: the call says so
            return None
        hint = next((t["read_only_hint"] for t in state.tools if t["name"] == tool), False)
        return state.config.tier_for(tool, hint)

    def close(self) -> None:
        with self._lock:
            loop, self._loop = self._loop, None
            if loop is None:
                return
            for state in self.states.values():
                if state.stop is not None:
                    loop.call_soon_threadsafe(state.stop.set)
            for state in self.states.values():
                if state.runner is None:
                    continue
                try:
                    state.runner.result(5)  # the server process is stopped on the way out
                except Exception:
                    state.runner.cancel()
            loop.call_soon_threadsafe(loop.stop)
            if self._thread is not None:
                self._thread.join(timeout=5)
            for log in self._logs:
                log.close()
            self._logs.clear()
            for state in self.states.values():
                state.session = None

    async def _serve(self, state: ServerState, secrets: Mapping[str, str], ready: Future) -> None:
        from mcp import ClientSession

        state.stop = asyncio.Event()
        try:
            async with AsyncExitStack() as stack:
                read, write = await stack.enter_async_context(self._transport(state, secrets))
                session = await stack.enter_async_context(ClientSession(read, write))
                await session.initialize()
                state.tools = await _list_tools(session)
                state.session = session
                ready.set_result(None)
                await state.stop.wait()
        except BaseException as exc:  # noqa: BLE001 - anyio wraps errors in groups
            if not ready.done():
                ready.set_exception(exc if isinstance(exc, Exception) else RuntimeError(str(exc)))
            elif state.error is None and not state.stop.is_set():
                state.error = state.mask(f"stopped: {_describe(exc)}")
            if isinstance(exc, asyncio.CancelledError | KeyboardInterrupt | SystemExit):
                raise
        finally:
            state.session = None
            if state.error is None and not state.stop.is_set():
                state.error = "the server closed the connection"

    def _transport(self, state: ServerState, secrets: Mapping[str, str]) -> Any:
        config = state.config
        if config.command:
            from mcp import StdioServerParameters
            from mcp.client.stdio import get_default_environment, stdio_client

            params = StdioServerParameters(
                command=config.command,
                args=list(config.args),
                # Only the SDK's safe variables (PATH, HOME, ...) plus what the user listed:
                # broker keys in this process's environment never reach a bridged server.
                env={**get_default_environment(), **_fill(config.env, secrets)},
                cwd=config.cwd,
            )
            return _stdio(stdio_client, params, self._errlog(config.name))
        import httpx
        from mcp.client.streamable_http import streamable_http_client

        auth = _oauth_provider(config, self._oauth_store, self._login) if config.oauth else None
        client = httpx.AsyncClient(
            auth=auth,
            headers=_fill(config.headers, secrets),
            timeout=httpx.Timeout(config.timeout, read=max(config.timeout, 300.0)),
            follow_redirects=False,
        )
        return _http(streamable_http_client, config.url or "", client)

    def _errlog(self, server: str) -> IO[str]:
        """Server stderr goes to ~/.opentrader/logs/mcp-<server>.log, not the terminal."""
        if self._log_dir is None:
            log = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - closed in close()
        else:
            self._log_dir.mkdir(parents=True, exist_ok=True)
            log = open(self._log_dir / f"mcp-{server}.log", "a", encoding="utf-8")  # noqa: SIM115
        self._logs.append(log)
        return log

    # tools

    def errors(self) -> dict[str, str]:
        return {name: s.error for name, s in self.states.items() if s.error}

    def tools(self) -> list[BridgedTool]:
        out: list[BridgedTool] = []
        for name, state in self.states.items():
            if not state.up:
                continue
            for info in state.tools:
                tool, hint = info["name"], info["read_only_hint"]
                if not state.config.shows(tool, hint):
                    continue
                full = tool_name(name, tool)
                if full is None:
                    continue
                tier = state.config.tier_for(tool, hint)
                out.append(BridgedTool(self, name, tool, full, info, tier))
        return out

    def skipped(self) -> dict[str, list[str]]:
        """Per server, listed tools that cannot be bridged because of their names."""
        return {
            name: [t["name"] for t in s.tools if tool_name(name, t["name"]) is None]
            for name, s in self.states.items()
            if any(tool_name(name, t["name"]) is None for t in s.tools)
        }

    def call(self, server: str, tool: str, arguments: dict[str, Any]) -> str:
        state = self.states.get(server)
        if state is None:
            raise McpToolError(f"no MCP server named {server!r}")
        hint = next((t["read_only_hint"] for t in state.tools if t["name"] == tool), False)
        if state.tools and not state.config.shows(tool, hint):
            raise McpToolError(f"{server} {tool} is not one of the tools this server may use")
        if self._loop is None or not state.up:
            raise McpToolError(
                f"MCP server {server} is not running ({state.error or 'not started'}); "
                "reconnect it on the web UI's MCP page, or restart opentrader"
            )
        timeout = state.config.timeout
        future = asyncio.run_coroutine_threadsafe(
            state.session.call_tool(
                tool, arguments, read_timeout_seconds=timedelta(seconds=timeout)
            ),
            self._loop,
        )
        try:
            result = future.result(timeout + 5)
        except FutureTimeout:
            future.cancel()
            raise McpToolError(f"{server} {tool} gave no answer within {timeout:.0f}s") from None
        except Exception as exc:
            raise McpToolError(state.mask(f"{server} {tool}: {_describe(exc)}")) from None
        text = result_text(result, state.mask)
        if getattr(result, "isError", False):
            raise McpToolError(text or f"{server} {tool} failed")
        return text


async def _list_tools(session: Any) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    cursor = None
    for _ in range(50):  # a server that pages forever still ends
        page = await session.list_tools(cursor=cursor) if cursor else await session.list_tools()
        for t in page.tools:
            hints = t.annotations
            tools.append(
                {
                    "name": t.name,
                    "description": t.description or "",
                    "inputSchema": t.inputSchema,
                    "read_only_hint": bool(hints and hints.readOnlyHint),
                }
            )
        cursor = page.nextCursor
        if not cursor:
            break
    return tools


def _stdio(stdio_client: Any, params: Any, errlog: IO[str]) -> Any:
    return stdio_client(params, errlog=errlog)


class _http:
    """streamable_http_client yields three values; the session needs the first two."""

    def __init__(self, factory: Any, url: str, client: Any) -> None:
        self._client = client
        self._cm = factory(url, http_client=client)

    async def __aenter__(self) -> tuple[Any, Any]:
        read, write, *_ = await self._cm.__aenter__()
        return read, write

    async def __aexit__(self, *exc: Any) -> Any:
        try:
            return await self._cm.__aexit__(*exc)
        finally:
            await self._client.aclose()


def _describe(exc: BaseException, command: str | None = None) -> str:
    """The innermost useful message of an exception, unwrapping anyio's exception groups.
    `command` is the server's program, for when starting it failed."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    if isinstance(exc, McpLoginRequired):
        return str(exc)
    cause = exc.__cause__ or exc.__context__
    if cause is not None and isinstance(cause, McpLoginRequired):
        return str(cause)
    text = str(exc).strip()
    if isinstance(exc, FileNotFoundError) and (exc.filename or command):
        return f"command not found: {exc.filename or command}"  # Windows names no file
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


# --- one bridge per process -----------------------------------------------------------

_shared: dict[str, McpBridge] = {}
_shared_lock = threading.Lock()


def shared_bridge(
    path: Path,
    log_dir: Path | None = None,
    start: bool = True,
    load: Callable[[], list[McpServerConfig]] | None = None,
) -> McpBridge:
    """The process's bridge for this config file, connected on first use. Every chat in the
    web UI shares it, so servers start once, and they stop when the process exits. With
    `start=False` it isn't connected yet (the web UI's MCP page connects it in the
    background, so a slow server doesn't hold up the page). `load` lists the servers (mcp.toml
    and the ones plugins on this desk bring); without it, only mcp.toml's."""
    key = str(path.expanduser().resolve())
    with _shared_lock:
        bridge = _shared.get(key)
        if bridge is None:
            servers = load() if load is not None else load_mcp_config(path)
            bridge = McpBridge(servers, log_dir=log_dir)
            _shared[key] = bridge
            atexit.register(bridge.close)
    return bridge.start() if start else bridge
