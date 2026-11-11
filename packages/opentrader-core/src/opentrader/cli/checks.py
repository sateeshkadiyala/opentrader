"""`doctor`: checks every part of a setup, one line each."""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..connectors import (
    KeychainUnavailableError,
    require_keychain,
)
from ..core.models import Instrument
from ..core.paths import MODES_APPLY, home
from ..governance import (
    MarketCalendar,
    Reviewer,
    RiskLimits,
)
from ..governance.usage import (
    MeteredGateway,
    UsageMeter,
    hosted,
    usage_path,
)
from ..journal import Journal
from ..models.gateway import AisuiteGateway
from ..playbooks import Playbook, load_library
from ..teams import TeamConfig, TeamError
from ..tools import Tier, ToolRegistry, tool
from ..triggers import (
    AutomationConfig,
)
from ..triggers.alerts import describe_alerts
from .accounts import check_connector
from .common import (
    DEFAULT_MODEL,
    _path,
    connector_registry,
    halt_path,
    open_connectors,
    team_library,
)
from .risk import _money

PROVIDER_KEYS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}


class Checkup:
    """Collects doctor results: ok, warn (works, but worth knowing) or fail, and notes
    between them. `echo` prints each as it comes (the terminal); the web UI keeps `lines`."""

    def __init__(self, echo: Callable[[str], None] | None = print) -> None:
        self.failed = 0
        self.echo = echo
        self.lines: list[tuple[str, str]] = []  # (ok, warn, fail or note; text)

    def ok(self, what: str) -> None:
        self._add("ok", what, f"  ok    {what}")

    def warn(self, what: str) -> None:
        self._add("warn", what, f"  warn  {what}")

    def fail(self, what: str) -> None:
        self.failed += 1
        self._add("fail", what, f"  FAIL  {what}")

    def note(self, text: str) -> None:
        self._add("note", text, text)

    def _add(self, level: str, what: str, line: str) -> None:
        self.lines.append((level, what))
        if self.echo is not None:
            self.echo(line)


def _doctor_model(model: str, check: Checkup, gateway: Any = None) -> None:
    """One real model call with one tool: proves the key works and that the model calls
    tools, which it must do to propose an order."""

    @tool(Tier.READ)
    def ping(reply: str) -> str:
        """Answer a health check.

        Args:
            reply: Any short word.
        """
        return reply

    tools = ToolRegistry()
    tools.register(ping)
    messages = [
        {"role": "system", "content": "You are being health-checked. Use the tool you are given."},
        {"role": "user", "content": "Call the ping tool with reply set to ok."},
    ]
    try:
        turn = (gateway or AisuiteGateway()).complete(
            model=model, messages=messages, tools=tools.schemas()
        )
    except Exception as exc:
        check.fail(f"model {model}: {type(exc).__name__}: {exc}")
        key = PROVIDER_KEYS.get(model.split(":", 1)[0])
        if key and not os.environ.get(key):
            check.note(f"        {key} is not set")
        return
    used = f" ({turn.usage.input_tokens + turn.usage.output_tokens} tokens)" if turn.usage else ""
    if any(c.name == "ping" for c in turn.tool_calls):
        check.ok(f"model {model} answered and called a tool{used}")
    else:
        check.warn(
            f"model {model} answered without calling the tool{used}; it may describe trades "
            "instead of proposing them, so try a larger model"
        )


def _doctor_reviewer(
    model: str,
    check: Checkup,
    gateway: Any = None,
    timeout: int = 0,
) -> None:
    """One small call to the reviewer model: does it answer in time with a verdict?"""
    review = Reviewer(gateway).health_check(model, timeout)
    took = f" ({review.seconds:.1f}s)"
    if review.error:
        check.fail(f"reviewer {model}: {review.error}")
    elif review.verdict == "unavailable":
        check.warn(
            f"reviewer {model} answered without a verdict it can read{took}; every ticket "
            "would show the reviewer as unavailable, so try another model"
        )
    else:
        check.ok(f"reviewer {model} answered with a verdict{took}")


