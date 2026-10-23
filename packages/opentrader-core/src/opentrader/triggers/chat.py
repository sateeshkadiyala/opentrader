"""Trade calls from chat groups (Discord channels, Telegram groups) turned into signals.

A chat connector's feed (a `SignalSource`) returns new `ChatMessage`s each time it is polled.
Only messages from the chats the user listed (and from the authors they listed, if any) are
read at all, and a message becomes a signal only when `parse_call` finds a clear call in it:
a side and one instrument, with any entry, stop and targets it gives. Everything else in the
group (chatter, memes, questions) is dropped without being stored or shown to the model.

The instrument is a stock ticker ($NVDA, NVDA), an option contract ("AAPL 190C 11/20", read
into its OCC symbol, with the premium as the entry) or a crypto pair (BTC/USD, SOL-USD,
BTCUSD). A bare coin ticker ($BTC, ETH) is read as the coin only in a source marked
`crypto = true`, and skipped elsewhere: BTC and ETH are stock tickers too, and a guess
either way would be the wrong trade. An option with no readable expiry is skipped rather
than guessed at, as is a pair quoted in anything but dollars (BTC/USDT): only US dollar
pairs are traded.

The parser is plain pattern matching, not a model, so a message can't talk its way into being
read differently. The message text still travels with the signal as untrusted raw text, and
the agent decides whether the call is worth a trade; its orders wait in the inbox.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from ..core.models import ChatMessage, OptionRight, Side, Signal
from ..core.options import is_option_symbol, occ_symbol, resolve_instrument
from ..governance.calendar import MARKET_TZ

MAX_TARGETS = 5
MAX_EXPIRY = timedelta(days=3 * 366)  # listed options (LEAPS included) run under 3 years
# A date without a year that passed this recently is a stale or mistyped call, not next year's
STALE_EXPIRY = timedelta(days=90)


@dataclass(frozen=True)
class ParsedCall:
    symbol: str  # a ticker, an OCC option symbol, or a crypto pair such as BTC/USD
    side: Side | None  # None only for an option contract posted without a side
    entry: Decimal | None = None  # for an option, the premium per share
    stop: Decimal | None = None
    targets: tuple[Decimal, ...] = field(default_factory=tuple)


def _amount(grouped: str) -> str:
    """A price: 1,850 or 1850.50 or .50, with `grouped` the comma-grouped forms taken. Not
    part of a longer number, so "215" is never read as "21"."""
    return r"(?<![\d.])(?:" + grouped + r"|\d+(?:\.\d+)?|\.\d+)(?!\.?\d)"


# 1,850 and 12,500 are thousands; 230,240 is two prices (a call's targets, say), since a
# six-figure share price is far rarer than a comma-separated list
_AMOUNT = _amount(r"\d{1,2}(?:,\d{3})+(?:\.\d+)?|\d{3}(?:,\d{3}){2,}(?:\.\d+)?")
# a coin's price is often six figures (105,000), so in a crypto call any grouping is one price
_CRYPTO_AMOUNT = _amount(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?")
# "stop 2%", "target 2x": not prices. Nor is "105k": thousands, never read as 105 (a limit
# 1,000 times off would sell at once)
_UNIT = r"\s?(?:%|(?i:[xk])\b)"
# what may sit between a keyword and its price: "stop below 208", "target: at 230"
_LEAD = r"(?:\s*(?:(?:below|under|above|near|at|of)\b|[@:]))*\s*"


@dataclass(frozen=True)
class _Prices:
    """The patterns that read a call's entry, stop and targets, for one way of writing
    amounts."""

    amount: str
    num: str
    range: str
    entry: re.Pattern[str]
    stop: re.Pattern[str]
    targets: re.Pattern[str]


def _prices(amount: str) -> _Prices:
    num = r"\$?(" + amount + r")(" + _UNIT + r")?"
    # "215-217": a range, read as its low end for a buy and its high end for a sell
    span = r"(?:\s*(?:-|–|\bto\b)\s*\$?(" + amount + r")(?!" + _UNIT + r"))?"
    item = r"\$?" + amount + r"(?:" + _UNIT + r")?"
    return _Prices(
        amount,
        num,
        span,
        re.compile(
            r"(?:@|\bat\b|\bentry\b|\babove\b|\bbelow\b|\bnear\b|\bprice\b)\s*:?\s*" + num + span,
            re.I,
        ),
        re.compile(r"\b(?:sl|stop\s*loss|stoploss|stop)\b" + _LEAD + num, re.I),
        re.compile(
            r"\b(?:tp\d?|pt\d?|targets?|take\s*profit)\b"
            + _LEAD
            + r"("
            + item
            + r"(?:\s*(?:/|,|-|\band\b|\s)\s*"
            + item
            + r")*)",
            re.I,
        ),
    )


STOCK_PRICES = _prices(_AMOUNT)
CRYPTO_PRICES = _prices(_CRYPTO_AMOUNT)
ENTRY, STOP, TARGETS = STOCK_PRICES.entry, STOCK_PRICES.stop, STOCK_PRICES.targets
_SIDES = {
    "buy": Side.BUY,
    "buying": Side.BUY,
    "bought": Side.BUY,
    "long": Side.BUY,
    "bto": Side.BUY,  # buy to open (BTC, buy to close, is left out: it reads as bitcoin)
    "sell": Side.SELL,
    "selling": Side.SELL,
    "sold": Side.SELL,
    "short": Side.SELL,
    "exit": Side.SELL,
    "sto": Side.SELL,  # sell to open: writing an option
    "stc": Side.SELL,  # sell to close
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
# Anything that looks like an option ("NVDA 220C", "NVDA 220 calls"); a date alone ("TP
# 23/25") is not one. A message with one is read as one option contract or skipped, never as
# a call on the stock.
OPTION = re.compile(r"\b\d+(?:\.\d+)?\s?(?:c|p|calls?|puts?)\b", re.I)
# One option contract: the underlying, then the strike with C or P and the expiry in either
# order: "AAPL 190C 11/20", "$spy 450p 12/19/26", "AAPL 11/20 190 calls", "TSLA Jan 17 200P".
# Each part is a bounded run of characters with single gaps, so a match can't backtrack far.
_ROOT = r"(?<![\w$/.])(?P<cash>\$)?(?P<root>[A-Za-z]{1,6})(?![\w/.])"
_STRIKE = r"(?P<strike>\d{1,5}(?:\.\d{1,3})?)\s?(?P<right>(?i:calls?|puts?|c|p))(?!\w)"
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_EXPIRY = (
    r"(?:(?i:exp(?:iry|iring|ires)?)\.?:?\s?)?"
    r"(?:(?P<m>\d{1,2})/(?P<d>\d{1,2})(?:/(?P<y>\d{4}|\d{2}))?"
    r"|(?P<mon>(?i:" + "|".join(_MONTHS) + r"))(?i:[a-z]{0,6})\.?\s(?P<md>\d{1,2})"
    r"(?i:st|nd|rd|th)?(?:,?\s(?P<my>20\d\d))?)"
    r"(?![\d/])"
)
CONTRACTS = (
    re.compile(_ROOT + r"\s+" + _STRIKE + r"\s+" + _EXPIRY),
    re.compile(_ROOT + r"\s+" + _EXPIRY + r"\s+" + _STRIKE),
)
# A crypto pair written out: BTC/USD, SOL-USD, $eth/usd. Other quotes (BTC/USDT, ETH/BTC)
# are pairs too, but not ones that are traded, so their messages are skipped.
PAIR = re.compile(
    r"(?<![\w$/.-])\$?([A-Za-z][A-Za-z0-9]{1,9})[/-]"
    r"(?i:(usdt|usdc|usd|busd|dai|eur|gbp|btc|eth))(?![\w/-])"
)
# Coins named by ticker alone ($BTC, in a source marked crypto) or run into their quote
# (BTCUSD). Kept short on purpose: each is also a word or a stock ticker somewhere, so a
# bare one is skipped in a source not marked crypto.
COINS = frozenset("BTC ETH SOL XRP DOGE ADA AVAX LTC LINK DOT BCH SHIB XLM UNI AAVE PEPE".split())
JOINED_PAIR = re.compile(r"(?<![\w$])\$?(" + "|".join(sorted(COINS)) + r")(USDT|USDC|USD)\b")
PLACEHOLDER = "QQINSTRUMENTQQ"  # stands in for a contract or pair when reading prices
# Upper-case words that are not tickers in a trade call.
NOT_TICKERS = frozenset(
    "A I AM PM AT TP PT SL SL1 TP1 TP2 TP3 BUY SELL LONG SHORT EXIT STOP ENTRY TARGET TARGETS "
    "NOW ALERT NEW UPDATE NFA DYOR USD ATH HOD LOD EOD OTC IPO CEO ETF RSI EMA SMA VWAP MACD "
    "ATM OTM ITM IV DD FYI IMO LOL OK ON IN UP THE AND OR FOR TO OF IS IT GO NO YES BE "
    "BTO STO STC EXP DTE CALL CALLS PUT PUTS".split()
)


def parse_call(
    text: str, now: datetime | None = None, *, crypto: bool = False
) -> ParsedCall | None:
    """The trade call in a chat message, or None when there isn't a clear one.

    `now` is when the message was sent: an option expiry written without a year is the next
    such day on or after it, in New York. With `crypto` (a source the user marked as a crypto
    group) a bare coin ticker such as $BTC or ETH is read as its US dollar pair."""
    if not text or len(text) > 2000:
        return None
    sides = {_SIDES[m.group(1).lower()] for m in SIDE.finditer(text)}
    if len(sides) > 1:  # "sell X, buy Y": not one clear call
        return None
    if NEGATED.search(text) or UPDATE.search(text):
        return None
    side = sides.pop() if sides else None
    if OPTION.search(text):
        return _option_call(text, side, now or datetime.now(UTC))
    if side is None:
        return None
    pairs = [*PAIR.finditer(text), *JOINED_PAIR.finditer(text)]
    if pairs:
        return _pair_call(text, side, pairs)
    symbol = _ticker(text)
    if symbol is None:
        return None
    if symbol in COINS:
        if not crypto:
            return None  # $ETH: the coin or the stock? Skipped rather than guessed
        return _priced(text, f"{symbol}/USD", side, symbol, CRYPTO_PRICES)
    return _priced(text, symbol, side, symbol, STOCK_PRICES)


def _ticker(text: str, found: str | None = None) -> str | None:
    """The one ticker the text names, or None for none or several. `found` is the ticker of
    a contract or pair already taken out of the text, which may be named again."""
    symbols = {m.group(1).upper() for m in CASHTAG.finditer(text)}
    if not symbols:
        symbols = {m.group(1) for m in BARE_TICKER.finditer(text)} - NOT_TICKERS
    if found:
        symbols.add(found)
    return symbols.pop() if len(symbols) == 1 else None


def _option_call(text: str, side: Side | None, now: datetime) -> ParsedCall | None:
    """The one option contract in the text, with its expiry, or None. Several contracts (a
    spread), or one with no expiry, are skipped: a guessed expiry would be another trade."""
    if len(OPTION.findall(text)) != 1:
        return None
    found = {m.span(): m for pattern in CONTRACTS for m in pattern.finditer(text)}
    if len(found) != 1:
        return None
    [m] = found.values()
    root = m.group("root")
    if not m.group("cash") and not root.isupper():  # a bare ticker is written in capitals
        return None
    root = root.upper()
    if root in NOT_TICKERS or root.lower() in _SIDES:
        return None
    if side is None and "?" in text:  # "anyone in SPY 450p 12/19?": a question, not a call
        return None
    expiry = _expiry(m, now.astimezone(MARKET_TZ).date())
    if expiry is None:
        return None
    right = OptionRight.CALL if m.group("right")[0] in "cC" else OptionRight.PUT
    try:
        symbol = occ_symbol(root, expiry, right, Decimal(m.group("strike")))
    except (ValueError, InvalidOperation):
        return None
    if not is_option_symbol(symbol):
        return None
    rest = f"{text[: m.start()]} {PLACEHOLDER} {text[m.end() :]}"
    if _ticker(rest.replace(PLACEHOLDER, " "), root) != root:
        return None  # another ticker in the message: not one clear call
    return _priced(rest, symbol, side, PLACEHOLDER, STOCK_PRICES)


def _expiry(m: re.Match[str], today: date) -> date | None:
    """The contract's expiry, if it is today or later and within MAX_EXPIRY. Without a year
    it is the next such month and day, unless that day passed within STALE_EXPIRY: a call
    for 10/22 posted on 10/23 is for an expired contract, not next year's."""
    if m.group("mon"):
        month = _MONTHS.index(m.group("mon").lower()) + 1
        day, year = int(m.group("md")), m.group("my")
    else:
        month, day, year = int(m.group("m")), int(m.group("d")), m.group("y")
    if year:
        years = [int(year) + (2000 if len(year) == 2 else 0)]
    else:
        years = list(range(today.year, today.year + 5))  # five, for a February 29
    for y in years:
        try:
            when = date(y, month, day)
        except ValueError:  # 2/30, 13/1, or February 29 in a year without one
            continue
        if not year and timedelta(0) < today - when <= STALE_EXPIRY:
            return None
        if when >= today:
            return when if when - today <= MAX_EXPIRY else None
    return None


