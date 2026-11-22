"""Your own criteria for which ideas a strategy looks at, before the agent sees them.

A filter is in a strategy's automation.toml, for every source at once, and on a chat source
for that source alone:

```toml
[filter]                       # every idea this strategy gets (not the ones you send)
symbols = ["AAPL", "MSFT"]     # only these (empty or left out: any)
skip_symbols = ["GME"]         # never these
sides = ["buy"]                # buy, sell, or both (left out)
keywords = ["breakout"]        # the message must mention one of these
skip_keywords = ["lotto"]      # and none of these
min_price = 5                  # the idea's entry price, when it gives one
max_price = 500

[[sources]]
ref = "discord:main"
chats = ["112233"]
skip_keywords = ["yolo"]       # the same keys, for this source only
```

An idea the filter leaves out is kept as Skipped, with the reason, and never reaches the
model, so it costs nothing. A filter only narrows: it never places, approves or sizes an
order, and the guardrails still check whatever gets through. An idea with no entry price
passes the price limits: the agent looks up the price, and the guardrails check it again.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from ..core.models import Side, Signal

FILTER_KEYS = frozenset(
    {"symbols", "skip_symbols", "sides", "keywords", "skip_keywords", "min_price", "max_price"}
)
MANUAL = "manual"  # ideas you send yourself (`opentrader signal`) are never filtered
_SIDES = {"buy": Side.BUY, "sell": Side.SELL}
MAX_WORDS = 200  # per list: a filter is a short list, not a database


@dataclass(frozen=True)
class SignalFilter:
    symbols: frozenset[str] = frozenset()
    skip_symbols: frozenset[str] = frozenset()
    sides: frozenset[Side] = frozenset()  # empty: both
    keywords: tuple[str, ...] = ()
    skip_keywords: tuple[str, ...] = ()
    min_price: Decimal | None = None
    max_price: Decimal | None = None

    @property
    def empty(self) -> bool:
        return self == SignalFilter()

    def why_not(self, signal: Signal) -> str | None:
        """Why this filter leaves `signal` out, in words; None when it passes."""
        if signal.source == MANUAL:
            return None
        symbol = _underlying(signal)
        if self.symbols and symbol not in self.symbols:
            return f"{symbol} isn't one of your symbols"
        if symbol in self.skip_symbols:
            return f"{symbol} is on your skip list"
        if self.sides and signal.side is not None and signal.side not in self.sides:
            return f"it's a {signal.side.value}, and you take {self._sides()} only"
        text = signal.raw_text.lower()
        if self.keywords and not any(_mentions(text, k) for k in self.keywords):
            return f"it mentions none of {', '.join(self.keywords)}"
        for word in self.skip_keywords:
            if _mentions(text, word):
                return f"it mentions {word}"
        price = signal.entry
        if price is not None and self.min_price is not None and price < self.min_price:
            return f"its price ${price:,} is under ${self.min_price:,}"
        if price is not None and self.max_price is not None and price > self.max_price:
            return f"its price ${price:,} is over ${self.max_price:,}"
        return None

    def describe(self) -> list[str]:
        """The filter in words, one line per rule."""
        out = []
        if self.symbols:
            out.append(f"only {', '.join(sorted(self.symbols))}")
        if self.skip_symbols:
            out.append(f"never {', '.join(sorted(self.skip_symbols))}")
        if self.sides:
            out.append(f"{self._sides()} only")
        if self.keywords:
            out.append(f"must mention {' or '.join(self.keywords)}")
        if self.skip_keywords:
            out.append(f"skip if it mentions {' or '.join(self.skip_keywords)}")
        if self.min_price is not None and self.max_price is not None:
            out.append(f"price ${self.min_price:,} to ${self.max_price:,}")
        elif self.min_price is not None:
            out.append(f"price at least ${self.min_price:,}")
        elif self.max_price is not None:
            out.append(f"price at most ${self.max_price:,}")
        return out

    def to_toml(self) -> dict[str, Any]:
        """The filter as automation.toml keys; empty ones left out."""
        out: dict[str, Any] = {}
        if self.symbols:
            out["symbols"] = sorted(self.symbols)
        if self.skip_symbols:
            out["skip_symbols"] = sorted(self.skip_symbols)
        if self.sides:
            out["sides"] = sorted(s.value for s in self.sides)
        if self.keywords:
            out["keywords"] = list(self.keywords)
        if self.skip_keywords:
            out["skip_keywords"] = list(self.skip_keywords)
        if self.min_price is not None:
            out["min_price"] = _plain(self.min_price)
        if self.max_price is not None:
            out["max_price"] = _plain(self.max_price)
        return out

    def _sides(self) -> str:
        return " and ".join(sorted(s.value for s in self.sides)) + "s"


def parse_filter(raw: Mapping[str, Any], where: str) -> SignalFilter:
    """The filter keys in `raw` (others are ignored: the caller checks them). Raises
    ValueError naming `where`."""
    symbols = frozenset(_symbol(s, where) for s in _list(raw, "symbols", where))
    skip = frozenset(_symbol(s, where) for s in _list(raw, "skip_symbols", where))
    sides = set()
    for s in _list(raw, "sides", where):
        side = _SIDES.get(s.lower())
        if side is None:
            raise ValueError(f"{where}: sides are buy and sell, not {s!r}")
        sides.add(side)
    keywords = tuple(dict.fromkeys(k.lower() for k in _list(raw, "keywords", where)))
    skip_keywords = tuple(dict.fromkeys(k.lower() for k in _list(raw, "skip_keywords", where)))
    low = _price(raw.get("min_price"), "min_price", where)
    high = _price(raw.get("max_price"), "max_price", where)
    if low is not None and high is not None and low > high:
        raise ValueError(f"{where}: min_price is above max_price")
    return SignalFilter(symbols, skip, frozenset(sides), keywords, skip_keywords, low, high)


def filter_from_form(form: Mapping[str, str]) -> SignalFilter:
    """The filter from the strategy page's form: comma separated lists, prices as typed."""

    def words(key: str) -> list[str]:
        return [w.strip() for w in re.split(r"[,\n]", form.get(key, "")) if w.strip()]

    sides = [s for s in ("buy", "sell") if form.get(f"side_{s}") == "1"]
    raw: dict[str, Any] = {
        "symbols": words("symbols"),
        "skip_symbols": words("skip_symbols"),
        "sides": [] if len(sides) == 2 else sides,
        "keywords": words("keywords"),
        "skip_keywords": words("skip_keywords"),
    }
    for key in ("min_price", "max_price"):
        text = form.get(key, "").strip().lstrip("$").replace(",", "")
        if text:
            raw[key] = text
    if not sides:
        raise ValueError("tick buys, sells or both")
    return parse_filter(raw, "the filter")