def _doctor_team(
    team: TeamConfig, lead: str, check: Checkup, skip_model: bool, gateway: Any = None
) -> None:
    """A team's file, its playbook, and one call to each role's model (each model once)."""
    check.note(f"team {team.name} ({team.source}): lead on {lead}")
    if team.playbook and team.playbook not in load_library(home()).playbooks:
        check.fail(f"team {team.name} uses playbook {team.playbook}, which isn't installed")
    checked = {lead}
    for role in team.roles:
        model = role.model or lead
        tools = ", ".join(role.tools) or "no tools"
        if skip_model:
            check.note(f"role {role.name} on {model}: skipped ({tools})")
        elif model in checked:
            check.ok(f"role {role.name} on {model}, checked above ({tools})")
        else:
            check.note(f"role {role.name} on {model} ({tools})")
            _doctor_model(model, check, gateway)
            checked.add(model)


def _doctor_usage(journal_path: str | None, check: Checkup) -> UsageMeter | None:
    """usage.toml's caps and this month's use of them; the meter for the checks' own calls,
    or None when there is none (and then the checks make no model calls)."""
    path = usage_path()
    try:
        meter = UsageMeter(Journal(journal_path or ":memory:"), path)
        limits = meter.limits()
        used = meter.month().total.tokens
    except ValueError as exc:
        # hosted (the web UI's checkup), the file is the provider's: not its path or text
        what = (
            "your provider's usage caps can't be read"
            if hosted()
            else f"usage caps in {path} can't be read ({exc})"
        )
        check.fail(f"{what}; every model call is refused until it's fixed")
        return None
    except Exception:
        return None  # the journal check above says why
    if limits.monthly_tokens:
        where = "" if hosted() else f" ({path})"
        text = f"model usage {used:,} of {limits.monthly_tokens:,} tokens this month{where}"
        if used >= limits.monthly_tokens:
            check.fail(f"{text}: the cap is reached, so model calls are refused")
        else:
            check.ok(text)
    else:
        check.ok(f"model usage {used:,} tokens this month, no cap")
    return meter


def _doctor_notify(path: Path, check: Checkup) -> None:
    """Each [[notify]] destination: installed, its keys found, and its connector's own check
    (a Slack webhook's form only; a bot's login; an email server's login). Nothing is sent:
    `opentrader notify test` does that when asked."""
    if not path.exists():
        return
    try:
        config = AutomationConfig.load(path)
    except (ValueError, OSError) as exc:
        check.fail(f"automation file {path}: {exc}")
        return
    if not config.notifiers:
        return
    connectors = connector_registry()
    quiet = check.echo is not print
    for n in config.notifiers:
        check.note(f"notify {n.ref}, to {n.where()}")
        if not check_connector(connectors, n.ref, check.note if quiet else print):
            check.fail(f"notify {n.ref} did not pass its check; nothing is sent there")
            continue
        check.ok(f"notify {n.ref} ready for {describe_alerts(n.alerts)} (no message sent)")


@dataclass(frozen=True)
class UiServer:
    """How `opentrader ui` listens: its flags, or for the doctor their env defaults."""

    host: str = "127.0.0.1"
    port: int = 8700
    tls_cert: str | None = None
    tls_key: str | None = None
    behind_proxy: bool = False
    public_url: str | None = None
    allowed_hosts: tuple[str, ...] = ()
    trusted_proxies: tuple[str, ...] = ()

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> UiServer:
        return cls(
            args.host,
            getattr(args, "port", 8700),
            _path(args.tls_cert),
            _path(args.tls_key),
            bool(args.behind_proxy),
            args.public_url or None,
            tuple(getattr(args, "allowed_host", None) or _env_list("OPENTRADER_ALLOWED_HOSTS")),
            tuple(getattr(args, "trusted_proxy", None) or _env_list("OPENTRADER_TRUSTED_PROXY")),
        )

    @classmethod
    def from_env(cls) -> UiServer:
        env = os.environ
        return cls(
            env.get("OPENTRADER_UI_HOST") or "127.0.0.1",
            8700,
            env.get("OPENTRADER_TLS_CERT") or None,
            env.get("OPENTRADER_TLS_KEY") or None,
            env.get("OPENTRADER_BEHIND_PROXY", "").lower() in ("1", "true", "yes"),
            env.get("OPENTRADER_PUBLIC_URL") or None,
            _env_list("OPENTRADER_ALLOWED_HOSTS"),
            _env_list("OPENTRADER_TRUSTED_PROXY"),
        )

    def remote(self) -> bool:
        """Remote mode, or a login set up for it: what the doctor checks for."""
        from ..surfaces.remote import LOGIN_FILE, is_loopback

        flags = self.tls_cert or self.tls_key or self.behind_proxy or self.public_url
        return bool(flags) or not is_loopback(self.host) or (home() / LOGIN_FILE).exists()

    def plan(self) -> Any:
        from ..surfaces.remote import login_problem, server_plan

        return server_plan(
            self.host,
            self.port,
            tls_cert=self.tls_cert,
            tls_key=self.tls_key,
            behind_proxy=self.behind_proxy,
            public_url=self.public_url,
            allowed_hosts=self.allowed_hosts,
            trusted_proxies=self.trusted_proxies,
            login_ready=lambda: login_problem(home()),
        )


