"""`connect`, `disconnect`, `connectors` and `mcp`: accounts, keys and bridged servers."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ..connectors import (
    AuthField,
    ConnectorError,
    ConnectorRef,
    ConnectorRegistry,
    KeychainUnavailableError,
    MissingCredentialsError,
    credential_sources,
    forget_credentials,
    oauth,
    require_keychain,
    resolve_credentials,
    store_credentials,
)
from ..connectors.credentials import env_names, store_name
from ..connectors.mcp import (
    KEYRING_SERVICE,
    LOGIN_TIMEOUT,
    KeychainOAuthStore,
    McpBridge,
    McpConfigError,
    find_secret,
    load_mcp_config,
    secret_keychain_user,
)
from ..core.paths import home
from ..core.ports import Port
from ..governance import (
    LiveAccounts,
    is_live_ref,
)
from ..journal import Journal
from ..tools import Tier
from ..triggers.config import LATE_START
from .common import connector_registry, mcp_path, mcp_servers, ref_mode


def _whole_number(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 0:
        raise argparse.ArgumentTypeError("must be zero or more")
    return value


def _find_connector(
    connectors: ConnectorRegistry, ref: str, out: Callable[[str], None] | None = None
) -> tuple[ConnectorRef, Any] | None:
    try:
        parsed = ConnectorRef.parse(ref)
        return parsed, connectors.get(parsed.connector)
    except (ValueError, ConnectorError) as exc:
        if out is None:
            print(f"error: {exc}", file=sys.stderr)
        else:
            out(f"  error: {exc}")
        return None


def _pass_interval(text: str) -> int:
    seconds = _whole_number(text)
    # jobs and the brief start within 30 minutes of their time or not at all
    if seconds > LATE_START.total_seconds():
        raise argparse.ArgumentTypeError("at most 1800 seconds, or jobs could miss their time")
    return seconds


def _ask(field: AuthField, tries: int = 3) -> str:
    """One field, asked for as its schema says: hidden for a secret, the choices and the
    default shown, and asked again (up to `tries` times) when the answer doesn't fit."""
    if field.help:
        print(f"  {field.label}: {field.help}")
    hints = []
    if field.choices:
        hints.append(" or ".join(field.choices))
    if field.default:
        hints.append(f"Enter for {field.default}")
    elif not field.required:
        hints.append("optional, Enter to skip")
    shown = f" ({'; '.join(hints)})" if hints else ""
    prompt = f"  {field.label}{shown}: "
    for attempt in range(tries):
        answer = getpass.getpass(prompt) if field.secret else input(prompt)
        try:
            return field.parse(answer)
        except ValueError as exc:
            if attempt == tries - 1:
                raise
            print(f"  {exc}; try again")
    raise AssertionError("unreachable")


def _usage(parsed: ConnectorRef, connector: Any) -> str:
    ports = connector.descriptor.ports
    if ports == {Port.NOTIFIER}:
        return (
            f'a [[notify]] entry with ref = "{parsed}" in automation.toml, then '
            f"`opentrader notify test {parsed}`"
        )
    if Port.SIGNALS in ports:
        return f"`opentrader chats {parsed}` to find chat ids, then a [[sources]] entry for it"
    flag = "--broker" if Port.BROKER in ports else "--data"
    return f"opentrader chat {flag} {parsed}"


