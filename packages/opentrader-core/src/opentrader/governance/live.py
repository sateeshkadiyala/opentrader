"""Live trading, turned on one strategy and one account at a time.

A broker ref whose account part is `live` (or starts with `live-`), such as `alpaca:live`,
opens the broker's real-money account. Orders there are blocked until the user runs
`opentrader live enable <ref>` in the strategy that trades it (or turns Real money on from
that strategy's page), which records in the journal, tagged with that strategy:

- the account ref and the account number the broker reported, so another login under the
  same ref is still refused;
- a per-order cap and a daily order cap for that account, which tighten risk.toml for its
  orders (the agent sizes trades to them too).

Turning it on for one strategy turns it on for no other, even one on the same account: each
strategy asks for its own confirm and has its own caps. What every strategy shares stays
shared: risk.toml, and the daily order count, which counts every strategy's orders on the
account. Events from before strategies belong to main.

The model has no tool for this, as with standing rules. Live tickets always ask: standing
rules never approve them, an unattended run only queues them, the terminal wants `live` typed,
the web UI a ticked "Real money" box, and a Telegram tap can't approve them at all.

`OPENTRADER_PAPER_ONLY` (set by the hosted gateway for its customers) turns all of this off
for the process: `live enable` refuses, and an account turned on before counts as off.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal

from ..core.paths import MAIN
from ..journal import Journal
from .risk import RiskLimits

DEFAULT_MAX_ORDER = Decimal("1000")
DEFAULT_MAX_ORDERS_PER_DAY = 5
# The loosest a live account may be set, whatever the user asks for.
HARD_MAX_ORDER = Decimal("25000")
HARD_MAX_ORDERS_PER_DAY = 50


PAPER_ONLY_ENV = "OPENTRADER_PAPER_ONLY"


def paper_only() -> bool:
    """Whether this process may never trade real money: OPENTRADER_PAPER_ONLY is set to
    anything but "" or "0"."""
    return os.environ.get(PAPER_ONLY_ENV, "").strip() not in ("", "0")


def is_live_ref(ref: str) -> bool:
    """Whether a broker ref names a real-money account: `alpaca:live`, `alpaca:live-ira`."""
    _, _, account = ref.partition(":")
    account = account.lower()
    return account == "live" or account.startswith(("live-", "live_"))


@dataclass(frozen=True)
class LiveAccount:
    account_ref: str
    account_number: str | None
    max_order_notional: Decimal
    max_orders_per_day: int
    enabled_at: datetime
    enabled_by: str
    strategy: str = MAIN

    def describe(self) -> str:
        number = f" (account {self.account_number})" if self.account_number else ""
        return (
            f"{self.strategy} on {self.account_ref}{number}: orders up to "
            f"${self.max_order_notional:,.2f}, {self.max_orders_per_day} a day"
        )

    def limits(self, limits: RiskLimits) -> RiskLimits:
        """risk.toml's limits tightened by this account's caps."""
        return replace(
            limits,
            max_order_notional=min(limits.max_order_notional, self.max_order_notional),
            max_orders_per_day=min(limits.max_orders_per_day, self.max_orders_per_day),
        )


class LiveAccounts:
    """The strategies and accounts live trading is on for, kept in the journal (the latest
    event for a strategy and account wins). `strategy` defaults to the journal's own."""

    def __init__(self, journal: Journal) -> None:
        self.journal = journal

    def _strategy(self, strategy: str | None) -> str:
        return strategy or self.journal.strategy

    def enable(
        self,
        account_ref: str,
        account_number: str | None,
        max_order_notional: Decimal = DEFAULT_MAX_ORDER,
        max_orders_per_day: int = DEFAULT_MAX_ORDERS_PER_DAY,
        by: str = "user:local",
        strategy: str | None = None,
    ) -> LiveAccount:
        strategy = self._strategy(strategy)
        if paper_only():
            raise ValueError("this opentrader is paper-only: live trading can't be turned on")
        if not is_live_ref(account_ref):
            raise ValueError(f"{account_ref} is not a live account ref (such as alpaca:live)")
        if not max_order_notional.is_finite() or not 0 < max_order_notional <= HARD_MAX_ORDER:
            raise ValueError(f"the per-order cap must be above $0 and at most ${HARD_MAX_ORDER:,}")
        if not 0 < max_orders_per_day <= HARD_MAX_ORDERS_PER_DAY:
            raise ValueError(f"the daily order cap must be 1 to {HARD_MAX_ORDERS_PER_DAY}")
        self.journal.view(strategy).record(
            "live_enabled",
            {
                "account_number": account_number,
                "max_order_notional": max_order_notional,
                "max_orders_per_day": max_orders_per_day,
                "by": by,
            },
            account_ref=account_ref,
        )
        found = self.get(account_ref, strategy)
        assert found is not None
        return found

    def disable(
        self, account_ref: str, by: str = "user:local", strategy: str | None = None
    ) -> bool:
        """Turn it off for one strategy. Returns False when it wasn't on there."""
        strategy = self._strategy(strategy)
        if self.get(account_ref, strategy) is None:
            return False
        self.journal.view(strategy).record("live_disabled", {"by": by}, account_ref=account_ref)
        return True

    def disable_everywhere(self, account_ref: str, by: str = "user:local") -> list[str]:
        """Turn it off for every strategy on this account. Returns the strategies it was on
        for."""
        names = [a.strategy for a in self.all() if a.account_ref == account_ref]
        for name in names:
            self.disable(account_ref, by, name)
        return names

    def get(self, account_ref: str, strategy: str | None = None) -> LiveAccount | None:
        if paper_only():
            return None
        strategy = self._strategy(strategy)
        events = [
            e
            for e in self.journal.events(account_ref=account_ref, newest_first=True)
            if e.kind in ("live_enabled", "live_disabled") and (e.strategy or MAIN) == strategy
        ][:1]
        if not events or events[0].kind == "live_disabled":
            return None
        e = events[0]
        p = e.payload
        return LiveAccount(
            account_ref=account_ref,
            account_number=p.get("account_number"),
            max_order_notional=Decimal(str(p["max_order_notional"])),
            max_orders_per_day=int(p["max_orders_per_day"]),
            enabled_at=e.ts,
            enabled_by=p.get("by", ""),
            strategy=strategy,
        )

    def all(self) -> list[LiveAccount]:
        """Every strategy and account live trading is on for."""
        pairs = {
            (e.strategy or MAIN, e.account_ref)
            for e in self.journal.events(kind="live_enabled")
            if e.account_ref is not None
        }
        found = (self.get(ref, name) for name, ref in sorted(pairs))
        return [a for a in found if a is not None]