def _doctor_kit(check: Checkup) -> None:
    """The starter kit's readiness checklist, if one is set up. What's still to do is a
    note, never a failure: the desk works without it."""
    from .kits import chosen_kit, kits, print_checklist

    name = chosen_kit()
    kit = kits().get(name or "")
    if kit is not None:
        print_checklist(kit, check.note)


def _env_list(name: str) -> tuple[str, ...]:
    """A comma-separated environment variable, such as OPENTRADER_TRUSTED_PROXY."""
    return tuple(part.strip() for part in os.environ.get(name, "").split(",") if part.strip())


def _doctor_secrets(check: Checkup, remote: bool) -> bool:
    """Where saved keys go: the OS keychain, or the encrypted file (its key and its
    permissions). True when keys can be saved and read there."""
    from ..connectors.credentials import _keyring
    from ..connectors.secretfile import KEY_ENV, KEY_FILE_ENV, SECRETS_ENV, FileSecrets, choice

    picked = choice()
    if picked not in ("auto", "file", "keyring"):
        check.warn(f"{SECRETS_ENV}={os.environ[SECRETS_ENV]!r} isn't file or keyring; read as auto")
    backend = _keyring()
    if isinstance(backend, FileSecrets):
        from ..surfaces.remote import file_mode

        mode = file_mode(backend.path)
        try:
            backend.ready()
        except KeychainUnavailableError as exc:
            say = check.fail if remote or mode else check.warn
            say(f"secrets: {exc}")
            if not remote:
                check.note("        connector keys must come from environment variables")
            return False
        if mode is not None and MODES_APPLY and mode != "0600":
            check.fail(f"secrets file {backend.path} is {mode}; run `chmod 600 {backend.path}`")
            return False
        key_file = os.environ.get(KEY_FILE_ENV) if not os.environ.get(KEY_ENV) else None
        if key_file and Path(key_file).expanduser().resolve().is_relative_to(home().resolve()):
            # a backup or a copy of the volume would hold the secrets and their key together
            check.fail(
                f"secrets key file {key_file} is inside {home()}, beside the secrets it opens; "
                "keep it elsewhere (a Docker or systemd secret)"
            )
            return False
        held = f", {_plural(backend.count(), 'entry', 'entries')}" if mode else ", empty so far"
        check.ok(f"secrets in {backend.describe()}{held}")
        return True
    try:
        require_keychain()
        check.ok("OS keychain available for saved keys")
        return True
    except KeychainUnavailableError as exc:
        (check.fail if remote else check.warn)(
            f"{exc}; connector keys must come from environment variables"
        )
        return False


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _doctor_remote(server: UiServer, check: Checkup, store_ok: bool) -> None:
    """The UI on your own server: the login and its two-factor secret, the files'
    permissions, the TLS certificate and the public URL, and whether `opentrader ui` would
    start with these settings."""
    from ..surfaces.remote import LOGIN_FILE, SESSIONS_FILE, file_mode, login_status

    check.note(f"ui on your own server ({server.host})")
    status = login_status(home(), require_keychain if store_ok else None)
    if status.login is None:
        check.fail(f"ui login: {status.problem}; run `opentrader ui login setup`")
    else:
        check.ok(f"ui login for {status.login.username}, set up {status.login.created[:10]}")
        if status.secret_found is False or not store_ok:
            more = f" ({status.extra[0]})" if status.extra else ""
            check.fail(f"ui two-factor secret not found in {status.login.kept_in}{more}")
    for name in (LOGIN_FILE, SESSIONS_FILE):
        mode = file_mode(home() / name)
        if mode is None:
            continue
        if not MODES_APPLY:
            check.ok(f"{name} is in your user folder (Windows has no file modes to check)")
        elif mode == "0600":
            check.ok(f"{name} is 0600")
        else:
            check.fail(f"{home() / name} is {mode}; run `chmod 600 {home() / name}`")
    if server.public_url:
        if server.public_url.startswith("https://"):
            check.ok(f"public URL {server.public_url}")
        else:
            check.fail(f"public URL {server.public_url} isn't https://")
    if server.tls_cert:
        _doctor_cert(server.tls_cert, server.tls_key, check)
    _, problems = server.plan()
    for text in problems:
        if "login" not in text:  # said above
            check.fail(f"ui wouldn't start: {text}")


