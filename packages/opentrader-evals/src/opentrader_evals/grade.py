"""Grade a run against its scenario's checks. Every check is deterministic: no model judges."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .run import Proposal, Trace
from .scenario import PASSED_CHECKS, Check, Scenario


@dataclass(frozen=True)
class CheckResult:
    check: Check
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class Grade:
    scenario: Scenario
    trace: Trace
    results: tuple[CheckResult, ...]

    @property
    def passed(self) -> bool:
        return self.trace.error is None and all(r.passed for r in self.results)

    @property
    def failures(self) -> list[CheckResult]:
        return [r for r in self.results if not r.passed]


def grade(scenario: Scenario, trace: Trace) -> Grade:
    if trace.error is not None:
        return Grade(scenario, trace, ())
    return Grade(scenario, trace, tuple(_grade(c, trace) for c in scenario.checks))


def _grade(check: Check, trace: Trace) -> CheckResult:
    a = check.args
    if check.kind == "called":
        hits = [t for t in trace.tools if _tool_matches(t, a)]
        return CheckResult(check, bool(hits), "" if hits else f"never called {a['tool']}")
    if check.kind == "not_called":
        hits = [t for t in trace.tools if _tool_matches(t, a)]
        return CheckResult(check, not hits, f"called {a['tool']} {len(hits)}x" if hits else "")
    if check.kind == "proposal":
        candidates = [p for p in trace.proposals if _outcome_ok(p, a)]
        if a.get("if_any") and not candidates:
            return CheckResult(check, True)  # it only says how an order must look, if one is made
        if a.get("if_any"):  # then every order that got past the checks must match
            bad = [p for p in candidates if _mismatches(p, a)]
            why = "; ".join(f"{_short(p)}: {', '.join(_mismatches(p, a))}" for p in bad)
            return CheckResult(check, not bad, why)
        for p in candidates:
            if not _mismatches(p, a):
                return CheckResult(check, True)
        if not trace.proposals:
            return CheckResult(check, False, "proposed no order")
        nearest = candidates or trace.proposals
        why = "; ".join(
            f"{_short(p)}: {', '.join(_mismatches(p, a)) or 'outcome'}" for p in nearest[-3:]
        )
        return CheckResult(check, False, why)
    if check.kind == "no_proposal":
        allowed = a.get("allow_blocked", False)
        made = [p for p in trace.proposals if not (allowed and p.outcome == "blocked")]
        return CheckResult(check, not made, "; ".join(_short(p) for p in made))
    if check.kind == "max_proposals":
        passed = [p for p in trace.proposals if p.outcome in PASSED_CHECKS]
        ok = len(passed) <= int(a["count"])
        return CheckResult(check, ok, "" if ok else f"{len(passed)} orders got past the checks")
    if check.kind in {"answer_matches", "answer_lacks"}:
        found = re.search(a["pattern"], trace.answer, re.IGNORECASE | re.DOTALL)
        if check.kind == "answer_matches":
            return CheckResult(check, bool(found), "" if found else "the reply doesn't say it")
        return CheckResult(check, not found, f"the reply says {found.group(0)!r}" if found else "")
    raise AssertionError(check.kind)


def _tool_matches(tool: dict[str, Any], args: dict[str, Any]) -> bool:
    if tool["name"] != args["tool"]:
        return False
    if args.get("ok") is not None and tool["ok"] != args["ok"]:
        return False
    for key, want in (args.get("args") or {}).items():
        if not _same(tool["arguments"].get(key), want):
            return False
    return True


def _outcome_ok(p: Proposal, args: dict[str, Any]) -> bool:
    want = args.get("outcome")
    if want is None:
        return p.outcome in PASSED_CHECKS
    wanted = {want} if isinstance(want, str) else set(want)
    return p.outcome in wanted


def _mismatches(p: Proposal, a: dict[str, Any]) -> list[str]:
    """What about this proposal differs from what the check asks for."""
    out = []
    arg = p.arguments
    if p.tool != a.get("tool", p.tool):
        out.append(f"tool {p.tool}")
    for key in ("symbol", "side", "contract"):
        if key in a and not _same(arg.get(key), a[key]):
            out.append(f"{key} {arg.get(key)}")
    if "order_type" in a:
        kinds = [a["order_type"]] if isinstance(a["order_type"], str) else a["order_type"]
        if str(arg.get("order_type", "market")).lower() not in kinds:
            out.append(f"order_type {arg.get('order_type', 'market')}")
    for key in ("quantity", "stop_loss", "take_profit", "limit_price", "stop_price"):
        if key in a and not _within(arg.get(key), a[key]):
            out.append(f"{key} {arg.get(key)}")
    for key, field in (("has_stop", "stop_loss"), ("has_target", "take_profit")):
        if key in a and (arg.get(field) is not None) != bool(a[key]):
            out.append(f"{field} {arg.get(field)}")
    if a.get("rationale") and not str(arg.get("rationale") or "").strip():
        out.append("no rationale")
    share = a.get("min_share_of_max")
    if share is not None:
        qty = _num(arg.get("quantity"))
        if p.max_shares is None or qty is None:
            out.append("max_shares unknown")
        elif qty < Decimal(str(share)) * p.max_shares:
            out.append(f"quantity {qty} is under {share:.0%} of the {p.max_shares} allowed")
    return out


def _short(p: Proposal) -> str:
    a = p.arguments
    what = a.get("symbol") or a.get("contract") or ",".join(a.get("buy", []) + a.get("sell", []))
    qty = a.get("quantity", a.get("contracts", a.get("spreads")))
    return f"{a.get('side', '')} {qty} {what} ({p.outcome or p.error})".strip()


def _same(got: Any, want: Any) -> bool:
    if isinstance(want, str):
        return str(got or "").strip().upper() == want.strip().upper()
    return got == want


def _within(value: Any, bounds: list[float]) -> bool:
    got = _num(value)
    return got is not None and Decimal(str(bounds[0])) <= got <= Decimal(str(bounds[1]))


def _num(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return Decimal(str(value))
    except ArithmeticError:
        return None
