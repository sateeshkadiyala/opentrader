# Risk limits and approvals

## Risk limits

Every proposal runs all of these checks: kill switch, account mode (paper unless live is
enabled), instrument allow and block lists, market hours, a quote and a limit-price band,
quote age, the bid/ask spread, the loss at the stop-loss, per-order size, buying power, position size as a share
of equity, number of open positions, orders per day, daily loss, and duplicate orders. The
model has no way to change them. Edit `~/.opentrader/risk.toml` to set your own; anything left out keeps its default:

```toml
max_order_notional = 10000      # dollars per order
max_position_pct = 25           # of equity, after the order
max_open_positions = 10
max_orders_per_day = 20
max_daily_loss_pct = 3          # of start-of-day equity; blocks new buys, sells still allowed
price_band_pct = 5              # how far a limit price may sit from the latest quote
check_quote_age = true          # while the market is open, refuse quotes at least as old as the next line
max_quote_age_minutes = 15
max_spread_pct = 2              # refuse a market order when the bid/ask spread is wider (% of mid)
market_gap_pct = 5              # while closed, check a market buy this far above the quote
max_risk_per_trade_pct = 2      # of equity, lost if a buy's stop-loss is hit
require_stop_loss = false       # true refuses buys without a stop-loss (the swing playbook sets it)
market_hours_only = false       # NYSE regular session, with its holidays and 1 p.m. early closes
market_closed_dates = []        # one-off closures the calendar can't predict, like 2027-01-09
symbols = []                    # allow list; empty allows any symbol
blocked_symbols = []
```

The quote-age check only applies during the regular session, since quotes are old by nature
when the market is closed. Yahoo Finance quotes can lag, so if orders get blocked for old
quotes, use Alpaca's data (`--data alpaca`) rather than turning the check off.

A market order buys at the ask and sells at the bid. One into a spread wider than
`max_spread_pct` is refused: use a limit order. A stock market order placed while the
regular session is closed waits for the open, after a night's or a weekend's news, so a
market buy is checked as if the price were `market_gap_pct` higher (order value, position
size, risk at the stop, buying power), and the agent's sizing tool, the ticket and standing
rules use the same price; market buys already waiting for the open count at it too. Its
stop-loss and take-profit must still sit either side of the price now. Limit orders, sells
and crypto aren't cushioned. A playbook can raise the cushion but not
lower it.

Some limits have hard caps that no setting can go past: `max_order_notional` $1,000,000,
`max_position_pct` 100, `max_open_positions` 100, `max_orders_per_day` 500,
`max_daily_loss_pct` 50, `price_band_pct` 20, `max_quote_age_minutes` 240 and
`max_risk_per_trade_pct` 25, `max_options_pct` 100, `option_price_band_pct` 50 and
`max_crypto_pct` 100, `max_spread_pct` 50. `opentrader risk` shows the limits in force, the hard caps and the next
market holidays.

## The reviewer

A second model can read every order ticket before you're asked to approve it, and give a
short verdict: **ok**, **concern** or **reject**, with one to three reasons. It's off until
you turn it on in `~/.opentrader/risk.toml`:

```toml
[reviewer]
model = "anthropic:claude-haiku-4-5"   # any aisuite provider:model, like --model
mode = "advise"                        # or "block"
timeout_seconds = 0                    # 0: 60 seconds, or 180 for an ollama: model
```

A local model on a laptop can take a minute or two per ticket. If its reviews come back
"unavailable", raise `timeout_seconds` (up to 600) or pick a smaller or hosted model; `opentrader
doctor` shows how long one answer takes.

It runs once every risk check has passed, on every path an order takes: the chat, signals and
scheduled jobs, `inbox approve`, Telegram taps, the web UI's order ticket, Close and Change
stop. It reads the ticket, the risk checks, the quote, the account's balances, open positions,
the playbook, the signal behind the order (if any) and the symbol's last few journal events.
It has no tools, and never sees the account's name or number. Signal text, the proposing
model's rationale and journal entries reach it fenced off as untrusted data.

It can only make things stricter. It never approves anything:

- A **reject**, or no verdict at all (an error, a reply it can't read, or no answer in
  time, which counts as "unavailable", never as ok), keeps a standing rule from approving
  the ticket: you're asked instead. `inbox approve --yes` won't approve it either.
- In **advise** mode the verdict is shown on the ticket and you can approve regardless.
- In **block** mode a reject blocks the order like a failed risk check, with its reasons.
  "Unavailable" still lets you approve it by hand.
- Live orders are reviewed too; every live safeguard stays as it is.

The verdict shows on the terminal's ticket, the web UI's review card, inbox and chat cards,
the Telegram approval message and `opentrader inbox`, and is journaled as `ticket_reviewed`
(verdict, reasons, model and how long it took). The web review card shows it before you click
Approve, and Approve uses that same verdict rather than asking again; so does approving an
inbox ticket within 15 minutes of its review. `opentrader report` and the web Results page
say how many tickets it flagged and how the flagged trades that were placed anyway went.
`opentrader doctor` checks the reviewer model answers (skipped with `--skip-model`).

`--reviewer MODEL` on `chat`, `run` and `ui` uses another model for that session; the mode
always comes from risk.toml. A playbook can turn the reviewer on or switch it to block, never
off. In the web UI's Settings, turning it off or from block to advise counts as loosening and
needs the ticked confirm. Backtests don't use it.

## Standing approval rules

If typing `y` for every small paper order gets old, add a rule that approves them for you:

```shell
opentrader rules add --max-notional 500                 # any paper order up to $500
opentrader rules add --max-notional 2000 --symbol AAPL,MSFT --side buy --per-day 3 --days 7
opentrader rules                                        # what is active
opentrader rules revoke r-1a2b3c                        # back to asking
```

A rule is asked only after every risk check has passed, in place of the prompt, so it can
never let through an order the checks block. The ticket is still printed, with the rule that
approved it. Rules cover paper accounts only and at most $25,000 per order, whatever they
say. With the [reviewer](#the-reviewer) on, a ticket it rejects or couldn't check is never
approved by a rule. They are kept in the journal, so every rule added or revoked stays on record, and the
agent has no way to add one.
