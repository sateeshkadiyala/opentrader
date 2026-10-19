"""Trade calls from chat groups (Discord channels, Telegram groups) turned into signals.

A chat connector's feed (a `SignalSource`) returns new `ChatMessage`s each time it is polled.
Only messages from the chats the user listed (and from the authors they listed, if any) are
read at all, and a message becomes a signal only when `parse_call` finds a clear call in it:
a side and a ticker, with any entry, stop and targets it gives. Everything else in the group
(chatter, memes, questions) is dropped without being stored or shown to the model.

The parser is plain pattern matching, not a model, so a message can't talk its way into being
read differently. The message text still travels with the signal as untrusted raw text, and
the agent decides whether the call is worth a trade; its orders wait in the inbox.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from ..core.models import ChatMessage, Instrument, Side, Signal

MAX_TARGETS = 5


@dataclass(frozen=True)
class ParsedCall:
    symbol: str
    side: Side
    entry: Decimal | None = None
    stop: Decimal | None = None
    targets: tuple[Decimal, ...] = field(default_factory=tuple)


# A price: 1,850 or 1850.50 or .50. Not part of a longer number, so "215" is never read as "21".
# 1,850 and 12,500 are thousands; 230,240 is two prices (a call's targets, say), since a
# six-figure share price is far rarer than a comma-separated list
_AMOUNT = (
    r"(?<![\d.])(?:\d{1,2}(?:,\d{3})+(?:\.\d+)?|\d{3}(?:,\d{3}){2,}(?:\.\d+)?"
    r"|\d+(?:\.\d+)?|\.\d+)(?!\.?\d)"
)
_UNIT = r"\s?(?:%|x\b)"  # "stop 2%", "target 2x": not prices
_NUM = r"\$?(" + _AMOUNT + r")(" + _UNIT + r")?"
# "215-217": a range, read as its low end for a buy and its high end for a sell
_RANGE = r"(?:\s*(?:-|–|\bto\b)\s*\$?(" + _AMOUNT + r")(?!" + _UNIT + r"))?"
# what may sit between a keyword and its price: "stop below 208", "target: at 230"
_LEAD = r"(?:\s*(?:(?:below|under|above|near|at|of)\b|[@:]))*\s*"
_SIDES = {
    "buy": Side.BUY,
    "buying": Side.BUY,
    "bought": Side.BUY,
    "long": Side.BUY,
    "sell": Side.SELL,
    "selling": Side.SELL,
    "sold": Side.SELL,
    "short": Side.SELL,
    "exit": Side.SELL,
}
_SIDE_WORDS = "|".join(_SIDES)
SIDE = re.compile(r"\b(" + _SIDE_WORDS + r")\b", re.I)
# "don't buy NVDA", "would not buy", "avoid buying": a call not to trade
NEGATED = re.compile(
    r"\b(?:not|don['’]?t|never|no\s+longer|wouldn['’]?t|won['’]?t|avoid(?:ing)?)[ \t]+"
    r"(?:[\w'’]+[ \t]+){0,2}?(?:" + _SIDE_WORDS + r")\b",
    re.I,
)
# "TP hit", "SL moved to breakeven", "stopped out": news about an old call, not a new one
UPDATE = re.compile(r"\b(?:hit|moved|break\s*even|stopped\s+out|closed)\b", re.I)
CASHTAG = re.compile(r"\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b")
BARE_TICKER = re.compile(r"\b([A-Z]{1,5}(?:\.[A-Z])?)\b")
# An option contract ("NVDA 220C", "NVDA 220 calls"): equities only for now. A date alone
# ("TP 23/25") is not one.
OPTION = re.compile(r"\b\d+(?:\.\d+)?\s?(?:c|p|calls?|puts?)\b", re.I)
ENTRY = re.compile(
    r"(?:@|\bat\b|\bentry\b|\babove\b|\bbelow\b|\bnear\b|\bprice\b)\s*:?\s*" + _NUM + _RANGE,
    re.I,
)
STOP = re.compile(r"\b(?:sl|stop\s*loss|stoploss|stop)\b" + _LEAD + _NUM, re.I)
_ITEM = r"\$?" + _AMOUNT + r"(?:" + _UNIT + r")?"
TARGETS = re.compile(
    r"\b(?:tp\d?|pt\d?|targets?|take\s*profit)\b"
    + _LEAD
    + r"("
    + _ITEM
    + r"(?:\s*(?:/|,|-|\band\b|\s)\s*"
    + _ITEM
    + r")*)",
    re.I,
)
# Upper-case words that are not tickers in a trade call.
NOT_TICKERS = frozenset(
    "A I AM PM AT TP PT SL SL1 TP1 TP2 TP3 BUY SELL LONG SHORT EXIT STOP ENTRY TARGET TARGETS "
    "NOW ALERT NEW UPDATE NFA DYOR USD ATH HOD LOD EOD OTC IPO CEO ETF RSI EMA SMA VWAP MACD "
    "ATM OTM ITM IV DD FYI IMO LOL OK ON IN UP THE AND OR FOR TO OF IS IT GO NO YES BE".split()
)


def parse_call(text: str) -> ParsedCall | None:
    """The trade call in a chat message, or None when there isn't a clear one."""
    if not text or len(text) > 2000:
        return None
    sides = {_SIDES[m.group(1).lower()] for m in SIDE.finditer(text)}
    if len(sides) != 1:  # no side, or "sell X, buy Y": not one clear call
        return None
    if OPTION.search(text) or NEGATED.search(text) or UPDATE.search(text):
        return None
    symbols = {m.group(1).upper() for m in CASHTAG.finditer(text)}
    if not symbols:
        symbols = {m.group(1) for m in BARE_TICKER.finditer(text)} - NOT_TICKERS
    if len(symbols) != 1:
        return None
    symbol, side = symbols.pop(), sides.pop()
    try:
        # "stop loss at 220" is not an entry at 220
        entry = _entry(STOP.sub(" ", TARGETS.sub(" ", text)), symbol, side)
        stop = _first(STOP, text)
        targets = _targets(text)
    except InvalidOperation:
        return None
    if entry is not None:
        # a stop or target on the wrong side of the entry is a misread, not a plan
        above = side is Side.BUY
        if stop is not None and (stop >= entry if above else stop <= entry):
            stop = None
        targets = tuple(t for t in targets if (t > entry if above else t < entry))
    return ParsedCall(symbol, side, entry, stop, targets)


