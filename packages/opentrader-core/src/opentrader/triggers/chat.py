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


_NUM = r"\$?(\d+(?:\.\d+)?)"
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
SIDE = re.compile(r"\b(" + "|".join(_SIDES) + r")\b", re.I)
CASHTAG = re.compile(r"\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b")
BARE_TICKER = re.compile(r"\b([A-Z]{1,5}(?:\.[A-Z])?)\b")
# An option contract ("NVDA 220C", "NVDA 220 calls", "10/25 220P"): equities only for now.
OPTION = re.compile(r"\b\d+(?:\.\d+)?\s?(?:c|p|calls?|puts?)\b|\b\d{1,2}/\d{1,2}\b", re.I)
ENTRY = re.compile(
    r"(?:@|\bat\b|\bentry\b|\babove\b|\bbelow\b|\bnear\b|\bprice\b)\s*:?\s*" + _NUM, re.I
)
STOP = re.compile(r"\b(?:sl|stop\s*loss|stoploss|stop)\b\s*:?\s*(?:at\s*)?" + _NUM, re.I)
TARGETS = re.compile(
    r"\b(?:tp\d?|pt\d?|targets?|take\s*profit)\b\s*:?\s*(?:at\s*|@\s*|of\s*)?"
    r"(\$?\d+(?:\.\d+)?(?:\s*(?:/|,|and|\s)\s*\$?\d+(?:\.\d+)?)*)",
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
    if OPTION.search(text):
        return None
    symbols = {m.group(1).upper() for m in CASHTAG.finditer(text)}
    if not symbols:
        symbols = {m.group(1) for m in BARE_TICKER.finditer(text)} - NOT_TICKERS
    if len(symbols) != 1:
        return None
    try:
        # "stop loss at 220" is not an entry at 220
        entry = _first(ENTRY, STOP.sub(" ", TARGETS.sub(" ", text)))
        stop = _first(STOP, text)
        targets = _targets(text)
    except InvalidOperation:
        return None
    return ParsedCall(symbols.pop(), sides.pop(), entry, stop, targets)


def _first(pattern: re.Pattern[str], text: str) -> Decimal | None:
    m = pattern.search(text)
    return _price(m.group(1)) if m else None


def _targets(text: str) -> tuple[Decimal, ...]:
    m = TARGETS.search(text)
    if not m:
        return ()
    prices = [_price(n) for n in re.findall(r"\d+(?:\.\d+)?", m.group(1))]
    return tuple(p for p in prices if p is not None)[:MAX_TARGETS]


def _price(raw: str) -> Decimal | None:
    value = Decimal(raw)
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
