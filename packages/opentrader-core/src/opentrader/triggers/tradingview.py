"""TradingView alerts in, as signals: a small local web server TradingView posts to.

Each alert gets its own name and secret (`opentrader alerts add`), and belongs to the strategy
it was added in: its signals go to that strategy's ideas, through the one webhook that
`opentrader run --webhook` (main's process) listens on. An alert of an archived strategy is
refused. TradingView sends the alert
message, a JSON body the user pastes into the alert, to the webhook; the server checks the
secret, turns the body into a `Signal` and drops it in the signal queue, where `opentrader
run` picks it up. Nothing here places or approves an order: a signal can only start a run,
and the run's tickets wait in the inbox.

Only a hash of each secret is kept, in the journal with the rest of the alert's history, so
the secret is shown once when the alert is added. A body is accepted only for a known, live
alert with the right secret, only for the alert's symbols if it has any, and its free text is
kept as the signal's untrusted raw text. The secret never reaches the signal or the model.
The ticker may be a stock, a US dollar crypto pair (BTCUSD, BTC/USD) or an option contract
(its OCC symbol, or TradingView's AAPL261120C190.0); `webhook_symbol` says which forms.

```json
{"alert": "nvda-breakout", "secret": "...", "ticker": "{{ticker}}", "action": "buy",
 "price": "{{close}}", "stop": "176", "target": "195", "time": "{{timenow}}",
 "message": "breakout over the 20-day high"}
```
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ..core.crypto import crypto_pair
from ..core.models import OptionRight, Side, Signal
from ..core.options import is_option_symbol, occ_symbol, parse_occ, resolve_instrument
from ..core.paths import MAIN, strategy_names
from ..journal import Journal
from .chat import COINS
from .signals import SignalQueue

WEBHOOK_PATH = "/tradingview"
MAX_BODY = 16 * 1024  # an alert message is a few hundred bytes
MAX_PER_MINUTE = 60  # per alert; TradingView itself caps alerts well below this
MAX_CONNECTIONS = 16  # requests handled at once; more are answered 503
TIMEOUT = 10  # seconds a client may take to send its request
MAX_PRICE = Decimal(1_000_000)
PRICE = re.compile(r"^-?([0-9]+(\.[0-9]*)?|\.[0-9]+)$")  # plain decimals, no 1_000 or 1e9
NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
SYMBOL = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")  # a stock ticker
SIDES = {"buy": Side.BUY, "long": Side.BUY, "sell": Side.SELL, "short": Side.SELL}
# TradingView prefixes the exchange ("NASDAQ:NVDA") in some placeholders; keep the ticker.
EXCHANGE_PREFIX = re.compile(r"^([A-Z_]+):")
# Exchanges whose tickers are crypto pairs run together: BINANCE:BTCUSDT, COINBASE:SOLUSD.
CRYPTO_EXCHANGES = frozenset(
    "BINANCE BINANCEUS COINBASE KRAKEN BITSTAMP GEMINI BYBIT OKX BITFINEX KUCOIN BITGET MEXC "
    "CRYPTO CRYPTOCAP".split()
)
# TradingView's own name for an option contract: AAPL261120C190.0 (the strike in dollars)
TV_OPTION = re.compile(r"^([A-Z]{1,6})(\d{2})(\d{2})(\d{2})([CP])(\d{1,5}(?:\.\d{1,3})?)$")
PAIR = re.compile(r"^([A-Z][A-Z0-9]{1,9})[/-]([A-Z]{3,4})$")
# Quotes a pair may be in. Only US dollar pairs are traded, so the rest are refused, never
# read as dollars: a USDT price is not a dollar price, and the broker trades BTC/USD.
QUOTES = ("USDT", "USDC", "BUSD", "DAI", "USD", "EUR", "GBP", "BTC", "ETH")


class AlertError(ValueError):
    """Why a webhook body was refused; the status is the HTTP status to answer with."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Alert:
    name: str
    created_at: datetime
    symbols: frozenset[str] = frozenset()  # empty allows any symbol
    note: str = ""
    strategy: str = MAIN  # the strategy it was added in, whose ideas it feeds


