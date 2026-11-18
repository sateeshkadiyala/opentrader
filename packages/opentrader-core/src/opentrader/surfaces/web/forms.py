"""Order tickets, exit and option forms, review cards and the option chain."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from html import escape
from typing import Any
from urllib.parse import quote

from ...core.crypto import QUANTITY_STEP, floor_quantity
from ...core.models import (
    AssetClass,
    Order,
    OrderIntent,
    OrderType,
    Position,
    Quote,
    Side,
    TimeInForce,
)
from ...core.options import (
    OptionQuote,
    describe_contract,
    is_option_symbol,
    multiplier,
    resolve_instrument,
    underlying_of,
)
from ...core.spreads import describe_intent, limit_words
from ...governance.live import is_live_ref
from ...governance.tools import option_intent, stock_intent
from ..chat import (
    Entry,
    order_card,
)
from ..trading import OptionsView
from .common import MAX_SHARES, REVIEW_FOR, Draft, Snapshot, _money, _price, _signed, _wrong_side
from .parts import _EXITS_ON, _REAL_MONEY, _back_field, _last, _table


def _ticket_body(e: Entry) -> str:
    return _card_body(e.card) if e.card else f"<pre>{escape(e.text)}</pre>"


def _card_body(c: dict[str, str]) -> str:
    """A ticket card's head, order, figures and checks (see `chat.order_card`)."""
    side = c["side"]
    facts = [
        ("Price", c.get("price")),
        ("Cost", c.get("est")),
        ("Net", c.get("net")),
        ("Max loss", c.get("max_loss")),
        ("Max gain", c.get("max_gain")),
        ("Stop", c.get("stop")),
        ("Target", c.get("target")),
        ("At risk", c.get("risk")),
        ("Reward", c.get("reward")),
    ]
    dl = "".join(f"<div><dt>{k}</dt><dd>{escape(v)}</dd></div>" for k, v in facts if v)
    pct = f" · {escape(c['risk_pct'])}" if c.get("risk_pct") else ""
    book = f" · {escape(c['playbook'])} playbook" if c.get("playbook") else ""
    why = f'<p class="why">{escape(c["why"])}</p>' if c.get("why") else ""
    symbol = escape(c["symbol"])
    link = escape(quote(c["link"])) if c.get("link") else symbol  # a spread: its stock
    legs = f'<p class="legs muted">Legs: {escape(c["legs"])}</p>' if c.get("legs") else ""
    return (
        f'<div class="head"><span>Order ticket · {escape(c["account"])}{book}</span>'
        f"<span>{escape(c['ticket'])}</span></div>"
        f'<div class="what"><span class="side-{side.lower()}">{escape(side)}</span> '
        f'{escape(c["qty"])} <a class="sym" href="/symbol?s={link}">{symbol}</a> '
        f'<span class="muted">{escape(c["how"])}</span></div>'
        f"{legs}<dl>{dl}</dl>{why}"
        f'<div class="muted" style="margin:0 0 10px">{escape(c["checks"])}{pct}</div>'
        f"{_review_line(c)}"
    )


_REVIEW_TONE = {"ok": "good", "concern": "warn", "reject": "bad", "unavailable": "bad"}


def _review_line(c: dict[str, str]) -> str:
    """The reviewer's verdict on a ticket card, colored by how worrying it is."""
    if not c.get("review"):
        return ""
    tone = _REVIEW_TONE.get(c["review"], "muted")
    return (
        f'<p class="reviewer {tone}" role="note"><strong>{escape(c["review"]).upper()}</strong> '
        f"{escape(c.get('review_text', ''))}</p>"
    )


def _shares(text: str | None, what: str = "Shares") -> Decimal | None:
    text = (text or "").strip()
    if not text:
        return None
    if not re.fullmatch(r"\d{1,7}", text) or not 0 < int(text) <= MAX_SHARES:
        raise ValueError(f"{what} is a whole number, such as 10, not {text!r}.")
    return Decimal(int(text))


def _coins(text: str | None) -> Decimal | None:
    """A crypto quantity: a fraction such as 0.015, to QUANTITY_STEP."""
    text = (text or "").strip()
    if not text:
        return None
    if not re.fullmatch(r"\d{1,9}(\.\d{1,12})?|\.\d{1,12}", text):
        raise ValueError(f"Coins is a number, such as 0.015, not {text!r}.")
    value = Decimal(text)
    if value <= 0 or value != floor_quantity(value):
        raise ValueError(f"Coins is more than 0, to {QUANTITY_STEP} at most, not {text}.")
    return value


