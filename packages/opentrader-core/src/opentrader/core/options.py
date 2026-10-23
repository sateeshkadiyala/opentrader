"""Option contracts: OCC symbols, chains and the data port that serves them.

A contract is named by its OCC symbol, such as AAPL250117C00190000: the underlying, the
expiry as YYMMDD, C or P, and the strike times 1000 in eight digits. Prices are per share,
as every venue quotes them; one contract covers `multiplier` shares (100 for US equity
options), so its cost is price x multiplier x contracts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from .crypto import crypto_pair, is_crypto_symbol
from .models import AssetClass, Instrument, OptionDetails, OptionRight

OCC_SYMBOL = re.compile(r"^([A-Z][A-Z0-9.]{0,5})(\d{6})([CP])(\d{8})$")
# The `source` of the orders a broker books for a contract at its expiry: closing it worthless
# or in cash ("expiry"), or exercising it or being assigned into shares (the contract's
# closing order and the share order alike).
SETTLEMENT_SOURCES = frozenset({"expiry", "exercise", "assignment"})
# Journal events saying what happened to a contract at expiry, one per closing order.
EXPIRY_EVENTS = ("option_exercise", "option_assignment", "option_expired")


def parse_occ(symbol: str) -> OptionDetails:
    """The contract an OCC symbol names. Raises ValueError for anything else."""
    m = OCC_SYMBOL.match(symbol.strip().upper())
    if not m:
        raise ValueError(f"{symbol!r} is not an option symbol like AAPL250117C00190000")
    root, ymd, right, strike = m.groups()
    try:
        expiry = datetime(2000 + int(ymd[:2]), int(ymd[2:4]), int(ymd[4:]), tzinfo=UTC)
    except ValueError:
        raise ValueError(f"{symbol!r} has no valid expiry date") from None
    if int(strike) == 0:
        raise ValueError(f"{symbol!r} has a zero strike")
    return OptionDetails(
        root, expiry, Decimal(strike) / 1000, OptionRight.CALL if right == "C" else OptionRight.PUT
    )


def occ_symbol(underlying: str, expiry: date, right: OptionRight, strike: Decimal) -> str:
    thousandths = Decimal(strike) * 1000
    if thousandths != thousandths.to_integral_value() or not 0 < thousandths < 10**8:
        raise ValueError(f"{strike} is not a valid strike")
    code = "C" if right is OptionRight.CALL else "P"
    return f"{underlying.upper()}{expiry:%y%m%d}{code}{int(thousandths):08d}"


def is_option_symbol(symbol: str) -> bool:
    return bool(OCC_SYMBOL.match(symbol.strip().upper()))


def resolve_instrument(symbol: str) -> Instrument:
    """A ticker is a US stock, an OCC symbol that option contract, and BTC/USD (or BTC-USD)
    that crypto pair."""
    symbol = symbol.strip().upper()
    if is_option_symbol(symbol):
        return Instrument(symbol, AssetClass.OPTION, option=parse_occ(symbol))
    if is_crypto_symbol(symbol):
        return Instrument(crypto_pair(symbol), AssetClass.CRYPTO)
    return Instrument(symbol, AssetClass.EQUITY)


def multiplier(instrument: Instrument) -> int:
    """Shares per unit: 100 for a standard option contract, 1 for everything else."""
    return instrument.option.multiplier if instrument.option is not None else 1


def expiry_date(option: OptionDetails) -> date:
    """The expiry as a calendar date (OCC dates have no time of day)."""
    return option.expiry.date()


def underlying_of(instrument: Instrument) -> str:
    return instrument.option.underlying if instrument.option is not None else instrument.symbol


def describe_contract(instrument: Instrument) -> str:
    """AAPL Jan 17 '25 190 call, or the plain symbol for anything that isn't an option."""
    o = instrument.option
    if o is None:
        return instrument.symbol
    strike = f"{o.strike.normalize():f}"
    return f"{o.underlying} {o.expiry:%b %d '%y} {strike} {o.right.value}"


@dataclass(frozen=True)
class OptionQuote:
    """One contract on a chain. Greeks are whatever the feed gives (often none)."""

    instrument: Instrument
    bid: Decimal | None
    ask: Decimal | None
    last: Decimal | None
    volume: int | None = None
    open_interest: int | None = None
    implied_volatility: Decimal | None = None
    delta: Decimal | None = None
    ts: datetime | None = None

    @property
    def mid(self) -> Decimal | None:
        if self.bid and self.ask and self.ask >= self.bid:
            return (self.bid + self.ask) / 2
        return None


@runtime_checkable
class OptionsDataPort(Protocol):
    """A market data feed that also serves option chains. Its `quote()` must accept an
    option instrument, so the risk checks can price a contract."""

    def option_expirations(self, underlying: str) -> list[date]: ...

    def option_chain(self, underlying: str, expiry: date) -> list[OptionQuote]: ...