def connect(ref: str, check: bool = True) -> int:
    """Ask for a connector's credentials, check them, and save them to the OS keychain."""
    found = _find_connector(connector_registry(), ref)
    if found is None:
        return 2
    parsed, connector = found
    desc = connector.descriptor
    mode = ref_mode(parsed)
    if mode not in desc.modes:
        print(f"error: {desc.title} has no {mode} mode", file=sys.stderr)
        return 2
    if not any(f.required or f.secret for f in desc.auth_fields):
        print(f"{desc.title} needs no keys; use it with: {_usage(parsed, connector)}")
        return 0
    required = [f for f in desc.auth_fields if f.required]
    names = ", ".join(env_names(desc.id, parsed.account, f)[-1] for f in required)
    try:
        require_keychain()
    except KeychainUnavailableError as exc:
        print(f"error: {exc}; set {names} in your environment instead", file=sys.stderr)
        return 1
    print(f"Connecting {desc.title} as {parsed}.")
    if desc.docs_url:
        print(f"Get these from {desc.docs_url}")
    store = store_name()
    if store == "the OS keychain":
        print("Values go to your OS keychain, not a file. The agent never sees them.")
    else:
        print(f"Values go to {store}, encrypted. The agent never sees them.")
    values: dict[str, str] = {}
    try:
        for field in desc.auth_fields:
            try:
                value = _ask(field)
            except ValueError as exc:
                print(f"error: {exc}; nothing was saved", file=sys.stderr)
                return 2
            if not value and field.required:
                print(f"error: {field.label} is required; nothing was saved", file=sys.stderr)
                return 2
            if value:
                values[field.key] = value
    except (EOFError, KeyboardInterrupt):
        print("\ncancelled; nothing was saved")
        return 1
    if check:
        try:
            result = connector.validate(values, mode, account=parsed.account or "default")
        except Exception as exc:
            result = None
            error = f"{type(exc).__name__}: {exc}"
        else:
            error = result.error
        if result is None or not result.ok:
            print(f"error: {parsed} refused these: {error}; nothing was saved", file=sys.stderr)
            return 1
        print(f"Checked: {result.identity or 'ok'}")
    try:
        written = store_credentials(desc, parsed.account, values)
    except KeychainUnavailableError as exc:
        print(f"error: {exc}; set {names} in your environment instead", file=sys.stderr)
        return 1
    print(f"Saved {len(written)} values to {store} (service 'opentrader').")
    if desc.oauth and oauth.forget_token(desc.id, parsed.account):
        print(f"These keys replace the {desc.title} sign-in {parsed} had.")
    if desc.oauth and oauth.has_token(desc.id, parsed.account):
        print(
            f"error: the {desc.title} sign-in for {parsed} couldn't be removed, and it wins "
            f"over keys; run `opentrader disconnect {parsed}`, then connect again",
            file=sys.stderr,
        )
        return 1
    for _field, source in credential_sources(desc, parsed.account):
        if source not in (None, "keychain"):
            print(f"note: {source} is set in your environment and wins over the keychain")
    print(f"Use it with: {_usage(parsed, connector)}")
    return 0


def live_enabled(ref: str, journal_path: str) -> bool:
    """Whether `opentrader live enable` is on for this ref, in this journal."""
    if not journal_path or not is_live_ref(ref):
        return False
    return LiveAccounts(Journal(journal_path)).get(ref) is not None