def _order_form(symbol: str, account: str, form: dict[str, str]) -> tuple[OrderIntent, Any]:
    """The order ticket's fields as the intent `propose_order` would build, and the $ at
    risk to size it by (None: sized in shares or coins)."""
    asset = resolve_instrument(symbol).asset_class
    if asset not in _EXITS_ON:
        raise ValueError("The order ticket is for stocks and crypto pairs.")
    crypto = asset is AssetClass.CRYPTO
    side = form.get("side", "")
    if side not in ("buy", "sell"):
        raise ValueError("Pick buy or sell.")
    quantity = _coins(form.get("quantity")) if crypto else _shares(form.get("quantity"))
    risk = _price(form.get("risk"))
    if (quantity is None) == (risk is None):
        units = "coins" if crypto else "shares"
        raise ValueError(f"Give the number of {units} or the $ to risk at the stop, not both.")
    kind = form.get("order_type", "market")
    if kind not in ("market", "limit"):
        raise ValueError("The order type is market or limit.")
    limit = _price(form.get("limit_price"))
    if kind == "limit" and limit is None:
        raise ValueError("A limit order needs its limit price.")
    if kind == "market" and limit is not None:
        raise ValueError("A market order takes no limit price; pick Limit to use one.")
    stop, target = _price(form.get("stop_loss")), _price(form.get("take_profit"))
    if crypto and target:
        raise ValueError(
            "Crypto takes no target: there are no one-cancels-other orders for crypto, so a "
            "target and the stop would each hold the same coins. Sell at your target later "
            "with a limit order."
        )
    if side == "sell" and (stop or target):
        raise ValueError(
            "A stop-loss and target go with a buy. To protect shares you hold, use Add stop "
            "under Position."
        )
    if risk is not None and stop is None:
        raise ValueError("Sizing by $ at risk needs a stop-loss: the risk is down to the stop.")
    wrong = _wrong_side(Side(side), limit, stop, (target,) if target else ())
    if wrong:
        raise ValueError(wrong)
    tif = {"day": TimeInForce.DAY, "gtc": TimeInForce.GTC}.get(form.get("tif", "day"))
    if tif is None:
        raise ValueError("Time in force is day or good until cancelled.")
    note = " ".join(form.get("note", "").split())[:300]
    intent = stock_intent(
        account,
        symbol,
        side,
        quantity or Decimal(1),  # sized by the $ at risk in the preview
        kind,
        limit_price=limit,
        stop_loss=stop,
        take_profit=target,
        time_in_force=tif,
        rationale=f"Entered on the order ticket: {note}"
        if note
        else "Entered on the order ticket.",
        source="user",
    )
    return intent, risk


# a stop as the broker holds it: a crypto stop is a stop-limit sell
_STOPS = (OrderType.STOP, OrderType.STOP_LIMIT)


def _exit_orders(snap: Snapshot, symbol: str) -> list[Order]:
    """Open orders that sell shares or coins of a long `symbol` position: its stops (a
    crypto stop is a stop-limit) and targets."""
    return [
        o
        for o in snap.open_orders
        if o.intent.instrument.symbol == symbol
        and o.intent.side is Side.SELL
        and o.intent.order_type in (*_STOPS, OrderType.LIMIT)
    ]


def _exit_quantity(position: Position) -> Decimal:
    """What a new stop or target sells: the whole position, coins cut to QUANTITY_STEP."""
    if position.instrument.asset_class is AssetClass.CRYPTO:
        return floor_quantity(position.quantity)
    return position.quantity


def _remaining(o: Order) -> Decimal:
    return o.intent.quantity - o.filled_quantity