def _pair_call(text: str, side: Side, pairs: list[re.Match[str]]) -> ParsedCall | None:
    bases = {m.group(1).upper() for m in pairs}
    if len(bases) != 1 or any(m.group(2).upper() != "USD" for m in pairs):
        return None  # two coins, or a pair quoted in USDT or another coin: not traded here
    base = bases.pop()
    if base in NOT_TICKERS:
        return None
    rest = text
    for m in sorted(pairs, key=lambda m: m.start(), reverse=True):
        rest = f"{rest[: m.start()]} {PLACEHOLDER} {rest[m.end() :]}"
    if _ticker(rest.replace(PLACEHOLDER, " "), base) != base:
        return None  # another ticker in the message: not one clear call
    return _priced(rest, f"{base}/USD", side, PLACEHOLDER, CRYPTO_PRICES)


def _priced(
    text: str, symbol: str, side: Side | None, token: str, prices: _Prices
) -> ParsedCall | None:
    """The call on `symbol` with the entry, stop and targets the text gives. `token` is the
    instrument as written in the text, for an entry right after it."""
    direction = side or Side.BUY  # an option with no side is read as opening a long
    try:
        # "stop loss at 220" is not an entry at 220
        unplanned = prices.stop.sub(" ", prices.targets.sub(" ", text))
        entry = _entry(unplanned, token, direction, prices)
        stop = _first(prices.stop, text)
        targets = _targets(text, prices)
    except InvalidOperation:
        return None
    if entry is not None:
        # a stop or target on the wrong side of the entry is a misread, not a plan
        above = direction is Side.BUY
        if stop is not None and (stop >= entry if above else stop <= entry):
            stop = None
        targets = tuple(t for t in targets if (t > entry if above else t < entry))
    return ParsedCall(symbol, side, entry, stop, targets)