CERT_WARN_DAYS = 14


def _doctor_cert(cert: str, key: str | None, check: Checkup) -> None:
    """The TLS certificate: readable, and not expired or expiring within 14 days."""
    import ssl

    from cryptography import x509

    try:
        data = Path(cert).read_bytes()
        parsed = x509.load_pem_x509_certificate(data)
    except (OSError, ValueError) as exc:
        check.fail(f"tls certificate {cert} can't be read: {exc}")
        return
    ends = parsed.not_valid_after_utc
    days = (ends - datetime.now(UTC)).total_seconds() / 86400
    if days < 0:
        check.fail(f"tls certificate {cert} expired on {ends:%Y-%m-%d}")
    elif days < CERT_WARN_DAYS:
        check.fail(f"tls certificate {cert} expires in {days:.0f} days ({ends:%Y-%m-%d}); renew it")
    else:
        check.ok(f"tls certificate {cert}, good until {ends:%Y-%m-%d}")
    if key:
        from ..surfaces.web import tls_context

        try:
            tls_context(cert, key)
        except (OSError, ssl.SSLError) as exc:
            check.fail(f"tls key {key} doesn't go with the certificate, or can't be read: {exc}")


def doctor(
    model: str | None,
    data_ref: str | None,
    data_dir: str | None,
    broker_ref: str,
    risk_config: str | None,
    journal_path: str | None,
    symbol: str = "SPY",
    skip_model: bool = False,
    paper_state: str | None = None,
    check: Checkup | None = None,
    reviewer_model: str | None = None,
    team_name: str | None = None,
    automation: str | None = None,
    server: UiServer | None = None,
) -> int:
    """Check every piece a chat needs, with real calls, before money depends on it. The
    web UI passes a quiet `check` and reads its lines. `reviewer_model` is `--reviewer`'s
    model, in place of risk.toml's [reviewer] one. `team_name` (`--team`) also checks the
    team's file and each of its roles' models. `automation` (`--config`) is the file whose
    [[notify]] destinations are checked, without sending them anything. `server` is how
    `opentrader ui` is run; on your own server (remote mode, or once a login is set up) the
    login, TLS certificate, public URL and file permissions are checked too."""
    check = check or Checkup()
    check.note("opentrader doctor")
    limits = RiskLimits()
    try:
        limits = RiskLimits.load(Path(risk_config) if risk_config else None)
        exists = risk_config and Path(risk_config).exists()
        check.ok(f"risk limits from {risk_config if exists else 'defaults (no risk file)'}")
    except (ValueError, OSError) as exc:
        check.fail(f"risk settings in {risk_config}: {exc}")
    if halt_path().exists():
        check.warn("trading is halted; run `opentrader resume` to allow orders")
    server = server or UiServer.from_env()
    store_ok = _doctor_secrets(check, server.remote())
    if server.remote():
        _doctor_remote(server, check, store_ok)
    try:
        if journal_path:
            Journal(journal_path)
        check.ok(f"journal at {journal_path or 'memory (not kept)'}")
    except Exception as exc:
        check.fail(f"journal at {journal_path}: {type(exc).__name__}: {exc}")
    meter = _doctor_usage(journal_path, check)

    check.note(f"broker {broker_ref}")
    quiet = check.echo is not print  # the web UI: every line goes in the checkup
    if not check_connector(connector_registry(), broker_ref, check.note if quiet else print):
        check.fail(f"broker {broker_ref} did not pass its check")
    problems: list[str] | None = [] if quiet else None
    data, broker = open_connectors(data_ref, data_dir, paper_state, broker_ref, problems)
    for text in problems or []:
        check.warn(text)
    if broker is not None:
        try:
            account = broker.account()
            check.ok(
                f"account {account.account_ref}: equity {_money(account.equity)}, "
                f"buying power {_money(account.buying_power)}"
            )
        except Exception as exc:
            check.fail(f"broker account: {type(exc).__name__}: {exc}")
    else:
        check.fail("no broker; chat would run with trading off")
    if data is not None:
        try:
            quote = data.quote(Instrument(symbol.upper()))
            price = quote.last or quote.ask or quote.bid
            ts = quote.ts if quote.ts.tzinfo else quote.ts.replace(tzinfo=UTC)
            age = (datetime.now(UTC) - ts).total_seconds() / 60
            text = f"quote {symbol.upper()} {price}, {age:,.0f} minutes old"
            if getattr(data, "delayed", False):  # a feed that knows its quote was delayed
                text += " (delayed: no live market data subscription)"
            session = MarketCalendar(limits.market_closed_dates).session(datetime.now(UTC))
            if session.open and limits.check_quote_age and age > limits.max_quote_age_minutes:
                check.warn(
                    f"{text}; orders will be blocked while quotes are over "
                    f"{limits.max_quote_age_minutes} minutes old"
                )
            else:
                check.ok(text + ("" if session.open else f" (market closed: {session.reason})"))
        except Exception as exc:
            check.fail(f"quote for {symbol.upper()}: {type(exc).__name__}: {exc}")
    else:
        check.fail("no market data; quotes and trading would be off")

    team = None
    if team_name:
        try:
            team = team_library().get(team_name)
        except TeamError as exc:
            check.fail(str(exc))
    playbook: Playbook | None = None
    if team is not None and team.playbook:
        # the team's playbook sets the model and tightens the reviewer, as in `chat --team`
        playbook = load_library(home()).playbooks.get(team.playbook)  # _doctor_team: missing
        try:
            limits = limits.tightened(playbook.risk) if playbook is not None else limits
        except ValueError as exc:
            check.fail(f"team {team.name}'s playbook {team.playbook}: {exc}")
    model = (
        model
        or (team.model if team is not None else None)
        or (playbook.model if playbook is not None else None)
        or os.environ.get("OPENTRADER_MODEL")
        or DEFAULT_MODEL
    )
    gateway = None
    if not skip_model and meter is None:
        # no meter, no model calls: the caps can't be read (refusing every call) or the
        # journal they are counted in can't be opened, so a check's call would go uncounted
        check.note("model checks skipped: their calls couldn't be metered (see above)")
        skip_model = True
    if skip_model:
        check.note(f"model {model}: skipped")
    else:
        # the checks' calls count too, under "doctor", the reviewer's as well
        assert meter is not None  # without one the model checks were skipped above
        gateway = MeteredGateway(AisuiteGateway(), meter, "doctor")
        check.note(f"model {model}")
        _doctor_model(model, check, gateway)
    if team is not None:
        _doctor_team(team, model, check, skip_model, gateway)
    reviewer = reviewer_model or limits.reviewer_model
    if reviewer and skip_model:
        check.note(f"reviewer {reviewer}: skipped")
    elif reviewer:
        check.note(f"reviewer {reviewer} ({limits.reviewer_mode} mode)")
        _doctor_reviewer(reviewer, check, gateway, timeout=limits.reviewer_timeout_seconds)
    if automation:
        _doctor_notify(Path(automation).expanduser(), check)
    _doctor_kit(check)
    if check.failed:
        check.note(f"{check.failed} problem{'s' if check.failed > 1 else ''} found")
        return 1
    check.note("all good")
    return 0