def _exit_form(
    symbol: str, account: str, form: dict[str, str], snap: Snapshot
) -> tuple[str, OrderIntent, tuple[Order, ...], str]:
    """A new stop or target for a long position, as the protective sell `propose_order`
    places (a GTC sell stop, or a GTC sell limit), and the exit orders it replaces.

    A broker holds each share for one open sell, except a bracket's two legs, which count
    once. So a new stop cancels the order it replaces, and also the position's other exit
    orders when they hold the shares it needs (such as its bracket's target)."""
    position = next(
        (p for p in snap.positions if p.instrument.symbol == symbol and p.quantity), None
    )
    if position is None:
        raise ValueError(f"You hold no {symbol} to protect.")
    if position.quantity < 0 or position.instrument.asset_class not in _EXITS_ON:
        raise ValueError(
            "Stops and targets here are for shares or coins you hold, not shorts or options."
        )
    what = form.get("what", "")
    if what not in ("stop", "target"):
        raise ValueError("Pick a stop or a target.")
    exits = _exit_orders(snap, symbol)
    old = None
    order_id = form.get("order", "")[:100]
    if order_id:
        old = next((o for o in exits if o.order_id == order_id), None)
        if old is None:
            raise ValueError("That exit order isn't open any more.")
    price = _price(form.get("price"))
    if price is None:
        raise ValueError(f"Give the new {what} price.")
    last = _last(position, snap.quotes.get(symbol))
    if what == "target" and last is not None and price <= last:
        raise ValueError(
            f"A target sells above the price ({last:,.2f}); at {price} it would sell at once."
        )
    quantity = _remaining(old) if old is not None else _exit_quantity(position)
    cancels = [old] if old is not None else []
    others = [o for o in exits if o is not old]
    held: dict[str, Decimal] = {}
    for o in others:  # a bracket's legs hold their shares once
        group = o.parent_id or o.order_id
        held[group] = max(held.get(group, Decimal(0)), _remaining(o))
    replaced = ""
    if others and quantity > position.quantity - sum(held.values(), Decimal(0)):
        if what == "target" and any(o.intent.order_type in _STOPS for o in others):
            # a target never takes the place of a stop: the downside stays covered
            raise ValueError(
                "The position's stop holds these shares, and a broker keeps each share for "
                "one exit order (a bracket's pair can't take a new member), so a new target "
                "would cancel the stop. The stop stays; change the stop instead, or close the "
                "position at your price with the order ticket."
            )
        cancels += others
        replaced = (
            "The broker holds each share for one exit order (a bracket's stop and target "
            "count once, but a new order can't join them), so the position's other exit "
            "orders go too."
        )
    note = " ".join(form.get("note", "").split())[:300]
    kind = "Changed" if old is not None else "Added"
    intent = stock_intent(
        account,
        symbol,
        "sell",
        quantity,
        "stop" if what == "stop" else "limit",
        stop_price=price if what == "stop" else None,
        limit_price=price if what == "target" else None,
        rationale=f"{kind} the {what} on the web UI" + (f": {note}" if note else "."),
        source="user",
    )
    title = f"{'Change the' if old is not None else 'Add a'} {what} · {symbol}"
    return title, intent, tuple(cancels), replaced


def _option_form(symbol: str, account: str, form: dict[str, str]) -> OrderIntent:
    """An option contract at a limit price, as `propose_option_order` builds it."""
    contract = form.get("contract", "").strip().upper()
    if not is_option_symbol(contract):
        raise ValueError("That isn't an option contract.")
    inst = resolve_instrument(contract)
    if underlying_of(inst) != symbol:
        raise ValueError(f"That contract isn't on {symbol}.")
    side = form.get("side", "")
    if side not in ("buy", "sell"):
        raise ValueError("Pick buy or sell.")
    contracts = _shares(form.get("contracts"), "Contracts")
    if contracts is None:
        raise ValueError("Give the number of contracts.")
    limit = _price(form.get("limit_price"))
    if limit is None:
        raise ValueError("An option order needs a limit price, near the middle of bid and ask.")
    note = " ".join(form.get("note", "").split())[:300]
    return option_intent(
        account,
        contract,
        side,
        contracts,
        limit,
        rationale=f"Entered on the option ticket: {note}"
        if note
        else "Entered on the option ticket.",
        source="user",
    )


def _order_brief(o: Order) -> str:
    """An open order in a few words: "sell 4 ABC stop 9"."""
    i = o.intent
    how = (
        f"stop {i.stop_price} limit {i.limit_price}"
        if i.stop_price is not None and i.limit_price is not None
        else f"stop {i.stop_price}"
        if i.stop_price is not None
        else limit_words(i)
        if i.limit_price is not None
        else "market"
    )
    return f"{i.side.value} {_remaining(o).normalize():f} {describe_intent(i)} {how}"