def _entry(text: str, symbol: str, side: Side, prices: _Prices) -> Decimal | None:
    m = prices.entry.search(text)
    if not m:
        # right after the ticker: "BUY NVDA 215 SL 208", "BUY NVDA $215"
        after_ticker = re.compile(
            r"(?<![\w$])\$?"
            + re.escape(symbol)
            + r"\b\s*:?\s*"
            + prices.num
            + prices.range
            + r"(?!\s*/\d)",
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


def _targets(text: str, prices: _Prices = STOCK_PRICES) -> tuple[Decimal, ...]:
    found = []
    for m in prices.targets.finditer(text):  # "TP1 230 TP2 240", or one target per line
        for item in re.finditer(r"\$?(" + prices.amount + r")(" + _UNIT + r")?", m.group(1)):
            price = None if item.group(2) else _price(item.group(1))
            if price is not None:
                found.append(price)
    return tuple(found[:MAX_TARGETS])


def _price(raw: str) -> Decimal | None:
    value = Decimal(raw.replace(",", ""))
    return value if value.is_finite() and value > 0 else None


def message_signal(message: ChatMessage, call: ParsedCall) -> Signal:
    return Signal(
        f"{message.source}:{message.chat_id}:{message.message_id}",
        f"{message.source}:{message.chat_title or message.chat_id}",
        resolve_instrument(call.symbol),
        call.side,
        message.ts,
        call.entry,
        call.stop,
        call.targets,
        message.author,
        message.text,
    )