def connect_oauth(
    ref: str,
    journal_path: str = "",
    paste: bool = False,
    port: int = oauth.DEFAULT_PORT,
    open_browser: Callable[[str], Any] | None = None,
) -> int:
    """Connect an account by signing in at the broker, through the operator's OAuth app: a
    browser goes to the sign-in page and back to 127.0.0.1:<port>, or (`--paste`) the user
    pastes the address it landed on."""
    found = _find_connector(connector_registry(), ref)
    if found is None:
        return 2
    parsed, connector = found
    desc = connector.descriptor
    app = oauth.oauth_app(desc.id)
    if not desc.oauth or app is None:
        why = oauth.no_app(desc.title, desc.id) if desc.oauth else f"{desc.title} has no sign-in"
        print(f"error: {why}; or connect with keys: `opentrader connect {parsed}`", file=sys.stderr)
        return 2
    try:
        require_keychain()
    except KeychainUnavailableError as exc:
        print(f"error: {exc}; the sign-in is saved there", file=sys.stderr)
        return 1
    if not (1 if paste else 0) <= port <= 65535:  # 0, any free port: for tests, unregistered
        print(f"error: --oauth-port must be 1 to 65535, not {port}", file=sys.stderr)
        return 2
    mode = ref_mode(parsed)
    flows = oauth.Flows()
    callback = None
    if not paste:
        try:
            callback = oauth.LoopbackCallback(port)
        except OSError as exc:
            print(
                f"error: can't listen on 127.0.0.1:{port} ({exc.strerror or exc}); try --paste",
                file=sys.stderr,
            )
            return 1
    redirect = callback.redirect_uri if callback else f"http://127.0.0.1:{port}/callback"
    try:
        url = oauth.begin(
            connector,
            parsed,
            mode,
            app,
            redirect,
            flows,
            live_enabled=live_enabled(str(parsed), journal_path),
        )
    except oauth.OAuthError as exc:
        if callback is not None:
            callback.close()
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Connecting {desc.title} as {parsed} ({mode}). Sign in and allow access at:\n")
    print(f"  {url}\n")
    got: dict[str, str] | None
    if callback is None:
        print("The browser then goes to 127.0.0.1 and may show an error page; that's expected.")
        try:
            pasted = input("Paste the whole address from the browser's address bar: ")
        except (EOFError, KeyboardInterrupt):
            print("\ncancelled; nothing was saved")
            return 1
        code, state = oauth.code_from(pasted)
        if oauth.is_bare_code(pasted):
            state = flows.only()  # the code alone, as the user copied it: this sign-in's
        got = {"code": code, "state": state}
    else:
        if open_browser is None:
            import webbrowser

            open_browser = webbrowser.open
        try:
            open_browser(url)
        except Exception:
            pass
        print(f"Waiting up to {oauth.FLOW_SECONDS // 60} minutes for the browser (Ctrl-C stops).")
        try:
            got = callback.wait(flows.only())
        except KeyboardInterrupt:
            print("\ncancelled; nothing was saved")
            return 1
        if got is None:
            print("error: no sign-in came back in time; nothing was saved", file=sys.stderr)
            return 1
    try:
        _, identity = oauth.finish(
            connector,
            app,
            flows,
            got.get("state", ""),
            got.get("code", ""),
            error=got.get("error_description") or got.get("error", ""),
        )
    except (oauth.OAuthError, KeychainUnavailableError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(
        f"Connected: {identity}. The sign-in is saved to {store_name()}; the agent never sees it."
    )
    print(f"Use it with: {_usage(parsed, connector)}")
    return 0


def connect_oauth_app(connector_id: str) -> int:
    """The operator saves the OAuth app's client id and secret, once."""
    found = _find_connector(connector_registry(), connector_id)
    if found is None:
        return 2
    _, connector = found
    desc = connector.descriptor
    if not desc.oauth:
        print(f"error: {desc.title} has no sign-in", file=sys.stderr)
        return 2
    try:
        backend = require_keychain()
        client_id = input(f"  {desc.title} OAuth client id: ").strip()
        secret = getpass.getpass(f"  {desc.title} OAuth client secret: ").strip()
    except KeychainUnavailableError as exc:
        id_env, secret_env = oauth.app_env_names(desc.id)
        print(f"error: {exc}; set {id_env} and {secret_env} instead", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\ncancelled; nothing was saved")
        return 1
    if not client_id or not secret:
        print("error: both are required; nothing was saved", file=sys.stderr)
        return 2
    oauth.save_app(desc.id, oauth.OAuthApp(client_id, secret), backend=backend)
    print(f"Saved the {desc.title} OAuth app to {store_name(backend)}.")
    print(f"Users connect with `opentrader connect {desc.id}:paper --oauth` or in Settings.")
    return 0


def disconnect(ref: str) -> int:
    found = _find_connector(connector_registry(), ref)
    if found is None:
        return 2
    parsed, connector = found
    status = 0
    try:
        removed = forget_credentials(connector.descriptor, parsed.account)
    except KeychainUnavailableError as exc:
        print(f"error: {exc}", file=sys.stderr)
        status = 1
    else:
        if removed:
            print(f"Removed {len(removed)} saved values for {parsed} from {store_name()}.")
            if connector.descriptor.oauth and any(u.endswith(":oauth_token") for u in removed):
                print(
                    f"To revoke the sign-in at {connector.descriptor.title} too, remove the app "
                    "from your account's connected apps there."
                )
        else:
            print(f"Nothing was saved for {parsed} in {store_name()}.")
    # state a connector keeps outside the keychain, such as a login file: removed even when
    # the keys came from the environment and there is no keychain
    forget = getattr(connector, "forget", None)
    if forget is not None:
        for line in forget(parsed.account or "default"):
            print(line)
    return status


def _load_mcp() -> list[Any] | None:
    path = mcp_path()
    try:
        servers = mcp_servers()
    except McpConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None
    if not servers:
        print(f"No MCP servers in {path}. Add one like this:\n")
        print(MCP_EXAMPLE)
    return servers


MCP_EXAMPLE = """\
[servers.research]
command = "uvx"                      # or url = "https://.../mcp"
args = ["some-mcp-server"]
env = { API_KEY = "${API_KEY}" }     # then: opentrader mcp secret research API_KEY
tiers = { search_news = "read" }     # tools without a tier ask before every call"""


def list_mcp() -> int:
    """Start every server in mcp.toml and show its tools and the tier each one runs at."""
    servers = _load_mcp()
    if not servers:
        return 0 if servers is not None else 2
    print(f"MCP servers in {mcp_path()}")
    bridge = McpBridge(servers, log_dir=home() / "logs").start()
    try:
        skipped = bridge.skipped()
        failed = 0
        for name, state in bridge.states.items():
            where = state.config.command or state.config.url
            print(f"\n{name} ({state.config.transport}: {where})")
            if state.error:
                failed += 1
                print(f"  off: {state.error}")
                continue
            _print_mcp_tools(bridge, name, skipped)
        print(
            "\nSet a tool's tier under its server, such as "
            'tiers = { search_news = "read" }. Tiers: read, analyze, notify, trade.\n'
            "A tool that can place orders or move money anywhere should stay trade."
        )
        return 1 if failed else 0
    finally:
        bridge.close()


def _print_mcp_tools(bridge: McpBridge, name: str, skipped: dict[str, list[str]]) -> None:
    state = bridge.states[name]
    tools = {t.__name__: t for t in bridge.tools() if t.server == name}
    for info in state.tools:
        full = f"{name}__{info['name']}"
        if full in tools:
            tier = state.config.tier_for(info["name"], info["read_only_hint"])
            note = "asks every time" if tier is Tier.TRADE else "runs without asking"
            if tier is Tier.TRADE and info["read_only_hint"]:
                note += "; the server says it only reads"
            print(f"  {full:<40} {tier.value:<8} {note}")
        elif info["name"] in skipped.get(name, []):
            print(f"  {info['name']:<40} skipped: the name has characters tools cannot use")
        elif state.config.read_only and not info["read_only_hint"]:
            print(
                f"  {info['name']:<40} hidden: read_only is on and the server does not say "
                "it only reads"
            )
        else:
            print(f"  {info['name']:<40} not in this server's tools list")


# Servers `opentrader mcp add` knows. Each starts read-only: tools that could place orders or
# move money stay hidden, since they would bypass opentrader's risk checks and journal.
MCP_PRESETS: dict[str, tuple[str, str]] = {
    "robinhood": (
        "Robinhood's trading MCP server (official; signs in with your Robinhood login)",
        """[servers.robinhood]
url = "https://agent.robinhood.com/mcp/trading"
oauth = true        # sign in with: opentrader mcp login robinhood
read_only = true    # only tools Robinhood marks read-only (account, positions, quotes, ...)
# Order tools stay hidden: they trade real money in your Robinhood agentic account and skip
# opentrader's risk checks and journal. Keep "Trade approvals" on in the Robinhood app.""",
    ),
}


def mcp_add(preset: str) -> int:
    """Add a known server to mcp.toml."""
    if preset not in MCP_PRESETS:
        known = ", ".join(sorted(MCP_PRESETS))
        print(f"error: no preset {preset!r} (known: {known})", file=sys.stderr)
        return 2
    path = mcp_path()
    servers = _load_mcp_quiet(path)
    if servers is None:
        return 2
    if any(s.name == preset for s in servers):
        print(f"{preset} is already in {path}.")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        sep = "" if not old else ("\n" if old.endswith("\n") else "\n\n")
        path.write_text(old + sep + MCP_PRESETS[preset][1] + "\n", encoding="utf-8")
        print(f"Added {MCP_PRESETS[preset][0]} to {path}.")
    match = next(s for s in load_mcp_config(path) if s.name == preset)
    if match.oauth:
        print(f"Next: opentrader mcp login {preset}")
    return 0


def _load_mcp_quiet(path: Path) -> list[Any] | None:
    try:
        return load_mcp_config(path) if path != mcp_path() else mcp_servers()
    except McpConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None


def _open_sign_in(url: str) -> None:
    import webbrowser

    print("Opening the sign-in page in your browser. If it does not open, visit:\n")
    print(f"  {url}\n")
    print(f"Waiting up to {LOGIN_TIMEOUT / 60:.0f} minutes for you to finish signing in...")
    try:
        webbrowser.open(url)
    except Exception:
        pass


def mcp_login(server: str, logout: bool = False) -> int:
    """Sign in to an oauth MCP server in the browser (or forget its sign-in)."""
    servers = _load_mcp()
    if servers is None:
        return 2
    match = next((s for s in servers if s.name == server), None)
    if match is None:
        print(f"error: no server {server!r} in {mcp_path()}", file=sys.stderr)
        return 2
    if not match.oauth:
        print(f"error: {server} does not use oauth = true", file=sys.stderr)
        return 2
    store = KeychainOAuthStore()
    if logout:
        if store.delete(server):
            print(f"Signed out of {server}; its tokens were removed from the OS keychain.")
        else:
            print(f"Nothing was saved for {server}.")
        return 0
    try:
        require_keychain()
    except KeychainUnavailableError as exc:
        print(f"error: {exc}; the sign-in has to be saved there", file=sys.stderr)
        return 1
    store.delete(server)  # a fresh sign-in, not a refresh of an old one
    bridge = McpBridge(
        [match],
        log_dir=home() / "logs",
        oauth_store=store,
        login=_open_sign_in,
        connect_timeout=LOGIN_TIMEOUT + 30,
    ).start()
    try:
        if bridge.errors():
            print(f"error: {bridge.errors()[server]}", file=sys.stderr)
            return 1
        print(f"\nSigned in to {server}. Its tools:")
        _print_mcp_tools(bridge, server, bridge.skipped())
        return 0
    finally:
        bridge.close()


def mcp_secret(server: str, name: str, delete: bool = False) -> int:
    """Save (or remove) a ${NAME} secret for one MCP server in the OS keychain."""
    servers = _load_mcp()
    if servers is None:
        return 2
    match = next((s for s in servers if s.name == server), None)
    if match is None:
        print(f"error: no server {server!r} in {mcp_path()}", file=sys.stderr)
        return 2
    if name not in match.secret_names():
        listed = ", ".join(match.secret_names()) or "none"
        print(f"error: {server} does not use ${{{name}}} (its secrets: {listed})", file=sys.stderr)
        return 2
    try:
        keychain = require_keychain()
    except KeychainUnavailableError as exc:
        print(f"error: {exc}; set it in the environment instead", file=sys.stderr)
        return 1
    user = secret_keychain_user(server, name)
    if delete:
        try:
            keychain.delete_password(KEYRING_SERVICE, user)
        except Exception:
            print(f"Nothing was saved for {server} {name}.")
            return 0
        print(f"Removed {server} {name} from the OS keychain.")
        return 0
    value = getpass.getpass(f"{name} for {server} (hidden): ").strip()
    if not value:
        print("Nothing entered; nothing saved.")
        return 1
    try:
        keychain.set_password(KEYRING_SERVICE, user, value)
    except Exception as exc:
        print(f"error: could not write to the OS keychain: {exc}", file=sys.stderr)
        return 1
    print(f"Saved {name} for {server} in the OS keychain.")
    _, source = find_secret(server, name, os.environ, None)
    if source:
        print(f"note: {source} is set in the environment and is used instead.")
    return 0


def mcp_call(server: str, tool_name: str, arguments: str) -> int:
    """Run one MCP tool by hand, to see what the agent would get."""
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError as exc:
        print(f"error: arguments must be a JSON object: {exc}", file=sys.stderr)
        return 2
    if not isinstance(args, dict):
        print("error: arguments must be a JSON object", file=sys.stderr)
        return 2
    servers = _load_mcp()
    if servers is None:
        return 2
    match = [s for s in servers if s.name == server]
    if not match:
        print(f"error: no server {server!r} in {mcp_path()}", file=sys.stderr)
        return 2
    bridge = McpBridge(match, log_dir=home() / "logs").start()
    try:
        if bridge.errors():
            print(f"error: {server} is off: {bridge.errors()[server]}", file=sys.stderr)
            return 1
        print(bridge.call(server, tool_name, args))
        return 0
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        bridge.close()


def _ports(connector: Any) -> str:
    return ", ".join(sorted(p.value for p in connector.descriptor.ports))


def list_connectors() -> int:
    connectors = connector_registry()
    rows = sorted(connectors.descriptors(), key=lambda d: d.id)
    width = max((len(d.id) for d in rows), default=0)
    title_width = max((len(d.title) for d in rows), default=0)
    print(f"  {'id':<{width}}  {'name':<{title_width}}  {'serves':<20}  needs")
    for d in rows:
        keys = ", ".join(f.key for f in d.auth_fields if f.required) or "no keys"
        ports = ", ".join(sorted(p.value for p in d.ports))
        print(f"  {d.id:<{width}}  {d.title:<{title_width}}  {ports:<20}  {keys}")
    for err in connectors.discovery_errors:
        print(f"  {err.entry_point:<{width}}  failed to load: {err.error}")
    print("check one with: opentrader connectors --check <connector>:<account>")
    return 1 if connectors.discovery_errors else 0


def _key_source(field: AuthField, source: str | None) -> str:
    """Where a credential is read from, in words. Never its value."""
    if source == "keychain":
        return f"from {store_name()}"
    if source:
        return f"from {source}"
    return "not set" + ("" if field.required else " (optional)")


def check_connector(
    connectors: ConnectorRegistry, ref: str, out: Callable[[str], None] = print
) -> bool:
    """Show where each credential comes from (never the value) and make one real call."""
    found = _find_connector(connectors, ref, None if out is print else out)
    if found is None:
        return False
    parsed, connector = found
    desc = connector.descriptor
    out(f"{parsed} ({desc.title}: {_ports(connector)})")
    for field, source in credential_sources(desc, parsed.account):
        out(f"  {field.label}: {_key_source(field, source)}")
    try:
        creds = resolve_credentials(desc, parsed.account)
    except MissingCredentialsError as exc:
        labels = ", ".join(f.label for f in exc.fields)
        names = ", ".join(env_names(desc.id, parsed.account, f)[-1] for f in exc.fields)
        out(f"  check: skipped, missing {labels}")
        out(f"  run `opentrader connect {parsed}` or set {names}")
        return False
    try:
        # a check never asks for anything (a login code, say); connect is where that happens
        result = connector.validate(
            creds, ref_mode(parsed), account=parsed.account or "default", interactive=False
        )
    except Exception as exc:
        out(f"  check: failed, {type(exc).__name__}: {exc}")
        return False
    if not result.ok:
        out(f"  check: failed, {result.error}")
        return False
    out(f"  check: ok, {result.identity or 'connected'}")
    return True


def key_status(refs: Sequence[str]) -> list[tuple[str, str, str]]:
    """For each connector ref, every credential it takes and where it's read from: (ref,
    field, where). Never a value. Then each model provider's API key: set or not."""
    from ..surfaces.chat import PROVIDER_KEYS as MODEL_KEYS

    connectors = connector_registry()
    rows = []
    for ref in dict.fromkeys(r for r in refs if r):
        try:
            parsed = ConnectorRef.parse(ref)
            desc = connectors.get(parsed.connector).descriptor
        except (ValueError, ConnectorError) as exc:
            rows.append((ref, "", f"not installed: {exc}"))
            continue
        if not desc.auth_fields:
            rows.append((str(parsed), "", "needs no keys"))
        for field, source in credential_sources(desc, parsed.account):
            rows.append((str(parsed), field.label, _key_source(field, source)))
    for provider, name in MODEL_KEYS.items():
        rows.append((f"{provider} models", name, "set" if os.environ.get(name) else "not set"))
    return rows


def check_connectors(refs: list[str]) -> int:
    connectors = connector_registry()
    results = [check_connector(connectors, ref) for ref in refs]
    return 0 if all(results) else 1
