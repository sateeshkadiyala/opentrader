"""The settings pages."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote

from ...connectors.descriptor import AuthField
from ...connectors.mcp import tier_overlays
from ...core.paths import home, strategy_home, strategy_names
from ...governance import riskfile
from ...governance.live import LiveAccounts
from ...governance.risk import RiskLimits
from ...governance.standing import HARD_MAX_AUTO_NOTIONAL
from ...governance.usage import (
    DEFAULT_WARN_PCT,
    Tally,
    hosted,
    month_name,
    save_caps,
)
from ...playbooks import Library, load_library
from ...playbooks.packs import (
    PackConflict,
    PackError,
    conflicts,
    fetch_pack,
    install_pack,
    looser,
    read_pack,
    refuse_programs_when_hosted,
    remove_pack,
)
from ...teams.loader import TeamLibrary, load_teams
from ...tools.registry import Tier
from ...triggers.config import ALERT_KINDS, AutomationConfig
from ..connectors_ui import CALLBACK, FIELD, AccountView
from .base import AppBase
from .common import _NO_PAGE, Response, _back, _clipped, _count, _when
from .html import _page, _theme_switch
from .parts import (
    _NOTIFY_CARD,
    _SETTINGS,
    _doctor_lines,
    _empty,
    _key_tone,
    _mask,
    _mcp_login_note,
    _mcp_server,
    _notify_card,
    _remember,
    _risk_form,
    _risk_label,
    _risk_review,
    _settings_tabs,
    _table,
    installed_packs_safe,
)


class SettingsPages(AppBase):
    """Settings: connectors, MCP servers, doctor, usage, risk limits, rules, automation,
    notifications, and playbooks, skills and packs."""

    def _post_settings(self, path: str, form: dict[str, str]) -> Response:
        if path.startswith("/settings/connectors/"):
            return self._post_connectors(path, form)
        if path == "/settings/library/install":
            return self._install_pack(form)
        if path == "/settings/library/remove":
            back = "/settings/library"
            try:
                if self.automation_path:
                    automation = [Path(self.automation_path).expanduser()]
                else:  # its jobs come out of every strategy's schedule
                    automation = [strategy_home(n) / "automation.toml" for n in strategy_names()]
                removed, kept = remove_pack(form.get("name", "")[:64], home(), automation)
            except PackError as exc:
                return _back(back, f"Nothing removed: {exc}.")
            said = f"Removed {len(removed)} item{'s' * (len(removed) != 1)}."
            if kept:
                said += (
                    f" Kept {', '.join(kept)}: you changed or added files there since the "
                    "install, so they're yours now."
                )
            return _back(back, said)
        if path == "/settings/doctor/run":
            return self._run_doctor(form.get("model") == "1")
        if path == "/settings/notify/test":
            return self._send_test(form.get("ref") or None)
        if path == "/settings/rules/add":
            if form.get("playbook") and form["playbook"] not in self.playbooks:
                return _back("/settings/rules", "That playbook isn't installed.")
            try:
                rule = self.rules.add_from_text(
                    form.get("max_notional", "")[:30],
                    days=form.get("days", "")[:30] or None,
                    side=form.get("side") or None,
                    symbols=[form.get("symbols", "")[:500]],
                    account_ref=form.get("account", "").strip()[:100] or None,
                    playbook=form.get("playbook") or None,
                    max_per_day=form.get("per_day", "")[:30] or None,
                    note=form.get("note", "").strip()[:200],
                    by="web:local",
                )
            except ValueError as exc:
                return _back("/settings/rules", f"Not added: {exc}.")
            return _back(
                "/settings/rules",
                f"Added {rule.rule_id}: {rule.describe()}. Orders it covers are placed without "
                "asking, once every risk check passes.",
            )
        if path == "/settings/rules/revoke":
            try:
                rule = self.rules.revoke(form.get("rule", "")[:40], by="web:local")
            except KeyError as exc:
                return _back("/settings/rules", f"Nothing revoked: {exc.args[0]}.")
            return _back("/settings/rules", f"Revoked {rule.rule_id}. Those orders ask you again.")
        if path.startswith("/settings/mcp/"):
            return self._post_mcp(path, form)
        if path == "/settings/usage/save":
            return self._save_usage(form)
        if path == "/settings/risk/save":
            return self._save_risk(form)
        if path == "/settings/risk/confirm":
            return self._confirm_risk(form)
        return Response(404, _page("Not found", "<p>No such action.</p>"))

    # -- connectors and their sign-ins ------------------------------------------------------
    def _base_url(self) -> str:
        """This UI's own address, which the broker sends the browser back to."""
        if self.remote is not None:
            return self.remote.plan.url(self.port)
        return f"http://127.0.0.1:{self.port}"

    def _post_connectors(self, path: str, form: dict[str, str]) -> Response:
        back = "/settings/connectors"
        if self.connectors is None:
            return _back(back, "The Connectors page is off in this UI.")
        ref = form.get("ref", "")[:80]
        if path == "/settings/connectors/disconnect":
            return _back(back, self.connectors.disconnect(ref))
        if path == "/settings/connectors/keys":
            return _back(back, self.connectors.save_keys(ref, form)[1])
        if path == "/settings/connectors/test":
            return _back(back, self.connectors.test(ref)[1])
        if path != "/settings/connectors/connect":
            return Response(404, _page("Not found", "<p>No such action.</p>"))
        state, why = self.connectors.start(ref, self._base_url() + CALLBACK)
        if state is None:
            return _back(back, why)
        # on to a page of ours with a link: the CSP's form-action keeps a form here
        return _back(f"{back}?go={quote(state)}", "")

    def _oauth_callback(self, query: dict[str, str]) -> Response:
        if self.connectors is None:
            return Response(404, _page("Not found", _NO_PAGE))
        ok, said = self.connectors.finish(query)
        tone = "good" if ok else "bad"
        body = (
            f'<p class="{tone}">{escape(said)}</p>'
            '<p><a href="/settings/connectors">Back to Settings, Connectors</a></p>'
        )
        return Response(200 if ok else 400, _page("Connectors", body))

    def _connectors_page(self, query: dict[str, str]) -> tuple[str, str]:
        parts = [
            _settings_tabs("/settings/connectors"),
            '<p class="muted">Every broker, data feed, signal source and notification channel, '
            'with what each can do, is in the <a href="/marketplace">Marketplace</a>. Signing in '
            "to this desk's accounts stays here.</p>",
        ]
        if self.connectors is None:
            parts.append(_empty("The Connectors page is off in this UI."))
            return "Connectors", "\n".join(parts)
        go = self.connectors.url_for(query.get("go", ""))
        if go is not None:
            parts.append(
                '<div class="card"><p>Sign in at Alpaca and allow access; it then sends you '
                "back here.</p>"
                f'<p><a href="{escape(go)}" rel="noreferrer"><strong>Continue to Alpaca'
                "</strong></a></p></div>"
            )
        try:
            views = self.connectors.views()
        except Exception as exc:
            parts.append(f'<p class="bad">Can\'t read the connectors: {escape(str(exc))}</p>')
            views = []
        if not views:
            parts.append(_empty("This UI trades no account that can be connected here."))
        parts.extend(_account_cards(views))
        parts.append(
            '<p class="muted">Each account\'s keys are asked for here as '
            "<code>opentrader connect</code> asks for them in a terminal. Connect with Alpaca "
            "signs you in at Alpaca instead: no API keys to copy. The agent never sees either. "
            "A live account signs in, or takes keys, here only once "
            "<code>opentrader live enable</code> is on for it, from a terminal.</p>"
        )
        return "Connectors", "\n".join(parts)

    def _post_mcp(self, path: str, form: dict[str, str]) -> Response:
        if self.mcp is None:
            return _back("/settings/mcp", "The MCP page is off in this UI.")
        server = form.get("server", "")[:40]
        if path == "/settings/mcp/reconnect":
            return _back("/settings/mcp", self.mcp.reconnect(server))
        if path == "/settings/mcp/login":
            return _back("/settings/mcp", self.mcp.sign_in(server))
        if path == "/settings/mcp/tier":
            tool = form.get("tool", "")[:100]
            try:
                change = self.mcp.set_tier(
                    server,
                    tool,
                    form.get("tier", "")[:20],
                    form.get("confirm") == "1",
                    form.get("seen", "")[:80],
                )
            except (ValueError, OSError) as exc:
                return _back("/settings/mcp", f"Not changed: {exc}.")
            if change.old == change.new:
                return _back("/settings/mcp", f"{tool} is already {change.new.value}.")
            self.journal.record(
                "mcp_tier_changed",
                {
                    "by": "web:local",
                    "server": server,
                    "tool": tool,
                    "old": change.old.value,
                    "new": change.new.value,
                    "looser": change.looser,
                },
            )
            how = (
                "it asks before every call"
                if change.new is Tier.TRADE
                else "it runs without asking"
            )
            return _back(
                "/settings/mcp",
                f"{server} {tool} is now {change.new.value}: {how}. Saved in mcp.toml.",
            )
        return Response(404, _page("Not found", "<p>No such action.</p>"))

    def _mcp_page(self, query: dict[str, str]) -> tuple[str, str]:
        parts = [_settings_tabs("/settings/mcp")]
        if self.mcp is None:
            parts.append(_empty("The MCP page is off in this UI. Use `opentrader mcp list`."))
            return "MCP servers", "\n".join(parts)
        views, seen, problem = self.mcp.views()
        where = escape(str(self.mcp.path))
        if problem:
            parts.append(
                f'<p class="bad">{escape(_mask(problem))}</p><p class="muted">Fix '
                f"<code>{where}</code>, then reload this page.</p>"
            )
            return "MCP servers", "\n".join(parts)
        if not views:
            parts.append(
                _empty(f"No MCP servers in {self.mcp.path}.")
                + '<div class="card hint"><p>Add one there, such as:</p><pre>'
                '[servers.research]\ncommand = "uvx"\nargs = ["some-mcp-server"]\n'
                'tiers = { search_news = "read" }</pre><p>or run <code>opentrader mcp add '
                "robinhood</code>, then reload this page.</p></div>"
            )
            return "MCP servers", "\n".join(parts)
        soon = ' data-soon="1"' if self.mcp.busy() else ""
        parts.append(
            f'<p class="muted"{soon}>From <code>{where}</code>. A tool without a tier asks '
            "before every call (trade); read, analyze and notify tools run without asking. "
            "Here you can make a tool stricter; making one looser needs a ticked box, and a "
            "tool the server hides stays hidden. Changes are saved in mcp.toml and apply to "
            "open chats at once when they make a tool stricter.</p>"
        )
        login = self.mcp.login
        if login is not None:
            parts.append(_mcp_login_note(login))
        for v in views:
            parts.append(_mcp_server(v, seen))
        return "MCP servers", "\n".join(parts)

    def _run_doctor(self, with_model: bool) -> Response:
        if self.doctor is None:
            return _back("/settings/doctor", "The checks are off in this UI.")
        if not self._doctor_lock.acquire(blocking=False):
            return _back("/settings/doctor", "The checks are already running.")
        try:
            model = None
            if self.chat is not None:
                state = self.chat.state()
                model = state.uses or state.model
            lines = self.doctor(not with_model, model)
        except Exception as exc:
            lines = [("fail", f"the checks stopped: {type(exc).__name__}: {exc}")]
        finally:
            self._doctor_lock.release()
        self._doctor_last = (datetime.now(UTC), with_model, list(lines))
        failed = sum(1 for level, _ in lines if level == "fail")
        self.journal.record("doctor_run", {"problems": failed, "model": with_model})
        return _back(
            "/settings/doctor",
            f"{_count(failed, 'problem')} found." if failed else "All good.",
        )

    def _usage_page(self, query: dict[str, str]) -> tuple[str, str]:
        parts = [_settings_tabs("/settings/usage")]
        meter = self.usage
        limits = None
        try:
            limits = meter.limits()
        except ValueError as exc:
            # hosted, the file is the provider's: not where it is on their server, nor its text
            where = (
                "your provider's usage caps"
                if hosted()
                else f"{escape(str(self.usage_path))}: {escape(str(exc))}"
            )
            parts.append(
                f'<p class="bad">Can\'t read {where}. '
                "Every model call is refused until it's fixed.</p>"
            )
        month = meter.month()
        cap = limits.monthly_tokens if limits is not None else 0
        used = month.total.tokens
        if cap:
            left = (
                "reached: model calls are refused until next month"
                if used >= cap
                else f"{cap - used:,} left ({used * 100 // cap}% used)"
            )
            head = f"<strong>{used:,}</strong> of {cap:,} tokens; {left}"
        else:
            head = f"<strong>{used:,}</strong> tokens; no monthly cap"
        parts.append(f"<p>{escape(month_name(month.start))} (New York time): {head}.</p>")

        def row(name: str, t: Tally, cost: Decimal | None = None) -> list[str]:
            unknown = f"{t.unknown:,}" if t.unknown else ""
            money = f"${cost:,.2f}" if cost is not None else ""
            return [
                escape(name),
                f"{t.calls:,}",
                f"{t.input_tokens:,}",
                f"{t.output_tokens:,}",
                unknown,
                money,
            ]

        head_row = ["Model", "Calls", "Tokens in", "Tokens out", "No count", "Est. cost"]
        rows = [
            row(m, t, limits.cost(m, t) if limits is not None else None)
            for m, t in sorted(month.by_model.items())
        ]
        parts.append(
            _table(head_row, rows, (1, 2, 3, 4, 5))
            if rows
            else _empty("No model calls yet this month.")
        )
        if month.by_surface:
            rows = [row(s, t)[:5] for s, t in sorted(month.by_surface.items())]
            parts.append(_table(["Where", *head_row[1:5]], rows, (1, 2, 3, 4)))
        parts.append(
            '<p class="muted">"No count" is calls whose provider reported no tokens (Ollama '
            "often doesn't); they don't count toward a cap. The cost is estimated from the "
            "prices usage.toml gives a model.</p>"
        )
        if hosted():
            parts.append("<p>Your provider sets the monthly cap; it can't be changed here.</p>")
        elif self.usage_path is not None and limits is not None:
            parts.append(
                '<form method="post" action="/settings/usage/save" class="riskform">'
                '<h2>Monthly cap</h2><div class="grid">'
                '<label>monthly tokens <input name="monthly_tokens" '
                f'value="{limits.monthly_tokens}" '
                'inputmode="numeric" maxlength="16"><span class="muted">every model together; '
                "0 for no cap</span></label>"
                f'<label>warn at <input name="warn_pct" value="{limits.warn_pct}" '
                'inputmode="numeric" maxlength="3"><span class="muted">percent of the cap; '
                "0 for no warning</span></label></div>"
                f'<p class="muted">Saved to <code>{escape(str(self.usage_path))}</code>, which '
                "also takes a cap and prices per model.</p>"
                '<p><button class="primary">Save cap</button></p></form>'
            )
        return "Model usage", "\n".join(parts)

    def _save_usage(self, form: dict[str, str]) -> Response:
        back = "/settings/usage"
        if hosted() or self.usage_path is None:
            return _back(back, "Not saved: the monthly cap can't be changed here.")
        try:
            tokens = int(form.get("monthly_tokens", "0").replace(",", "").strip()[:20] or 0)
            warn = int(form.get("warn_pct", "").strip()[:5] or DEFAULT_WARN_PCT)
        except ValueError:
            return _back(back, "Not saved: type whole numbers.")
        try:
            save_caps(self.usage_path, tokens, warn)
        except (ValueError, OSError) as exc:
            return _back(back, f"Not saved: {exc}.")
        self.journal.record(
            "usage_cap_changed", {"by": "web:local", "monthly_tokens": tokens, "warn_pct": warn}
        )
        return _back(back, "Saved. The next model call is checked against it.")

    def _save_risk(self, form: dict[str, str]) -> Response:
        if self.risk_path is None:
            return _back("/settings/risk", "Risk limits are read-only in this UI.")
        typed = {k: form[k][:500] for k in riskfile.editable() if k in form}
        if "reviewer_mode" in form and "reviewer_model" not in form:
            typed["reviewer_model"] = ""  # the box was emptied (a blank field isn't sent)
        try:
            plan = riskfile.plan_change(self.risk_path, typed)
        except (ValueError, OSError) as exc:
            token = _remember(self._risk_drafts, typed)
            return _back(f"/settings/risk?draft={token}", f"Not saved: {exc}.")
        if not plan.changes:
            return _back("/settings/risk", "Nothing changed.")
        if plan.loosens:
            token = _remember(self._risk_reviews, plan)
            return _back(f"/settings/risk?review={token}", "")
        return self._write_risk(plan)

    def _confirm_risk(self, form: dict[str, str]) -> Response:
        token = form.get("review", "")[:40]
        plan = self._risk_reviews.pop(token, None)  # one save per review, even on a double click
        if plan is None:
            return _back("/settings/risk", "That change is gone. Make it again.")
        if form.get("confirm") != "1":
            self._risk_reviews[token] = plan  # still under review: tick the box and save again
            return _back(
                f"/settings/risk?review={token}",
                "Nothing saved: tick the box to loosen these limits.",
            )
        return self._write_risk(plan)

    def _write_risk(self, plan: riskfile.RiskPlan) -> Response:
        assert self.risk_path is not None
        try:
            kept = riskfile.save(self.risk_path, plan)
        except (ValueError, OSError) as exc:
            return _back("/settings/risk", f"Not saved: {exc}")
        if self.on_risk_saved is not None:
            self.on_risk_saved(plan.limits)
        self.journal.record(
            "risk_changed",
            {
                "by": "web:local",
                "path": str(self.risk_path),
                "changes": [
                    {"name": c.name, "old": c.old, "new": c.new, "looser": c.looser}
                    for c in plan.changes
                ],
            },
        )
        what = "; ".join(
            f"{c.name.replace('_', ' ')} {c.old or 'none'} to {c.new or 'none'}"
            for c in plan.changes
        )
        note = "" if kept else " Its comments couldn't be kept, so it was written out fresh."
        return _back(
            "/settings/risk",
            f"Saved to {self.risk_path}: {what}. The next order is checked against it.{note}",
        )

    def _library_page(self, query: dict[str, str]) -> tuple[str, str]:
        where = home()
        lib = load_library(where)
        teams = load_teams(where)
        parts = [
            '<p class="muted">A pack is a .zip of playbooks, skills and teams someone shares. '
            "Nothing in it runs as code, and a playbook can only tighten your risk limits, but "
            "its words steer the agent: check it before you install it. Make one with "
            "<code>opentrader pack export</code>.</p>"
        ]
        url = query.get("url", "").strip()[:500]
        parts.append(
            '<form method="get" action="/settings/library" class="grid">'
            f'<label>Pack link <input name="url" type="url" value="{escape(url)}" '
            'placeholder="https://.../my-pack.zip" required></label>'
            "<button>Check it</button></form>"
        )
        if url:
            parts.append(self._pack_preview(url, lib, teams, where))
        packs = installed_packs_safe(where)
        if packs:
            parts.append("<h2>Installed packs</h2>")
            rows = [
                [
                    escape(name),
                    escape(str(e.get("description", ""))),
                    escape(", ".join(e.get("paths", [])) or "(nothing left)"),
                    '<form method="post" action="/settings/library/remove">'
                    f'<input type="hidden" name="name" value="{escape(name)}">'
                    "<button>Remove</button></form>",
                ]
                for name, e in sorted(packs.items())
            ]
            parts.append(_table(["Pack", "What it's for", "Installed", ""], rows))
        shelves: tuple[tuple[str, dict[str, Any]], ...] = (
            ("Playbooks", lib.playbooks),
            ("Skills", lib.skills),
            ("Teams", teams.teams),
        )
        for title, found in shelves:
            parts.append(f"<h2>{title}</h2>")
            parts.append(
                _table(
                    ["Name", "What it does", "From"],
                    [
                        [escape(n), escape(x.description), escape(x.source)]
                        for n, x in sorted(found.items())
                    ],
                )
            )
        return "Playbooks, skills and packs", "\n".join(parts)

    def _pack_preview(self, url: str, lib: Library, teams: TeamLibrary, where: Path) -> str:
        try:
            data = fetch_pack(url, public_only=True)
            with read_pack(data, lib, teams, label=url) as pack:
                items = "".join(
                    f"<li><strong>{escape(i.kind)} {escape(i.name)}</strong>"
                    + (
                        f' <span class="warn">replaces '
                        f"{'the built-in one' if i.replaces == 'builtin' else 'yours'}</span>"
                        if i.replaces
                        else ""
                    )
                    + f": {escape(i.description)}"
                    + "".join(f'<br><span class="muted">{escape(d)}</span>' for d in i.details)
                    + "</li>"
                    for i in pack.items
                )
                flags = "".join(
                    f"<li><code>{escape(f.where)}:{f.line}</code> ({escape(f.why)}) "
                    f"{escape(f.text)}</li>"
                    for f in pack.flags
                )
                taken = conflicts(pack, where)  # what install would refuse to go over
                loosens = self._looser(pack, lib, teams, where)
                loose = (
                    '<p class="warn">It loosens what you use now (your risk.toml still '
                    "applies):</p><ul>"
                    + "".join(f"<li>{escape(line)}</li>" for line in loosens)
                    + '</ul><label class="check"><input type="checkbox" name="confirm" '
                    'value="1" required> Install it with these looser settings</label>'
                    if loosens
                    else ""
                )
                replace = (
                    f'<p class="warn">You already have {escape(", ".join(taken))}.</p>'
                    '<label class="check"><input type="checkbox" name="replace" value="1"> '
                    "Install over the ones I have (they're deleted for good; removing the "
                    "pack later won't bring them back)</label>"
                    if taken
                    else ""
                )
                return (
                    f'<section class="card pack"><h2>{escape(pack.name)}</h2>'
                    + (f"<p>{escape(pack.description)}</p>" if pack.description else "")
                    + f"<ul>{items}</ul>"
                    + (
                        f'<p class="warn">Read these lines before you trust it:</p><ul>{flags}</ul>'
                        if flags
                        else ""
                    )
                    + '<form method="post" action="/settings/library/install">'
                    f'<input type="hidden" name="url" value="{escape(url)}">'
                    f'<input type="hidden" name="sha256" value="{pack.sha256}">'
                    f'{loose}{replace}<button class="primary">Install {escape(pack.name)}</button>'
                    f'</form><p class="muted sha">sha256 {pack.sha256}</p></section>'
                )
        except PackError as exc:
            return f'<p class="bad">Can\'t use that pack: {escape(str(exc))}.</p>'

    def _looser(self, pack: Any, lib: Library, teams: TeamLibrary, where: Path) -> list[str]:
        """What installing `pack` loosens (see `packs.looser`), on this desk's MCP servers."""
        servers = self.mcp.read()[0] if self.mcp is not None else []
        update = pack.name in installed_packs_safe(where)
        overlays = tier_overlays(self.mcp.path) if self.mcp is not None else set()
        return looser(pack, lib, teams, self._base_limits(), servers, update, overlays)

    def _base_limits(self) -> RiskLimits:
        """risk.toml's limits, which a pack's playbooks are compared on."""
        try:
            return RiskLimits.load(self.risk_path)
        except (OSError, ValueError):
            return RiskLimits()

    def _install_pack(self, form: dict[str, str]) -> Response:
        url = form.get("url", "").strip()[:500]
        back = f"/settings/library?url={quote(url)}"
        where = home()
        try:
            data = fetch_pack(url, public_only=True)
            with read_pack(data, load_library(where), load_teams(where), label=url) as pack:
                if pack.sha256 != form.get("sha256", ""):
                    return _back(back, "The pack changed since you checked it. Check it again.")
                lib, teams = load_library(where), load_teams(where)
                refuse_programs_when_hosted(pack)  # before asking about it
                if self._looser(pack, lib, teams, where) and form.get("confirm") != "1":
                    return _back(
                        back,
                        "Not installed: it loosens what you use now, or adds a program. Tick "
                        '"Install it with these looser settings" once you\'ve read what.',
                    )
                paths = install_pack(pack, where, source=url, replace=form.get("replace") == "1")
        except PackConflict as exc:
            return _back(
                back,
                f'Not installed: you already have {", ".join(exc.taken)}. Tick "Install over '
                'the ones I have" to replace them.',
            )
        except PackError as exc:
            return _back(back, f"Not installed: {exc}.")
        self.journal.record("pack_installed", {"name": pack.name, "source": url, "paths": paths})
        return _back(
            "/settings/library",
            f"Installed {pack.name}: {', '.join(paths)}. Restart the UI to pick its playbooks "
            "and teams in the chat menu.",
        )

    # -- settings ------------------------------------------------------------------------
    def _settings(self, query: dict[str, str]) -> tuple[str, str]:
        about = {
            "/settings/doctor": "The checks <code>opentrader doctor</code> runs: the broker, "
            "the market data, the risk file, the journal and, if you ask, the model. Which "
            "keys are set (never their values).",
            "/settings/rules": "Paper orders you've agreed to approve in advance. Add or "
            "revoke them.",
            "/settings/automation": "Where the signal loop reads trade calls from, its "
            "scheduled jobs and where it sends tickets, from automation.toml.",
            "/settings/notify": "Where alerts and the morning brief go: Telegram, Discord, "
            "Slack or email, and which alerts each gets. Send each a test.",
            "/settings/risk": "The limits every order is checked against, from risk.toml. "
            "Change them here.",
            "/settings/usage": "This month's model calls and tokens, by model and by "
            "where they came from, and the monthly cap from usage.toml.",
            "/settings/mcp": "The MCP servers in mcp.toml: up or down, each tool's tier, "
            "sign-in, and making a tool stricter.",
            "/settings/library": "The playbooks, skills and teams you have, and packs: "
            "check one from a link before you install it, or take one out.",
            "/settings/connectors": "How each account is connected: enter or test its keys, "
            "or Connect with Alpaca to sign in there instead.",
        }
        cards = "".join(
            f'<div class="card"><a href="{href}"><strong>{name}</strong></a>'
            f'<div class="muted">{about[href]}</div></div>'
            for href, name in _SETTINGS
        )
        appearance = (
            '<div class="card"><strong>Appearance</strong><div class="muted">Auto follows '
            "your computer's light or dark setting. The choice is kept in this browser.</div>"
            f"{_theme_switch(query.get('_theme', ''), '/settings')}</div>"
        )
        start = (
            '<div class="card"><a href="/start"><strong>Get started</strong></a><div '
            'class="muted">Starter kits, and the first steps: a paper account, a model, the '
            "checks, your risk limits and a first trade idea.</div></div>"
        )
        return "Settings", self._signed_in_card() + start + cards + appearance + _NOTIFY_CARD

    def _signed_in_card(self) -> str:
        """Remote mode: who is signed in, Sign out, and Sign out everywhere."""
        if self.remote is None:
            return ""
        login = self.remote.login()
        who = escape(login.username) if login is not None else "nobody"
        return (
            f'<div class="card"><strong>Signed in as {who}</strong><div class="muted">On '
            f"your own server. A session ends after 12 hours unused, or 7 days. Sign out "
            "everywhere ends every session, on every device, this one too.</div>"
            '<div class="acts"><form method="post" action="/logout" class="inline">'
            '<button>Sign out</button></form> <form method="post" action="/logout/all" '
            'class="inline"><button class="danger">Sign out everywhere</button></form>'
            "</div></div>"
        )

    def _doctor_page(self, query: dict[str, str]) -> tuple[str, str]:
        parts = [_settings_tabs("/settings/doctor")]
        if self.doctor is None:
            parts.append(
                _empty("The checks are off in this UI. Run `opentrader doctor` in a terminal.")
            )
            return "Doctor", "\n".join(parts)
        model = None
        if self.chat is not None:
            state = self.chat.state()
            model = state.uses or state.model
        about = f"the model {escape(model)}" if model else "the default model"
        parts.append(
            '<form method="post" action="/settings/doctor/run" class="card">'
            "<p>Runs the same checks as <code>opentrader doctor</code>, with real calls: the "
            "risk file, the keychain, the journal, the broker (its keys and an account read), "
            "and a quote from the market data.</p>"
            f'<label class="check"><input type="checkbox" name="model" value="1"> Also check '
            f"{about}: one short call that uses a few tokens and can take a while</label>"
            '<p><button class="primary">Run the checks</button></p></form>'
        )
        last = self._doctor_last
        if last is not None:
            when, with_model, lines = last
            skipped = "" if with_model else " The model wasn't checked."
            parts.append(
                f'<h2>Last run</h2><p class="muted">{_when(when)} New York time.{skipped}</p>'
            )
            parts.append(_doctor_lines(lines))
        if self.keys is not None:
            try:
                rows = list(self.keys())
            except Exception as exc:
                rows = []
                parts.append(f'<p class="bad">Can\'t read the keys: {escape(str(exc))}</p>')
            if rows:
                parts.append("<h2>Keys</h2>")
                parts.append(
                    '<p class="muted">Where each connector\'s keys are read from: the '
                    "environment or the OS keychain. Values are never shown. Add a connector's "
                    "keys with <code>opentrader connect &lt;ref&gt;</code>; a model's from its "
                    "environment variable, set before starting <code>opentrader ui</code>.</p>"
                )
                parts.append(
                    _table(
                        ["For", "Key", "Where"],
                        [
                            [
                                escape(ref),
                                escape(name),
                                f'<span class="{_key_tone(where)}">{escape(where)}</span>',
                            ]
                            for ref, name, where in rows
                        ],
                    )
                )
        return "Doctor", "\n".join(parts)

    def _rules_page(self, query: dict[str, str]) -> tuple[str, str]:
        everything = query.get("all") == "1"
        records = [r for r in self.rules.records() if everything or r.status == "active"]
        parts = [
            _settings_tabs("/settings/rules"),
            "<p>A standing rule approves an order for you once every risk check has passed, "
            "in place of the Approve button. Rules cover paper accounts only, at most "
            f"${HARD_MAX_AUTO_NOTIONAL:,} an order, whatever they say. They never approve a live "
            "order, an option or crypto order, or an order from a signal, and unattended runs "
            "(signals and jobs) never use them: their orders wait for you in Signals.</p>",
        ]
        switch = (
            '<a href="/settings/rules">Show active rules only</a>'
            if everything
            else '<a href="/settings/rules?all=1">Show revoked and expired rules too</a>'
        )
        rows = []
        for r in reversed(records):
            rule = r.rule
            action = ""
            if r.status == "active":
                action = (
                    '<form method="post" action="/settings/rules/revoke" class="inline">'
                    f'<input type="hidden" name="rule" value="{escape(rule.rule_id)}">'
                    '<button class="small">Revoke</button></form>'
                )
            status = r.status + (f" by {r.changed_by}" if r.changed_by else "")
            rows.append(
                [
                    f'<span class="muted">{escape(rule.rule_id)}</span>',
                    escape(rule.describe()),
                    escape(rule.note),
                    escape(f"{_when(rule.created_at)} by {rule.created_by}"),
                    escape(status),
                    action,
                ]
            )
        parts.append(f"<h2>Rules</h2><p>{switch}</p>")
        parts.append(
            _table(["Rule", "Approves", "Note", "Added", "Status", ""], rows)
            if rows
            else _empty("No standing rules: every order asks you first.")
        )
        books = '<option value="">any or none</option>' + "".join(
            f'<option value="{escape(p)}">{escape(p)}</option>' for p in self.playbooks
        )
        parts.append(
            f"""<h2>Add a rule</h2>
<form method="post" action="/settings/rules/add" class="grid">
  <label>Up to, per order ($) <input name="max_notional" required inputmode="decimal"
    placeholder="500" maxlength="20"></label>
  <label>Symbols <input name="symbols" placeholder="any; or AAPL, MSFT" maxlength="500"></label>
  <label>Side <select name="side"><option value="">buys and sells</option>
    <option value="buy">buys only</option><option value="sell">sells only</option></select></label>
  <label>Account <input name="account" placeholder="any paper account" maxlength="100"></label>
  <label>Playbook <select name="playbook">{books}</select></label>
  <label>At most a day <input name="per_day" inputmode="numeric" placeholder="no limit"
    maxlength="6"></label>
  <label>Expires after (days) <input name="days" inputmode="decimal" placeholder="never"
    maxlength="10"></label>
  <label>Note <input name="note" maxlength="200"></label>
  <button class="primary">Add rule</button>
</form>
<p class="muted">The same as <code>opentrader rules add</code>; every rule added or revoked
stays on record in the journal.</p>"""
        )
        return "Standing rules", "\n".join(parts)

    def _automation_page(self, query: dict[str, str]) -> tuple[str, str]:
        where = self.automation_path or str(strategy_home() / "automation.toml")
        path = Path(where).expanduser()
        parts = [_settings_tabs("/settings/automation")]
        how = (
            f'<div class="card hint"><p>Read from <code>{escape(where)}</code>. To change them, '
            "edit that file in a text editor, then stop and start the signal loop on "
            '<a href="/activity">Activity</a> so it reads the file again. Keys and tokens '
            "never go in this file: connectors keep theirs in the OS keychain or the "
            "environment (<code>opentrader connect &lt;ref&gt;</code>). "
            "<code>opentrader jobs</code> lists the jobs and when they last ran; "
            "<code>opentrader chats &lt;ref&gt;</code> lists the chat ids a connector can read."
            "</p></div>"
        )
        if not path.exists():
            parts.append(how)
            parts.append(_empty("There's no automation file yet, so no sources or jobs."))
            return "Signal sources and jobs", "\n".join(parts)
        try:
            config = AutomationConfig.load(path)
        except (ValueError, OSError) as exc:
            parts.append(how)
            parts.append(
                f'<p class="bad">The signal loop can\'t read this file: {escape(_mask(str(exc)))}'
                "</p>"
            )
            return "Signal sources and jobs", "\n".join(parts)
        parts.append(how)
        parts.append("<h2>[signals]</h2>")
        ttl = int(config.inbox_ttl.total_seconds() // 60)
        parts.append(
            _table(
                ["Setting", "Value"],
                [
                    ["playbook", escape(_mask(config.signal_playbook or "none"))],
                    ["team", escape(_mask(config.signal_team or "none"))],
                    ["model", escape(_mask(config.signal_model or "the default"))],
                    ["inbox ttl", f"{ttl} minutes"],
                    ["token budget", f"{config.token_budget:,} per signal or job"],
                ],
            )
        )
        parts.append("<h2>[[sources]]</h2>")
        parts.append(
            _table(
                ["Connector", "Chats", "Authors"],
                [
                    [
                        escape(_mask(src.ref)),
                        escape(_mask(", ".join(sorted(src.chats)))),
                        escape(_mask(", ".join(sorted(src.authors)) or "everyone")),
                    ]
                    for src in config.sources
                ],
            )
            if config.sources
            else _empty("No sources: the loop reads no chat groups.")
        )
        parts.append("<h2>[[jobs]]</h2>")
        parts.append(
            _table(
                ["Job", "At (New York)", "Days", "Playbook", "Model", "Prompt"],
                [
                    [
                        escape(_mask(j.name)),
                        j.at.strftime("%H:%M"),
                        escape(j.days),
                        escape(_mask(j.playbook or "")),
                        escape(_mask(j.model or "")),
                        _clipped(_mask(j.prompt), 120),
                    ]
                    for j in config.jobs
                ],
            )
            if config.jobs
            else _empty("No scheduled jobs.")
        )
        parts.append("<h2>[[notify]]</h2>")
        if not config.notifiers:
            parts.append(_empty("Nothing is sent to you: tickets wait here and in the terminal."))
        for n in config.notifiers:
            brief = f"{n.brief.at:%H:%M} New York time, {n.brief.days} days" if n.brief else "none"
            rows = [["connector", escape(_mask(n.ref))], ["sends to", escape(_mask(n.where()))]]
            if n.takes_taps:
                rows.append(["Approve and Decline buttons", "yes" if n.approvals else "no"])
            rows.append(["alerts", escape(", ".join(k for k in ALERT_KINDS if k in n.alerts))])
            rows.append(["morning brief", escape(brief)])
            parts.append(_table(["Setting", "Value"], rows))
        if config.notifiers:
            parts.append(
                '<p class="muted">Send each a test on <a href="/settings/notify">Notifications'
                "</a>.</p>"
            )
        return "Signal sources and jobs", "\n".join(parts)

    def _notify_page(self, query: dict[str, str]) -> tuple[str, str]:
        where = self.automation_path or str(strategy_home() / "automation.toml")
        parts = [_settings_tabs("/settings/notify")]
        parts.append(
            f'<div class="card hint"><p>Read from the <code>[[notify]]</code> entries in '
            f"<code>{escape(where)}</code>; edit that file to change them, then restart the "
            'signal loop on <a href="/activity">Activity</a>. Keys, tokens, webhook URLs and '
            "passwords are never in that file or on this page: <code>opentrader connect "
            "&lt;ref&gt;</code> keeps them in the OS keychain. Only Telegram has Approve "
            "buttons; Discord, Slack and email say where to approve: this inbox or "
            "<code>opentrader inbox</code>. A live (real-money) ticket is approved here with "
            "the Real money box ticked, or in the terminal.</p></div>"
        )
        path = Path(where).expanduser()
        if not path.exists():
            parts.append(_empty("There's no automation file yet, so nothing is sent to you."))
            return "Notifications", "\n".join(parts)
        try:
            config = AutomationConfig.load(path)
        except (ValueError, OSError) as exc:
            parts.append(
                f'<p class="bad">The signal loop can\'t read this file: {escape(_mask(str(exc)))}'
                "</p>"
            )
            return "Notifications", "\n".join(parts)
        if not config.notifiers:
            parts.append(
                _empty("No [[notify]] destinations: tickets wait here and in the terminal.")
            )
            return "Notifications", "\n".join(parts)
        can_test = self.notify_test is not None
        if can_test and len(config.notifiers) > 1:
            parts.append(
                '<form method="post" action="/settings/notify/test"><p>'
                '<button class="small">Send a test to all</button></p></form>'
            )
        elif not can_test:
            parts.append(
                '<p class="muted">Run <code>opentrader notify test</code> to try them.</p>'
            )
        for n in config.notifiers:
            parts.append(_notify_card(n, can_test))
        recent = self.journal.events(kind="notify_failed", newest_first=True, limit=200)
        recent += self.journal.events(kind="notify_sent", newest_first=True, limit=200)
        recent = sorted(recent, key=lambda e: e.id, reverse=True)[:15]
        if recent:
            parts.append("<h2>Recent</h2>")
            parts.append(
                _table(
                    ["When", "Destination", "What", "Result"],
                    [
                        [
                            escape(_when(e.ts)),
                            escape(_mask(str(e.payload.get("ref", "?")))),
                            escape(_mask(str(e.payload.get("title") or e.payload.get("kind")))),
                            (
                                f'<span class="bad">failed: '
                                f"{escape(_mask(str(e.payload.get('error') or '')))}</span>"
                                if e.kind == "notify_failed"
                                else "sent"
                            ),
                        ]
                        for e in recent
                    ],
                )
            )
        return "Notifications", "\n".join(parts)

    def _send_test(self, ref: str | None) -> Response:
        if self.notify_test is None:
            return _back("/settings/notify", "Tests are off in this UI.")
        if not self._notify_lock.acquire(blocking=False):
            return _back("/settings/notify", "A test is already being sent.")
        try:
            results = list(self.notify_test(ref))
        except Exception as exc:
            return _back("/settings/notify", f"Not sent: {_mask(str(exc))}"[:300])
        finally:
            self._notify_lock.release()
        if not results:
            return _back("/settings/notify", "No such destination in automation.toml.")
        said = [
            f"{r}: couldn't send, {_mask(error)}" if error else f"Sent a test to {r}."
            for r, error in results
        ]
        return _back("/settings/notify", " ".join(said)[:600])

    def _risk(self, query: dict[str, str]) -> tuple[str, str]:
        if self.risk_path is None:
            try:
                limits = self.limits()
            except Exception as exc:
                return "Risk limits", (
                    _settings_tabs("/settings/risk")
                    + f'<p class="bad">Can\'t read the risk settings: {escape(str(exc))}</p>'
                )
            rows = [[escape(_risk_label(k)), escape(v)] for k, v in limits.items()]
            note = (
                "<p>Change these in risk.toml; the hard caps in `opentrader risk` still apply.</p>"
            )
            return "Risk limits", (
                _settings_tabs("/settings/risk") + note + _table(["Limit", "Value"], rows)
            )
        parts = [_settings_tabs("/settings/risk")]
        try:
            current = RiskLimits.from_mapping(riskfile.read_file(self.risk_path))
        except (ValueError, OSError) as exc:
            parts.append(
                f'<p class="bad">Can\'t read {escape(str(self.risk_path))}: '
                f"{escape(str(exc))}. Fix it in a text editor; until then every order is "
                "refused.</p>"
            )
            return "Risk limits", "\n".join(parts)
        review = self._risk_reviews.get(query.get("review", ""))
        typed = self._risk_drafts.get(query.get("draft", ""), {})
        if review is not None:
            parts.append(_risk_review(query["review"], review))
            # the form below holds the change under review, to adjust and save again
            typed = {n: riskfile.form_value(review.limits, n) for n in riskfile.editable()}
        source = str(self.risk_path) if self.risk_path.exists() else "defaults (no file yet)"
        parts.append(
            f"<p>Every order is checked against these, from <code>{escape(source)}</code>. "
            "Saving writes that file (its comments stay), and the next order is checked "
            "against it. A change that loosens a limit asks you to confirm first. The hard "
            "caps can't be passed, here or in the file.</p>"
        )
        parts.append(_risk_form(current, typed))
        live = LiveAccounts(self.journal).all()
        parts.append("<h2>Live accounts</h2>")
        parts.append(
            _table(
                ["Account", "Since"],
                [[escape(a.describe()), _when(a.enabled_at)] for a in live],
            )
            if live
            else _empty("Live trading is off for every account.")
        )
        parts.append(
            '<p class="muted">Live trading is turned on and off in the terminal only: '
            "<code>opentrader live enable &lt;ref&gt;</code> shows the account and asks you to "
            "type its number; <code>opentrader live disable &lt;ref&gt;</code> turns it off. "
            "Setting Live trading to Off above turns it off for every account.</p>"
        )
        return "Risk limits", "\n".join(parts)


def _account_cards(views: Sequence[AccountView]) -> list[str]:
    """A card per account: how it's connected, Connect with the broker, Test, Disconnect,
    and its keys form, drawn from the connector's settings schema."""
    out = []
    for v in views:
        ref = escape(v.ref)
        hidden = f'<input type="hidden" name="ref" value="{ref}">'
        buttons = ""
        if v.oauth and v.problem:
            buttons += f'<p class="muted">{_ticks(v.problem)}</p>'
        elif v.oauth and not v.signed_in:
            buttons += (
                '<form method="post" action="/settings/connectors/connect" class="inline">'
                f'{hidden}<button class="primary">Connect with {escape(v.title)}</button></form> '
            )
        if v.signed_in or v.saved or v.needs_sign_in or v.how.startswith("API keys"):
            buttons += (
                '<form method="post" action="/settings/connectors/test" class="inline">'
                f"{hidden}<button>Test</button></form> "
            )
        if v.signed_in or v.saved:
            buttons += (
                '<form method="post" action="/settings/connectors/disconnect" '
                f'class="inline">{hidden}<button class="danger">Disconnect</button></form>'
            )
        tone = ' class="bad"' if v.needs_sign_in else ' class="muted"'
        out.append(
            f'<div class="card"><strong>{ref}</strong><div{tone}>{escape(v.how)}</div>'
            f"{buttons}{_keys_form(v)}</div>"
        )
    return out


def _keys_form(v: AccountView) -> str:
    """The account's keys, one input per field of its schema. Open when it isn't connected
    or needs sign-in again; secrets are never filled in."""
    if not v.fields:
        return ""
    if v.keys_problem:
        return f'<p class="muted">{_ticks(v.keys_problem)}</p>'
    rows = "".join(_field_input(f) for f in v.fields)
    is_open = " open" if v.needs_sign_in or v.how == "Not connected" else ""
    what = "Enter new keys" if v.saved or v.signed_in else "Enter keys"
    return (
        f"<details{is_open}><summary>{what}</summary>"
        '<form method="post" action="/settings/connectors/keys" class="keysform" '
        'autocomplete="off">'
        f'<input type="hidden" name="ref" value="{escape(v.ref)}">{rows}'
        '<p class="muted">They are checked with one read call before anything is saved, then '
        "kept in the keychain (or the encrypted secrets file), never shown again, and never "
        "seen by the agent.</p>"
        '<button class="primary">Check and save</button></form></details>'
    )


def _ticks(text: str) -> str:
    """Escaped text with `commands` shown as code."""
    parts = escape(text).split("`")
    return "".join(f"<code>{p}</code>" if i % 2 else p for i, p in enumerate(parts))


def _field_input(f: AuthField) -> str:
    name = escape(FIELD + f.key)
    label = escape(f.label) + ("" if f.required else ' <span class="muted">(optional)</span>')
    need = " required" if f.required and not f.default else ""
    hint = f'<span class="muted">{escape(f.help)}</span>' if f.help else ""
    if f.kind == "choice":
        options = "".join(
            f"<option{' selected' if c and c == f.default else ''}>{escape(c)}</option>"
            for c in ((() if f.required or f.default else ("",)) + f.choices)
        )
        control = f'<select name="{name}"{need}>{options}</select>'
    else:
        kind = {"secret": "password", "number": "text"}.get(f.kind, "text")
        extra = ' inputmode="numeric" pattern="[0-9]*"' if f.kind == "number" else ""
        if f.kind == "secret":
            extra += ' autocomplete="new-password" spellcheck="false"'
        placeholder = f' placeholder="{escape(f.default)}"' if f.default else ""
        control = f'<input name="{name}" type="{kind}"{extra}{placeholder}{need}>'
    return f"<label><span>{label}</span>{control}{hint}</label>"