def _list(raw: Mapping[str, Any], key: str, where: str) -> list[str]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{where}: {key} must be a list of words")
    out = [v.strip() for v in value if v.strip()]
    if len(out) > MAX_WORDS:
        raise ValueError(f"{where}: {key} takes at most {MAX_WORDS}")
    if any(len(v) > 60 for v in out):
        raise ValueError(f"{where}: each of {key} is at most 60 characters")
    return out


_TICKER = re.compile(r"^[A-Z][A-Z0-9.\-/]{0,20}$")


def _symbol(text: str, where: str) -> str:
    symbol = text.strip().upper().lstrip("$")
    if not _TICKER.match(symbol):
        raise ValueError(f"{where}: {text!r} isn't a symbol")
    return symbol


def _price(value: Any, key: str, where: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{where}: {key} must be a number")
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{where}: {key} must be a number, not {value!r}") from None
    if not price.is_finite() or price < 0:
        raise ValueError(f"{where}: {key} must be 0 or more")
    return price


def _plain(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


def _underlying(signal: Signal) -> str:
    """The symbol a filter matches: an option's underlying, a stock's or coin's own."""
    option = signal.instrument.option
    return (option.underlying if option is not None else signal.instrument.symbol).upper()


def _mentions(text: str, word: str) -> bool:
    """A whole-word (or whole-phrase) match, so "call" doesn't match "recall"."""
    return re.search(rf"(?<![\w$]){re.escape(word)}(?!\w)", text) is not None