def _review_card(token: str, d: Draft, back: str, now: datetime | None = None) -> str:
    """The confirm step: the full ticket (price, cost, $ at risk, % of equity, R:R), every
    risk check, what it cancels first, and Approve (with the Real money box for a live
    account) or, when the checks block it, only Discard. `back`: the page it shows on, where
    Approve and Discard return; on the inbox it also says when it expires (from `now`) and
    links to the symbol's page."""
    p = d.preview
    inbox = back == "/signals"
    keep = f'<input type="hidden" name="review" value="{escape(token)}">{_back_field(back)}'
    discard = (
        f'<form method="post" action="/trade/discard" class="inline">{keep}'
        "<button>Discard</button></form>"
    )
    if p.ticket is None:
        return (
            '<div class="card review confirm" id="review" role="alert"><p><strong>'
            f"{escape(d.title)}: not ready.</strong> {escape(p.error or '')}</p>"
            '<p class="muted">Nothing was sent. Change it below and review it again.</p>'
            f'<div class="acts">{discard}</div></div>'
        )
    t = p.ticket
    i = t.intent
    live = t.mode != "paper" or is_live_ref(i.account_ref)
    card = order_card(
        i,
        "not sent yet",
        "live" if live else t.mode,
        est_price=t.est_price,
        est_notional=t.est_notional,
        checks=len(t.report.checks),
        equity=p.equity,
        review=t.review,
    )
    if i.order_type in _STOPS and i.stop_price is not None and t.ref_price is not None:
        # a protective stop: what the shares lose from here if it fills (a stop-limit at
        # worst at its limit)
        worst = i.limit_price if i.order_type is OrderType.STOP_LIMIT else i.stop_price
        assert worst is not None
        loss = max(t.ref_price - worst, Decimal(0)) * i.quantity
        card["risk"] = _money(loss)
        if p.equity:
            card["risk_pct"] = f"{loss / p.equity:.2%} of equity"
    elif t.stop_exit is not None and t.est_price is not None and t.stop_exit != i.stop_loss:
        # a crypto buy's stop-loss is a stop-limit: measured to its limit, as the checks do
        loss = max(t.est_price - t.stop_exit, Decimal(0)) * i.quantity
        card["risk"] = _money(loss)
        if p.equity:
            card["risk_pct"] = f"{loss / p.equity:.2%} of equity"
    failures = t.report.failures
    if failures:
        card["checks"] = f"Blocked: {len(failures)} of {len(t.report.checks)} risk checks failed"
    rows = "".join(
        f'<li class="{"good" if c.passed else "bad"}">{"✓" if c.passed else "✗"} '
        f"{escape(c.name.replace('_', ' '))}{': ' + escape(c.detail) if c.detail else ''}</li>"
        for c in t.report.checks
    )
    checks = (
        f'<details class="checks"{" open" if failures else ""}><summary>Risk checks '
        f"({len(t.report.checks)})</summary><ul>{rows}</ul></details>"
    )
    cancels = ""
    if d.cancels:
        items = "".join(
            f"<li>{escape(_order_brief(o))} ({escape(o.order_id)})</li>" for o in d.cancels
        )
        cancels = (
            '<div class="replace"><p><strong>Approving cancels first:</strong></p>'
            f'<ul>{items}</ul><p class="muted">{escape(d.replaced)} The old order is '
            "cancelled only after the new one passes every check again, right before it is "
            "sent. If the broker then refuses the new one, you'll be told the position is "
            "unprotected.</p></div>"
        )
    note = f'<p class="muted">{escape(p.note)}</p>' if p.note else ""
    crypto_stop = i.order_type is OrderType.STOP_LIMIT and i.limit_price is not None
    if i.instrument.asset_class is AssetClass.CRYPTO and (crypto_stop or t.stop_exit):
        stop, limit = (i.stop_price, i.limit_price) if crypto_stop else (i.stop_loss, t.stop_exit)
        when = "" if crypto_stop else " It is placed once the buy fills, with no second approval."
        note += (
            f'<p class="warn">The stop is a stop-limit sell (crypto takes no plain stops): '
            f"when the price falls to {stop}, a sell limit at {limit} is placed. In a fast drop "
            f"past {limit} it may not fill, and the coins stay unsold.{when}</p>"
        )
    banner = f'<div class="live">LIVE: real money in {escape(i.account_ref)}</div>' if live else ""
    if failures:
        change = "on its page" if inbox else "below"
        lead = f"The risk checks block this order, so it can't be placed. Change it {change}."
        approve = ""
    elif t.review is not None and t.review.blocks:
        change = "on its page" if inbox else "below"
        lead = (
            "The reviewer rejects this order and the reviewer is in block mode, so it can't "
            f"be placed. Change it {change}."
        )
        approve = ""
    else:
        lead = (
            "Nothing is sent until you approve. Approving runs every check again on fresh "
            "prices, and refuses if the price moved more than 2%."
        )
        approve = (
            f'<form method="post" action="/trade/confirm" class="inline">{keep}'
            f"{_REAL_MONEY if live else ''}"
            f'<button class="primary">{"Approve: real money" if live else "Approve"}</button>'
            "</form>"
        )
    blocked = bool(failures) or (t.review is not None and t.review.blocks)
    cls = "card review confirm" if live or blocked else "card review"
    where = ' id="review"'
    if inbox:
        where = ""
        left = REVIEW_FOR - ((now or datetime.now(UTC)) - d.created)
        minutes = max(int(-(-left.total_seconds() // 60)), 1)
        page = f"/symbol?s={quote(d.symbol)}&review={quote(token)}#review"
        note += (
            f'<p class="muted from">From the order ticket · expires in {minutes} min · '
            f'<a href="{escape(page)}">Open it on the {escape(d.symbol)} page</a></p>'
        )
    return (
        f'<div class="{cls}"{where} role="region" aria-label="Review the order">'
        f"<p><strong>{escape(d.title)}.</strong> {lead}</p>{banner}"
        f'<div class="tk">{_card_body(card)}</div>{note}{checks}{cancels}'
        f'<div class="acts">{approve}{discard}</div></div>'
    )


def _chosen(typed: dict[str, str], name: str, value: str, default: str) -> str:
    return " selected" if typed.get(name, default) == value else ""


def _trade_form(symbol: str, typed: dict[str, str], crypto_pct: Decimal | None = None) -> str:
    """The order ticket: buy or sell, shares or $ at risk, market or limit, a stop-loss and
    a target for a buy, time in force. It goes to a review, never straight to the broker.
    With `crypto_pct` it is a crypto pair's: coins in fractions, a stop-loss placed as a
    stop-limit that far below it, no target, always good until cancelled."""

    def v(name: str) -> str:
        return escape(typed.get(name, ""))

    def opt(name: str, value: str, label: str, default: str) -> str:
        return f'<option value="{value}"{_chosen(typed, name, value, default)}>{label}</option>'

    def field(label: str, name: str, mode: str, hint: str = "") -> str:
        placeholder = f' placeholder="{hint}"' if hint else ""
        return (
            f'<label>{label} <input name="{name}" inputmode="{mode}"{placeholder} '
            f'value="{v(name)}"></label>'
        )

    side = opt("side", "buy", "Buy", "buy") + opt("side", "sell", "Sell", "buy")
    kind = opt("order_type", "market", "Market", "market") + opt(
        "order_type", "limit", "Limit", "market"
    )
    tif = opt("tif", "day", "Day", "day") + opt("tif", "gtc", "Good until cancelled", "day")
    note = (
        '<label class="wide">Note <input name="note" maxlength="300" '
        f'placeholder="Why, for the journal" value="{v("note")}"></label>'
    )
    if crypto_pct is not None:
        fields = "".join(
            [
                f'<label>Side <select name="side">{side}</select></label>',
                field("Coins", "quantity", "decimal", "0.01"),
                field("Or $ at risk", "risk", "decimal", "200"),
                f'<label>Order type <select name="order_type">{kind}</select></label>',
                field("Limit price", "limit_price", "decimal"),
                field("Stop-loss", "stop_loss", "decimal"),
                note,
            ]
        )
        return f"""
<h2 id="trade">Trade {symbol}</h2>
<form method="post" action="/trade/preview" class="card tradeform">
  <input type="hidden" name="kind" value="order">
  <input type="hidden" name="page" value="{symbol}">
  <div class="grid">{fields}</div>
  <p class="muted">Give coins (fractions such as 0.015), or the dollars you'd lose at the
  stop-loss and the ticket sizes the buy, never past your risk limits. Crypto orders are good
  until cancelled. A buy's stop-loss is placed once it fills, as a stop-limit sell with its
  limit {crypto_pct}% below the stop: in a fast drop past that limit it may not fill, and the
  coins stay unsold. Crypto takes no target here; sell at your target later with a limit order.
  Review shows the ticket and every risk check; nothing is sent until you approve it.</p>
  <button class="primary">Review order</button>
</form>"""
    fields = "".join(
        [
            f'<label>Side <select name="side">{side}</select></label>',
            field("Shares", "quantity", "numeric", "10"),
            field("Or $ at risk", "risk", "decimal", "200"),
            f'<label>Order type <select name="order_type">{kind}</select></label>',
            field("Limit price", "limit_price", "decimal"),
            field("Stop-loss", "stop_loss", "decimal"),
            field("Target", "take_profit", "decimal"),
            f'<label>Time in force <select name="tif">{tif}</select></label>',
            note,
        ]
    )
    return f"""
<h2 id="trade">Trade {symbol}</h2>
<form method="post" action="/trade/preview" class="card tradeform">
  <input type="hidden" name="kind" value="order">
  <input type="hidden" name="page" value="{symbol}">
  <div class="grid">{fields}</div>
  <p class="muted">Give shares, or the dollars you'd lose at the stop-loss and the ticket sizes
  the buy, never past your risk limits. A buy's stop-loss and target are placed once it fills
  and are good until cancelled. Review shows the ticket and every risk check; nothing is sent
  until you approve it.</p>
  <button class="primary">Review order</button>
</form>"""


def _exit_card(
    symbol: str,
    what: str,
    old: Order | None,
    quantity: Decimal,
    typed: dict[str, str],
    crypto_pct: Decimal | None = None,
) -> str:
    """Add or change a long position's stop or target: one price, then a review. With
    `crypto_pct`, for coins: a stop is a stop-limit sell with its limit that far below."""
    now = ""
    if old is not None:
        at = old.intent.stop_price if what == "stop" else old.intent.limit_price
        now = f" It replaces the {what} at {at} ({escape(old.order_id)})."
    units = "coins" if crypto_pct is not None else "shares"
    if what == "stop" and crypto_pct is not None:
        how = (
            f"A stop-limit sell for {quantity.normalize():f} coins (crypto takes no plain "
            f"stops): once the price falls to the stop, a sell limit {crypto_pct}% below it is "
            "placed. In a fast drop past that limit it may not fill, and the coins stay "
            "unsold. Good until cancelled."
        )
    elif what == "stop":
        how = (
            f"A sell stop for {quantity.normalize():f} shares: once the price falls to it, they "
            "sell at market. Good until cancelled."
        )
    else:
        how = (
            f"A sell limit for {quantity.normalize():f} {units} at this price or better. Good "
            "until cancelled. A limit far from the price can be blocked by the price check "
            "(price_band_pct in risk limits)."
        )
    order = escape(old.order_id) if old is not None else ""
    title = f"{'Change the' if old is not None else 'Add a'} {what}"
    price, note = escape(typed.get("price", "")), escape(typed.get("note", ""))
    return f"""
<div class="card exitform" id="exit"><p><strong>{title}</strong>. {how}{now}</p>
<form method="post" action="/trade/preview" class="grid">
  <input type="hidden" name="kind" value="exit">
  <input type="hidden" name="page" value="{symbol}">
  <input type="hidden" name="what" value="{what}">
  <input type="hidden" name="order" value="{order}">
  <label>New {what} price <input name="price" inputmode="decimal" required value="{price}"></label>
  <label>Note <input name="note" maxlength="300" value="{note}"></label>
  <button class="primary">Review</button>
</form>
<p class="muted"><a href="/symbol?s={symbol}">Leave it as it is</a></p></div>"""


def _changeable(snap: Snapshot) -> dict[str, str]:
    """Exit orders of long stock and crypto positions, by order id: "stop" or "target"."""
    longs = {
        p.instrument.symbol
        for p in snap.positions
        if p.quantity > 0 and p.instrument.asset_class in _EXITS_ON
    }
    out = {}
    for o in snap.open_orders:
        if o.intent.instrument.symbol in longs and o.intent.side is Side.SELL:
            if o.intent.order_type in _STOPS:
                out[o.order_id] = "stop"
            elif o.intent.order_type is OrderType.LIMIT:
                out[o.order_id] = "target"
    return out


def _cents(value: Decimal | None) -> str:
    return "-" if value is None else f"{value:,.2f}"


def _mid(q: Quote | OptionQuote | None) -> Decimal | None:
    if q is None:
        return None
    if q.bid and q.ask and q.ask >= q.bid:
        return ((q.bid + q.ask) / 2).quantize(Decimal("0.01"))
    return q.last


def _option_ticket(symbol: str, typed: dict[str, str], roll: bool) -> str:
    contract = typed.get("contract", "")
    side = typed.get("side", "buy")
    name = escape(describe_contract(resolve_instrument(contract)))
    word = {"buy": "Buy", "sell": "Sell"}.get(side, "Buy")
    roll_note = (
        "<p><strong>A roll is two tickets here.</strong> This one closes the contract you "
        "hold; once it fills, open the new one from the chain below with its own ticket. "
        "Each is checked and approved on its own, so if only the first fills you hold "
        "neither.</p>"
        if roll
        else ""
    )

    def v(name: str) -> str:
        return escape(typed.get(name, ""))

    return f"""
<div class="card optform" id="optticket">{roll_note}<p><strong>{word} {name}</strong>: a day limit
order. Prices are per share; a contract is 100 shares. Options always wait for your approval,
and writing one needs the shares (a covered call) or the cash (a cash-secured put).</p>
<form method="post" action="/trade/preview" class="grid">
  <input type="hidden" name="kind" value="option">
  <input type="hidden" name="page" value="{symbol}">
  <input type="hidden" name="contract" value="{escape(contract)}">
  <input type="hidden" name="side" value="{escape(side)}">
  <input type="hidden" name="roll" value="{"1" if roll else ""}">
  <label>Contracts <input name="contracts" inputmode="numeric" required
    value="{v("contracts")}"></label>
  <label>Limit price <input name="limit_price" inputmode="decimal" required
    value="{v("limit_price")}"></label>
  <label>Note <input name="note" maxlength="300" value="{v("note")}"></label>
  <button class="primary">Review</button>
</form>
<p class="muted"><a href="/symbol?s={symbol}#options">Never mind</a></p></div>"""


def _held_options(symbol: str, held: Sequence[Position], quotes: dict[str, Quote]) -> str:
    rows = []
    for p in held:
        occ = p.instrument.symbol
        q = quotes.get(occ)
        mid = _mid(q)
        pnl = ""
        if mid is not None:
            gain = (mid - p.avg_price) * p.quantity * multiplier(p.instrument)
            pnl = _signed(gain, colored=True)
        link = f"/symbol?s={quote(symbol)}&amp;opt={quote(occ)}"
        rows.append(
            [
                escape(describe_contract(p.instrument)),
                f"{p.quantity.normalize():f}",
                f"{p.avg_price:,.2f}",
                _cents(q.bid if q else None),
                _cents(q.ask if q else None),
                _cents(mid),
                pnl,
                f'<a class="btn" href="{link}&amp;act=close#optticket">Close</a> '
                f'<a class="btn" href="{link}&amp;act=roll#optticket">Roll</a>',
            ]
        )
    head = ["Contract", "Contracts", "Average", "Bid", "Ask", "Mid", "P&L", ""]
    return _table(head, rows, num=(1, 2, 3, 4, 5, 6))


def _chain(symbol: str, view: OptionsView) -> str:
    parts = []
    spot = f" The stock is at {view.spot:,.2f}." if view.spot is not None else ""
    parts.append(
        f'<p class="muted">The nearest expiries, strikes around the price. Prices per share.'
        f"{spot}</p>"
    )

    def cells(q: OptionQuote | None) -> list[str]:
        if q is None:
            return ["", "", "", ""]
        link = f"/symbol?s={quote(symbol)}&amp;opt={quote(q.instrument.symbol)}"
        acts = (
            f'<a class="btn" href="{link}&amp;act=buy#optticket">Buy</a> '
            f'<a class="btn" href="{link}&amp;act=sell#optticket">Sell</a>'
        )
        return [_cents(q.bid), _cents(q.ask), _cents(_mid(q)), acts]

    for expiry, rows in view.expiries:
        table = _table(
            [
                "Call bid",
                "Call ask",
                "Call mid",
                "Calls",
                "Strike",
                "Put bid",
                "Put ask",
                "Put mid",
                "Puts",
            ],
            [
                [*cells(r.call), f"<strong>{r.strike.normalize():f}</strong>", *cells(r.put)]
                for r in rows
            ],
            num=(0, 1, 2, 4, 5, 6, 7),
        )
        parts.append(f"<h3>Expires {expiry:%b %d, %Y}</h3>{table}")
    return '<div class="chain">' + "".join(parts) + "</div>"