class Alerts:
    """The user's TradingView alerts, kept in the journal."""

    def __init__(self, journal: Journal) -> None:
        self.journal = journal

    def add(self, name: str, symbols: frozenset[str] = frozenset(), note: str = "") -> str:
        """Create an alert and return its secret, which is not stored and can't be shown again."""
        if not NAME.match(name):
            raise ValueError(
                "alert names are lowercase letters, digits and dashes, up to 40 characters"
            )
        if name in self._live():
            raise ValueError(f"alert {name} already exists; revoke it first to get a new secret")
        try:
            symbols = frozenset(webhook_symbol(s) for s in symbols)
        except AlertError as exc:
            raise ValueError(str(exc)) from None
        secret = secrets.token_urlsafe(24)
        self.journal.record(
            "tv_alert_added",
            {"name": name, "secret_hash": _hash(secret), "symbols": sorted(symbols), "note": note},
        )
        return secret

    def revoke(self, name: str) -> bool:
        if name not in self._live():
            return False
        self.journal.record("tv_alert_revoked", {"name": name})
        return True

    def active(self) -> list[Alert]:
        return [alert for alert, _ in self._live().values()]

    def get(self, name: str) -> Alert | None:
        found = self._live().get(name)
        return found[0] if found is not None else None

    def verify(self, name: str, secret: str) -> Alert | None:
        found = self._live().get(name)
        if found is None:
            _hash(secret)  # same work either way, so a wrong name takes as long as a wrong secret
            return None
        alert, digest = found
        return alert if hmac.compare_digest(digest, _hash(secret)) else None

    def _live(self) -> dict[str, tuple[Alert, str]]:
        live: dict[str, tuple[Alert, str]] = {}
        added = self.journal.events(kind="tv_alert_added")
        revoked = self.journal.events(kind="tv_alert_revoked")
        for e in sorted([*added, *revoked], key=lambda e: e.id):  # in the order they happened
            p = e.payload
            if e.kind == "tv_alert_revoked":
                live.pop(p["name"], None)
                continue
            alert = Alert(
                p["name"],
                e.ts,
                frozenset(p.get("symbols") or ()),
                p.get("note", ""),
                e.strategy or MAIN,
            )
            live[p["name"]] = (alert, p["secret_hash"])
        return live


def _hash(secret: str) -> str:
    # surrogatepass: a JSON body can carry a lone surrogate ("\ud800") that utf-8 refuses
    return hashlib.sha256(secret.encode("utf-8", "surrogatepass")).hexdigest()