def _entry(text: str, symbol: str, side: Side) -> Decimal | None:
    m = ENTRY.search(text)
    if not m:
        # right after the ticker: "BUY NVDA 215 SL 208", "BUY NVDA $215"
        after_ticker = re.compile(
            r"(?<![\w$])\$?" + re.escape(symbol) + r"\b\s*:?\s*" + _NUM + _RANGE + r"(?!\s*/\d)",
            re.I,
        )
        m = after_ticker.search(text)
    if not m or m.group(2):
        return None
    low = _price(m.group(1))
    if not m.group(3):
        return low
    high = _price(m.group(3))
    if low is None or high is None:
        return None
    return min(low, high) if side is Side.BUY else max(low, high)


def _first(pattern: re.Pattern[str], text: str) -> Decimal | None:
    m = pattern.search(text)
    return _price(m.group(1)) if m and not m.group(2) else None


def _targets(text: str) -> tuple[Decimal, ...]:
    prices = []
    for m in TARGETS.finditer(text):  # "TP1 230 TP2 240", or one target per line
        for item in re.finditer(r"\$?(" + _AMOUNT + r")(" + _UNIT + r")?", m.group(1)):
            price = None if item.group(2) else _price(item.group(1))
            if price is not None:
                prices.append(price)
    return tuple(prices[:MAX_TARGETS])


def _price(raw: str) -> Decimal | None:
    value = Decimal(raw.replace(",", ""))
    return value if value.is_finite() and value > 0 else None


def message_signal(message: ChatMessage, call: ParsedCall) -> Signal:
    return Signal(
        f"{message.source}:{message.chat_id}:{message.message_id}",
        f"{message.source}:{message.chat_title or message.chat_id}",
        Instrument(call.symbol),
        call.side,
        message.ts,
        call.entry,
        call.stop,
        call.targets,
        message.author,
        message.text,
    )