def parse_alert(body: bytes, alerts: Alerts, now: datetime) -> Signal:
    """Turn a webhook body into a signal, or raise AlertError saying why not."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):  # bad JSON, bad utf-8, huge ints, deep nesting
        raise AlertError("the alert message must be JSON; see `opentrader alerts add`") from None
    if not isinstance(data, dict):
        raise AlertError("the alert message must be a JSON object")
    name, secret = data.get("alert"), data.get("secret")
    if not isinstance(name, str) or not isinstance(secret, str):
        raise AlertError("the alert message needs alert and secret", 401)
    alert = alerts.verify(name, secret)
    if alert is None:
        raise AlertError("unknown alert or wrong secret", 401)
    ticker = webhook_symbol(str(data.get("ticker") or data.get("symbol") or ""))
    if alert.symbols and ticker not in alert.symbols:
        raise AlertError(f"alert {name} is only for {', '.join(sorted(alert.symbols))}")
    action = str(data.get("action") or "").strip().lower()
    if action and action not in SIDES:
        raise AlertError("action must be buy, sell, long or short")
    side = SIDES.get(action)
    entry = _price(data, "price", "entry")
    stop = _price(data, "stop", "stop_loss")
    targets = _targets(data)
    message = data.get("message")
    raw = message if isinstance(message, str) else ""
    sent = str(data.get("time") or "")
    if sent:
        key = f"{name}|{sent}|{ticker}|{action}|{entry}|{stop}"
        signal_id = "tv-" + hashlib.sha256(key.encode()).hexdigest()[:12]
    else:  # no time to tell a retry from a new alert, so every post counts
        signal_id = "tv-" + secrets.token_hex(6)
    return Signal(
        signal_id,
        f"tradingview:{name}",
        resolve_instrument(ticker),
        side,
        now,
        entry,
        stop,
        targets,
        None,
        raw,
    )


def webhook_symbol(raw: str) -> str:
    """The symbol a TradingView ticker names, as signals spell it: NVDA, an OCC option symbol
    (AAPL261120C00190000, also from TradingView's AAPL261120C190.0) or a crypto pair
    (BTC/USD, from BTCUSD, BTC-USD or COINBASE:BTCUSD). Raises AlertError for anything
    else, and for a pair quoted in anything but dollars (BINANCE:BTCUSDT)."""
    text = raw.strip().upper()[:40]
    m = EXCHANGE_PREFIX.match(text)
    exchange = m.group(1) if m else ""
    ticker = text[m.end() :] if m else text
    if is_option_symbol(ticker):
        try:
            parse_occ(ticker)
        except ValueError as exc:
            raise AlertError(str(exc)) from None
        return ticker
    if m := TV_OPTION.match(ticker):
        root, yy, mm, dd, right, strike = m.groups()
        try:
            expiry = date(2000 + int(yy), int(mm), int(dd))
            kind = OptionRight.CALL if right == "C" else OptionRight.PUT
            return occ_symbol(root, expiry, kind, Decimal(strike))
        except (ValueError, InvalidOperation):
            raise AlertError(f"not a valid option contract: {ticker[:21]!r}") from None
    if m := PAIR.match(ticker):
        base, quote = m.groups()
        if quote in QUOTES:
            return _usd_pair(base, quote, ticker)
    crypto = exchange in CRYPTO_EXCHANGES
    for quote in QUOTES:
        base = ticker.removesuffix(quote)
        if base != ticker and 2 <= len(base) <= 10 and (crypto or base in COINS):
            return _usd_pair(base, quote, ticker)
    if crypto:
        raise AlertError(f"not a US dollar crypto pair: {ticker[:20]!r}")
    if not SYMBOL.match(ticker):
        raise AlertError(f"not a ticker: {ticker[:20]!r}")
    return ticker


def _usd_pair(base: str, quote: str, ticker: str) -> str:
    if quote != "USD":
        raise AlertError(
            f"{ticker[:20]} is quoted in {quote}; only US dollar pairs are traded, so send "
            f"the {base}USD chart's alerts (or the ticker {base}/USD)"
        )
    if not base.isalnum() or not base[0].isalpha():
        raise AlertError(f"not a crypto pair: {ticker[:20]!r}")
    return crypto_pair(f"{base}/USD")


def _price(data: dict[str, Any], *keys: str) -> Decimal | None:
    for key in keys:
        value = data.get(key)
        if value in (None, ""):
            continue
        return _positive(value, key)
    return None


def _targets(data: dict[str, Any]) -> tuple[Decimal, ...]:
    raw = data.get("targets") or data.get("target")
    if raw in (None, ""):
        return ()
    values = raw if isinstance(raw, list) else [raw]
    if len(values) > 5:
        raise AlertError("at most five targets")
    return tuple(_positive(v, "target") for v in values)


def _positive(value: Any, key: str) -> Decimal:
    if isinstance(value, bool):
        raise AlertError(f"{key} must be a price")
    text = str(value).strip()
    if not PRICE.match(text):
        raise AlertError(f"{key} must be a price, not {text[:20]!r}")
    try:
        number = Decimal(text)
    except InvalidOperation:
        raise AlertError(f"{key} must be a price, not {text[:20]!r}") from None
    if not number.is_finite() or number <= 0:
        raise AlertError(f"{key} must be above zero")
    if number > MAX_PRICE:
        raise AlertError(f"{key} is too large to be a price")
    return number


class RateLimit:
    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_minute = per_minute
        self._clock = clock
        self._hits: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            now = self._clock()
            while self._hits and now - self._hits[0] > 60:
                self._hits.popleft()
            if len(self._hits) >= self.per_minute:
                return False
            self._hits.append(now)
            return True


def _drain(request: Any, wait: float = 1.0) -> None:
    """Read the rest of a request we are about to turn away, so the reply reaches the
    client (Windows aborts a connection closed with unread data). It runs on the accept
    thread, so `wait` bounds the whole read: a client sending a byte at a time cannot hold
    the webhook up past it."""
    deadline = time.monotonic() + wait

    def recv(size: int) -> bytes:
        left = deadline - time.monotonic()
        if left <= 0:
            return b""
        request.settimeout(left)
        piece: bytes = request.recv(size)
        return piece

    data = b""
    limit = MAX_BODY + 8192
    while b"\r\n\r\n" not in data and len(data) < limit:
        piece = recv(limit - len(data))
        if not piece:
            return
        data += piece
    head, _, rest = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length" and value.strip().isdigit():
            length = min(int(value.strip()), MAX_BODY)
    left = length - len(rest)
    while left > 0:
        piece = recv(min(left, 65536))
        if not piece:
            return
        left -= len(piece)


class _Server(ThreadingHTTPServer):
    """A threading server that handles at most `slots` requests at once."""

    def __init__(self, address: tuple[str, int], handler: Any, slots: int) -> None:
        self.slots = threading.BoundedSemaphore(slots)
        super().__init__(address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            body = json.dumps({"ok": False, "detail": "busy, try again"}).encode()
            head = (
                "HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            )
            try:
                # read the request first: closing with it unread resets the connection, and
                # the client sees a broken pipe instead of the 503
                _drain(request)
                request.settimeout(0.5)
                request.sendall(head.encode() + body)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class WebhookServer:
    """Listens for TradingView alerts and queues them as signals, on a background thread."""

    def __init__(
        self,
        journal_path: str | Path,
        host: str = "127.0.0.1",
        port: int = 8765,
        *,
        on_signal: Callable[[Signal, bool], None] | None = None,
        on_refused: Callable[[str], None] | None = None,
        per_minute: int = MAX_PER_MINUTE,
        max_connections: int = MAX_CONNECTIONS,
    ) -> None:
        self.journal_path = str(journal_path)
        self.on_signal = on_signal
        self.on_refused = on_refused
        self.per_minute = per_minute
        self._limits: dict[str, RateLimit] = {}  # per alert, counting only verified posts
        self.refused_limit = RateLimit(per_minute)  # refused posts, so junk can't flood the log
        self._lock = threading.Lock()  # one journal connection, used by one request at a time
        self._journal: Journal | None = None
        self.httpd = _Server((host, port), self._handler(), max_connections)
        self._thread: threading.Thread | None = None

    @property
    def address(self) -> tuple[str, int]:
        host, port = self.httpd.server_address[:2]
        return str(host), int(port)

    def start(self) -> None:
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def receive(self, body: bytes) -> tuple[int, str]:
        """Handle one webhook body; returns the HTTP status and a short reason."""
        with self._lock:
            if self._journal is None:
                # sqlite connections stay on the thread that made them unless told otherwise
                self._journal = Journal(self.journal_path, check_same_thread=False)
            journal = self._journal
            try:
                signal = parse_alert(body, Alerts(journal), datetime.now(UTC))
            except AlertError as exc:
                if not self.refused_limit.allow():
                    return 429, "too many refused alerts this minute"
                if self.on_refused:
                    self.on_refused(str(exc))
                return exc.status, str(exc)
            limit = self._limits.setdefault(signal.source, RateLimit(self.per_minute))
            if not limit.allow():
                return 429, "too many alerts this minute"
            alert = Alerts(journal).get(signal.source.partition(":")[2])
            owner = alert.strategy if alert is not None else MAIN
            if owner not in strategy_names():
                if self.on_refused:
                    self.on_refused(f"alert for the archived strategy {owner}")
                return 410, f"strategy {owner} is archived; add the alert in another"
            fresh = SignalQueue(journal.view(owner)).submit(signal)
        if self.on_signal:
            self.on_signal(signal, fresh)
        return 200, "queued" if fresh else "already received"

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            timeout = TIMEOUT  # a slow client can't hold a thread forever

            def do_POST(self) -> None:  # noqa: N802 (the http.server API)
                if self.path.split("?")[0] != WEBHOOK_PATH:
                    return self._answer(404, "not found")
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return self._answer(400, "bad length")
                if length <= 0 or length > MAX_BODY:
                    return self._answer(413, "the alert message is empty or too long")
                raw = self.rfile.read(length)
                try:
                    status, reason = server.receive(raw)
                except Exception as exc:  # answer, and say so, rather than drop the connection
                    busy = isinstance(exc, sqlite3.OperationalError)  # such as a locked journal
                    status, reason = (503, "busy, try again") if busy else (500, "internal error")
                    if server.on_refused:
                        server.on_refused(f"{reason} ({type(exc).__name__})")
                self._answer(status, reason)

            def do_GET(self) -> None:  # noqa: N802
                self._answer(405, "TradingView posts alerts here")

            def _answer(self, status: int, reason: str) -> None:
                body = json.dumps({"ok": status == 200, "detail": reason}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass  # the run's own output says what arrived

        return Handler


def message_template(name: str, secret: str, side: str = "buy") -> str:
    """The alert message to paste into TradingView, with its placeholders filled in there."""
    return json.dumps(
        {
            "alert": name,
            "secret": secret,
            "ticker": "{{ticker}}",
            "action": side,
            "price": "{{close}}",
            "stop": "",
            "target": "",
            "time": "{{timenow}}",
            "message": "",
        }
    )
