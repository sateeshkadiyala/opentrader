# opentrader

An open-source agent harness for traders: one AI assistant that works across your brokers,
market data, signal sources and charting tools, with a risk engine and approval gate between
the model and your money.

Status: early development. Paper trading by default: the built-in simulator, an
[Alpaca](https://alpaca.markets) paper account or an Interactive Brokers paper account. Live
trading is off until you turn it on for one account ([Live trading](#live-trading)).

## Try it

```shell
uv tool install opentrader          # or: pipx install opentrader (every connector included)
export ANTHROPIC_API_KEY=...        # or OPENAI_API_KEY with --model openai:<model>
opentrader chat                     # default model: anthropic:claude-sonnet-5-5
```

New here? `uv run opentrader setup` walks you through it: it finds Ollama on your computer
or an API key (or saves one you paste to the OS keychain), checks the model, the paper
account and a quote, and saves your pick to `~/.opentrader/settings.toml` so every command
uses it. Variables you set in the environment still win.

From a clone of this repository, `uv sync` installs the same, and every command below runs
as `uv run opentrader ...`.

Before trading, `uv run opentrader doctor` checks each piece with one real call: the risk
file, the keychain, the journal, the broker account, a quote (and how old it is) and the
model, including whether it calls tools. It exits 1 if anything fails. Add `--skip-model` to
save the model call, or the same `--model`, `--broker` and `--data` you give `chat`.

To run a local model with [Ollama](https://ollama.com) instead, with no API key, pick one that
supports tool calling:

```shell
ollama pull qwen3:8b
uv run opentrader chat --model ollama:qwen3:8b    # OLLAMA_API_URL if Ollama runs elsewhere
```

The agent reads quotes and price history, checks a simulated paper account (starting with
$100,000), sizes positions and computes reward-to-risk. It can also propose orders: each
proposal runs the risk checks first, and if they pass you get a ticket to approve:

```text
  Order ticket t-2c0d420a2f (paper account paper:main)
    BUY 40 AAPL market, about $9,260.00 at 231.5
    Protected by: stop-loss 226 (loses about $220.00), take-profit 245; good until canceled
    Why: Holding above 230 support
    Risk checks: all 14 passed
  Place this order? [y/N]
```

Nothing is placed without your yes, unless a standing rule you added covers it (see below). A
blocked proposal goes back to the agent with the reason, so it can adjust or stop.

Give the agent a stop and a target ("buy 40 AAPL, stop 226, target 245") and the buy goes in
as a bracket: once it fills, the broker holds a sell stop at 226 and a sell limit at 245, and
when one fills the other is canceled. Both stay until canceled, so the position is protected
after you close the chat. The agent can also put a sell stop under shares you already hold.
The paper simulator and Alpaca both support this.

| Option | Default | What it does |
| --- | --- | --- |
| `--model` / `OPENTRADER_MODEL` | the playbook's model, else `anthropic:claude-sonnet-5-5` | Any [aisuite](https://github.com/andrewyng/aisuite) `provider:model` string |
| `--playbook` / `OPENTRADER_PLAYBOOK` | none | A desk persona with its own skills and tighter limits, such as `swing` |
| `--broker` / `OPENTRADER_BROKER` | `paper` | `paper` (the built-in simulator) or `alpaca:paper` |
| `--data` / `OPENTRADER_DATA` | the broker's data, else `yfinance` | Market data connector: `yfinance` (delayed, personal use), `csv` or `alpaca` |
| `--data-dir` | | Folder of `<SYMBOL>.csv` files (`date,open,high,low,close,volume`) for `--data csv` |
| `--paper-state` | `~/.opentrader/paper.json` | Where the paper account is kept; `""` keeps it in memory |
| `--risk` / `OPENTRADER_RISK` | `~/.opentrader/risk.toml` | Risk limits; defaults apply when the file is missing |
| `--journal` / `OPENTRADER_JOURNAL` | `~/.opentrader/journal.db` | The SQLite journal; `""` keeps it in memory |
| `--token-budget` / `OPENTRADER_TOKEN_BUDGET` | 2,000,000 | Ends the chat once the model has used this many tokens; `0` for no limit |
| `--reviewer` | `[reviewer] model` in risk.toml | A second model that reads each ticket first (see [The reviewer](#the-reviewer)); also on `run` and `ui` |

`OPENTRADER_HOME` moves the whole `~/.opentrader` folder.

Long chats stay in bounds: once the conversation passes about 50,000 tokens, the oldest
exchanges are dropped (the journal keeps everything). Providers that do not report token use,
such as some local models, are not counted against the budget. Every model call is also
recorded in the journal, and usage.toml can cap a month's use (see
[Model usage and monthly caps](#model-usage-and-monthly-caps)).

## Alpaca paper trading

Create a paper account at [alpaca.markets](https://alpaca.markets), generate paper API keys,
and save them to your OS keychain (macOS Keychain, Windows Credential Manager or the Linux
Secret Service):

```shell
uv run opentrader connect alpaca:paper           # asks for the keys, checks them, saves them
uv run opentrader chat --broker alpaca:paper     # quotes and bars come from Alpaca too
```

`connect` makes one call to Alpaca first and saves nothing if the keys are refused. The secret
is typed without echo. Instead of the keychain you can export `APCA_API_KEY_ID` and
`APCA_API_SECRET_KEY`; environment variables win over the keychain. Credentials are passed to
the connector only; the model never sees them. For a live account, see
[Live trading](#live-trading).

### Connect with Alpaca (no keys to copy)

Where whoever runs opentrader has registered an Alpaca OAuth app, you can sign in at Alpaca
instead of pasting keys: **Settings → Connectors → Connect with Alpaca** in the web UI, or

```shell
uv run opentrader connect alpaca:paper --oauth           # prints Alpaca's sign-in link
uv run opentrader connect alpaca:paper --oauth --paste   # no browser here: paste where it lands
```

You allow access on Alpaca's page and it sends the browser back to opentrader: to the UI's own
address (`https://<your public URL>/settings/connectors/callback` on a server,
`http://127.0.0.1:<port>/settings/connectors/callback` locally), or for the CLI to
`http://127.0.0.1:8701/callback` (`--oauth-port` changes it). Each sign-in has a one-time
`state` that must come back with it, within 10 minutes. The token is checked with one call
and saved where keys are (the OS keychain or the encrypted secrets file), replacing that
account's saved keys; the agent, the journal and error messages never see it. Calls then go
with `Authorization: Bearer`. Alpaca's tokens don't expire; if Alpaca stops accepting one (you
removed the app at Alpaca, say), calls fail with "reconnect Alpaca". `opentrader disconnect
alpaca:paper` (or Disconnect on the page) deletes it; to revoke it at Alpaca too, remove the
app from your Alpaca account's connected apps. An account signed in this way uses the
sign-in even when `APCA_API_KEY_ID` is set; connecting it with keys again replaces it.

Paper is the default: opentrader always asks Alpaca for the paper account (`env=paper`) unless
the ref is live, and a live ref (`alpaca:live`) can sign in only after `opentrader live
enable alpaca:live` is already on for it, which means connecting it with keys first. Every
live rule below still applies.

**For the operator.** Register an OAuth app with Alpaca (see Alpaca's
[OAuth guide](https://docs.alpaca.markets/docs/using-oauth2-and-trading-api)) with each
redirect URI users will come back to: the hosted UI's
`https://<public URL>/settings/connectors/callback`, and `http://127.0.0.1:8701/callback` for
the CLI (plus `http://127.0.0.1:8700/settings/connectors/callback` for a local UI). Then give
opentrader the client id and secret once, as `OPENTRADER_ALPACA_OAUTH_CLIENT_ID` and
`OPENTRADER_ALPACA_OAUTH_CLIENT_SECRET`, or saved with `opentrader connect alpaca --oauth-app`
(asked for without echo, kept in the keychain or the secrets file). opentrader asks for the
`trading` and `data` scopes, not `account:write`.

## Live trading

Live trading is off for every account until you turn it on for one. With Alpaca:

```shell
uv run opentrader connect alpaca:live            # your live API keys, kept apart from paper
uv run opentrader live enable alpaca:live        # shows the account, asks you to type its number
uv run opentrader chat --broker alpaca:live
uv run opentrader live                           # accounts live trading is on for
uv run opentrader live disable alpaca:live       # blocks its orders again
```

A broker ref whose account is `live` (or starts with `live-`, such as `alpaca:live-ira`) opens
the broker's real-money account. Until `live enable`, every order there is blocked. After it:

- **Caps of its own.** Each order is at most $1,000 and the account places at most 5 a day,
  on top of everything in `risk.toml`. Set them with `--max-order` (up to $25,000) and
  `--max-orders-per-day` (up to 50). The agent sizes trades to them.
- **Only that account.** The account number the broker reported is saved. If the same ref
  later signs in to a different account, its orders are blocked.
- **Every order asks you.** In the terminal you type `live`; in the web UI you tick Real
  money (and on your own server also type a fresh two-factor code). Standing rules never approve a live order, unattended runs only queue them, a
  Telegram tap can't place one, and `inbox approve --yes` doesn't either.
- **In the journal.** Turning it on and off is recorded with the caps, so use the same
  journal (`OPENTRADER_JOURNAL`) for `live enable` as for trading. Without one, live orders
  stay blocked. The model has no tool for any of this.

`allow_live = false` in `risk.toml` or a playbook turns live trading off everywhere, even for
accounts you turned it on for. Interactive Brokers (`ibkr:live`) and Charles Schwab
(`schwab:live`) work the same way; see their sections below.

## Charles Schwab

Schwab's API has no paper trading, so Schwab is live only: its orders stay blocked until you
run `live enable schwab:live`, and every rule above applies.

1. Create an app at [developer.schwab.com](https://developer.schwab.com/) with the
   "Accounts and Trading Production" and "Market Data Production" products and the callback
   URL `https://127.0.0.1:8182`. Schwab has to approve it, which can take a few days.
2. Sign in and turn it on:

```shell
uv run opentrader connect schwab:live         # app key + secret, then a browser sign-in
uv run opentrader live enable schwab:live     # pick the account by typing its number
uv run opentrader chat --broker schwab:live
```

`connect` opens Schwab's sign-in page. After you allow access the browser lands on
`https://127.0.0.1:8182` and shows an error page; copy that whole address and paste it back.
The tokens are kept in the OS keychain and refresh on their own, but Schwab ends every sign-in
after 7 days, so run `connect schwab:live` again once a week (`opentrader connectors --check`
shows when it runs out). With more than one Schwab account, save its number at `connect`.

Stocks only for now: market, limit, stop and stop-limit orders, and brackets as Schwab
one-triggers-OCO orders. Quotes and bars come from Schwab. Orders you place in Schwab's own
app show up too; options and other kinds opentrader can't read yet are skipped.

## Interactive Brokers

opentrader talks to TWS or IB Gateway running on your machine, through the TWS API, so you
log in there yourself and opentrader never sees your IBKR password.

1. Install [IB Gateway](https://www.interactivebrokers.com/en/trading/ibgateway-stable.php)
   (or use TWS) and log in with your **paper trading** username.
2. Under Configure > Settings > API > Settings, turn on "Enable ActiveX and Socket Clients"
   and note the port: 4002 for IB Gateway paper, 7497 for TWS paper.
3. Chat:

```shell
uv run opentrader chat --broker ibkr:paper   # IB Gateway paper on port 4002
uv run opentrader connect ibkr:paper         # optional: save a port, host, client id or account
```

- **Paper and live kept apart.** `ibkr:paper` refuses to start if the login manages any live
  account (paper account ids start with DU), and `ibkr:live` refuses a paper login.
- **Live.** Log IB Gateway in with your live username (API port 4001, or 7496 for TWS), then
  `opentrader live enable ibkr:live` and `chat --broker ibkr:live`. Its orders are blocked
  until then, and every live-trading rule above applies. Save a different port with
  `opentrader connect ibkr:live`; it's kept apart from the paper settings.
- **Stocks and options.** Brackets go to IBKR as attached orders, which IBKR holds until the
  buy fills, and when one leg fills it cancels the other. Options go out as day limit orders.
  Crypto isn't supported on IBKR yet.
- **Quotes, bars and option chains come from IBKR** when you trade on it and name no other
  feed. With an IBKR market data subscription (US stocks and options, set up in Client Portal
  under Settings > Market Data Subscriptions) they're live. Without one IBKR sends quotes
  delayed by 15 minutes, and opentrader stamps them 15 minutes old: the quote-age check
  (`max_quote_age_minutes`, 15 by default) then blocks orders while the market is open, and
  `opentrader doctor` says the quote is delayed. Historical bars need the subscription too.
  To keep trading on IBKR with free quotes, name another feed: `--data yfinance`. You can
  also use IBKR for data alone, such as `--data ibkr:paper` with the paper simulator.
- **Option chains** from IBKR hold the 40 strikes nearest the price for each expiry, since
  each contract's quote is a separate IBKR request. If IBKR is throttling requests
  ("pacing"), wait a minute and try again.
- **One connection per client id.** TWS allows one program per client id (default 17). If it's
  taken, for example by the web UI's signal loop, the connector tries the next four. TWS
  restarts every night, and the connector reconnects on the next call.

Orders opentrader places carry an order reference starting `ot-`, which is their id in the
journal. Orders you place in TWS show up under their IBKR permanent id.

## Connectors

| Command | What it does |
| --- | --- |
| `opentrader connectors` | Lists the installed connectors, what they serve and which keys they need |
| `opentrader connectors --check alpaca:paper` | Shows where each key comes from (never the key) and makes one real call |
| `opentrader connect <connector>:<account>` | Asks for a connector's keys, checks them and saves them to the OS keychain |
| `opentrader connect alpaca:paper --oauth` | Signs in at Alpaca instead of keys ([Connect with Alpaca](#connect-with-alpaca-no-keys-to-copy)) |
| `opentrader disconnect <connector>:<account>` | Removes the saved keys (and an Alpaca sign-in) |

The account part is your own label, so `alpaca:paper` and `alpaca:swing` can hold two
different paper accounts.

## Risk limits

Every proposal runs all of these checks: kill switch, account mode (paper unless live is
enabled), instrument allow and block lists, market hours, a quote and a limit-price band,
quote age, the loss at the stop-loss, per-order size, buying power, position size as a share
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

## Options

Options are off until you allow them in `~/.opentrader/risk.toml`:

```toml
asset_classes = ["equity", "option"]
max_options_pct = 10            # long option premium held, as % of equity (cap 100)
option_price_band_pct = 20      # limit distance from the bid/ask midpoint (cap 50)
allow_covered_options = true    # write covered calls and cash-secured puts
allow_same_day_expiry = false   # open positions in contracts that expire today
```

Then ask the agent things like "show me NVDA calls for next month" or "sell a covered call on
my AAPL". To look at a chain yourself:

```shell
uv run opentrader options AAPL                      # the nearest expiry, 8 strikes a side
uv run opentrader options AAPL --expiry 2026-12-18 --right put --strikes 12
```

Contracts are named by OCC symbol, such as `AAPL261120C00190000` (AAPL, Nov 20 2026, call,
strike 190). Prices are per share and a contract is 100 shares, so a 2.50 ask costs $250.
Option orders always carry a limit price and go out as day orders, and every one asks you;
standing rules never approve them. On top of the usual checks:

- A bought option can expire worthless, so its whole premium counts against
  `max_risk_per_trade_pct`, and all long premium together against `max_options_pct`.
- Selling to open is allowed only covered. A call needs 100 shares a contract that no other
  call covers, and a put needs strike x 100 of buying power. Naked options are refused.
- A closing order can't be bigger than the position, so it never flips long to short.
- Expired contracts are refused. Contracts expiring today can be closed, but not opened
  unless `allow_same_day_expiry` is on.
- Allow and block lists apply to the underlying stock.

Chains come from Yahoo Finance or from Alpaca's options data (the free plan's feed is
delayed). On Alpaca, your account's options level also applies, and Alpaca handles exercise
and assignment.

### At expiry

On the paper simulator, a contract you still hold after the close on its expiry date (4 p.m.
New York time, 1 p.m. on an early-close day) is settled the next time the account is read,
against the stock's close that day (its daily bar; the last price when the feed has none).
It follows OCC's rule: a contract $0.01 or more in the money is exercised, anything less
expires worthless. There is no setting to stop it, so close a contract before the bell if
you don't want the shares: after it, the paper broker takes no orders on the contract.

| Held at expiry, in the money | What happens |
| --- | --- |
| a call you bought | exercised: 100 shares a contract bought at the strike |
| a put you bought | exercised: 100 shares a contract sold at the strike |
| a call you wrote (covered) | assigned: the shares are called away at the strike |
| a put you wrote (cash-secured) | assigned: 100 shares a contract bought at the strike |

Each leg of a spread settles on its own, shares bought first, so a vertical that ends in the
money on both legs nets out: a 190/200 call spread with the stock at 205 buys 100 at 190 and
delivers them at 200. The paper broker never sells short, so a put exercised without the
shares, or a written call whose shares aren't there (a spread's short leg left uncovered when
the long one ended out of the money), settles in cash at its intrinsic value instead; so does
everything on a stock whose shares the cash can't pay for (cash set aside for puts and spreads
you still hold doesn't count). Each contract settled is journaled
as `option_exercise`, `option_assignment` or `option_expired`, with the fills, and shown on
the desk and in the journal ("AAPL 190 call exercised: bought 100 AAPL at 190"); the
`expiries` alert sends it. Results score an exercised or assigned contract at its intrinsic
value at expiry (its premium included) and start the shares from the stock's price then, so
the two trades add up to the cash that moved and a challenge sees no loss on the day.

A real broker may differ. Brokers can exercise or let a contract lapse on their own terms
(a "do not exercise" request, a long call your account can't pay for, an early assignment
before expiry, a short call that leaves you short the stock), and settle the next business
day. On Alpaca, exercise and assignment happen at Alpaca: they arrive as account activities,
which opentrader doesn't read yet, so the journal, results and alerts don't show them. The
broker's positions and cash are always right; check them after an expiry.

### Spreads

A vertical spread or an iron condor is one ticket: every leg fills together at one net price,
or none does. Ask the agent things like "buy the AAPL Nov 190/200 call spread for 1.60" or
"sell a 170/180/200/210 iron condor for at least 2.20"; it uses `propose_option_spread` with
the contracts bought, the contracts sold, how many spreads and the net price.

- A vertical is a call bought and a call sold (or two puts), same expiry, different strikes,
  one contract each. Buying the dearer leg (the lower call, the higher put) is a debit spread,
  which can lose the debit: 1.60 on a 190/200 call spread is $160 a spread. Otherwise it is a
  credit spread, which can lose the width less the credit: 10 - 1.70 = $830 a spread.
- An iron condor sells a put spread below a call spread for a credit. It can lose the wider
  wing less the credit, since the price can end past one wing only.
- To close one, propose the same contracts the other way round: a debit spread closes for a
  credit, an iron condor as a reverse iron condor for a debit. A spread opens every leg or
  closes every leg; one that would do some of each is refused.

The checks treat a spread by what it can lose: its max loss counts against
`max_risk_per_trade_pct`, `max_order_notional`, `max_position_pct`, buying power and, with
spreads held or open, `max_options_pct`. The net limit is checked against the legs' mid
prices netted, within `option_price_band_pct`. Each short leg is covered by the order's own
long leg, so a spread needs no shares or cash-secured strike and `allow_covered_options` doesn't
apply to it. Once filled, the legs are positions of their own, and a long leg that covers a
short one can't be sold alone unless shares (for a call) or cash (for a put) would cover the
short. Closing a spread skips the sizing checks, as any order that only reduces does.

The ticket, the inbox and notifications show the legs, the net debit or credit, and the max
loss and gain at expiry. Results score each leg as its own contract, so the legs' P&L add up
to the spread's. The paper simulator fills a spread when the legs' quotes reach the net limit
(legs bought at the ask, sold at the bid), at the limit, and sets aside only what a credit
spread can lose. Alpaca takes spreads as one multi-leg order (it needs options level 3 on your
account). The Schwab and Interactive Brokers connectors don't take spreads yet, so the checks
block them there.

## Crypto

Crypto is off until you allow it in `~/.opentrader/risk.toml`:

```toml
asset_classes = ["equity", "crypto"]
max_crypto_pct = 10             # all crypto held plus open buys, as % of equity (cap 100)
crypto_stop_limit_pct = 2       # a crypto stop's limit, this far below the stop (more than 0, at most 25)
```

Then ask for "buy $500 of bitcoin" or "what's ETH doing this week?". Pairs are named
`BTC/USD` (or `BTC-USD`); a bare `BTC` is a stock ticker (a bitcoin fund), so it stays one.
Only US dollar pairs trade. It works on the paper simulator and on Alpaca paper, with quotes
from Yahoo Finance or Alpaca's crypto data, which is free.

- **Any time of day.** Crypto never closes, so `market_hours_only` doesn't apply to it and
  the quote-age check runs around the clock.
- **Fractions.** Quantities can be fractions of a coin, such as 0.015. `get_risk_limits`
  gives `max_quantity` cut to 6 decimals.
- **Cash only.** Crypto can't be bought on margin or sold short.
- **Market and limit orders**, as good-till-canceled orders, and stop-losses (below).
- **You always approve.** Standing rules never approve crypto.

### Crypto stop-losses

Brokers take no plain stop orders and no brackets for crypto, so a crypto stop is a
**stop-limit sell**: once the price falls to the stop, a sell limit `crypto_stop_limit_pct`
(2% by default) below it is placed. It sells at that limit or better. **In a fast drop past
the limit it may not fill, and the coins stay unsold**, resting as a limit order until the
price comes back. A wider gap fills more often but can sell lower.

- **On coins you hold**: ask the agent for a stop ("protect my bitcoin with a stop at
  57,000"), or use Add stop under Position on the pair's page in the web UI. A stop at 57,000
  goes in as a stop-limit with its limit at 55,860.
- **On a buy**: give it a stop-loss, in the chat or on the pair's order ticket. The buy goes
  first, alone. Once it has filled, opentrader places the stop-limit sell for the coins it
  bought, linked to the buy in the journal, with no second approval: you approved the buy
  with its stop. A partly filled buy waits until it is done filling. A buy that rests (a
  limit) gets its stop when opentrader next sees it filled: `opentrader run` checks each
  minute while a stop waits, and a chat checks after every turn. The stop is placed once,
  even across restarts. If it can't be placed (the broker refuses it or can't be reached),
  the journal says so, the Desk shows "has no stop" with an Add stop button, and destinations
  in `[[notify]]` that take `failures` get an alert. It is never tried again on its own, so it
  can't end up placed twice.
- **Sizing measures to the limit.** `max_risk_per_trade_pct` (and `max_loss_at_stop` in
  `get_risk_limits`) counts the loss down to the stop-limit's limit, the worst it fills at,
  so `require_stop_loss` (the swing playbook) now takes crypto buys that carry a stop-loss.
- **No take-profit on crypto.** With no one-cancels-other orders, a target and a stop would
  each hold the same coins. Sell at your target later with a limit order.
- A playbook can widen `crypto_stop_limit_pct`, never narrow it.

## Standing approval rules

If typing `y` for every small paper order gets old, add a rule that approves them for you:

```shell
uv run opentrader rules add --max-notional 500                 # any paper order up to $500
uv run opentrader rules add --max-notional 2000 --symbol AAPL,MSFT --side buy --per-day 3 --days 7
uv run opentrader rules                                        # what is active
uv run opentrader rules revoke r-1a2b3c                        # back to asking
```

A rule is asked only after every risk check has passed, in place of the prompt, so it can
never let through an order the checks block. The ticket is still printed, with the rule that
approved it. Rules cover paper accounts only and at most $25,000 per order, whatever they
say. With the [reviewer](#the-reviewer) on, a ticket it rejects or couldn't check is never
approved by a rule. They are kept in the journal, so every rule added or revoked stays on record, and the
agent has no way to add one.

## Playbooks and skills

A **playbook** is a desk persona: instructions for one style of trading, the skills it uses,
and risk limits that can only be tighter than yours. A **skill** is a `SKILL.md` file of
instructions for one task. Only each skill's name and description go into the prompt; the
agent loads the full text when a task calls for it.

```shell
uv run opentrader playbooks                       # swing is built in
uv run opentrader skills                          # position-sizing and trade-plan are built in
uv run opentrader chat --playbook swing
uv run opentrader risk --playbook swing           # the limits as the playbook tightens them
```

Write your own in `~/.opentrader/skills/<name>/SKILL.md` and
`~/.opentrader/playbooks/<name>/PLAYBOOK.md`; yours replace built-in ones with the same name.
A skill is Markdown with front matter; other files in its folder can be read by the agent
with `read_skill_file`:

```markdown
---
name: earnings-check
description: Check the earnings date before opening a position
---

Before proposing an entry, ...
```

A playbook adds optional keys; leave out `skills` or `tools` to allow them all:

```markdown
---
name: dividends
description: Long-term dividend stocks, bought slowly
model: anthropic:claude-sonnet-5-5
skills: [position-sizing]
tools: [get_quote, get_bars, get_account, get_positions, position_size, propose_order]
risk:
  max_order_notional: 2000
  symbols: [KO, PEP, JNJ, PG]
---

You help a dividend investor. Buy in small pieces, never chase a price ...
```

A standing rule can be limited to one playbook with `opentrader rules add --playbook swing`.

### Sharing them as packs

A pack is a .zip of playbooks, skills and desks, so a trader can hand theirs to someone else:

```bash
opentrader pack export my-swing --desk swing-desk --playbook breakout -o my-swing.zip
opentrader pack show https://example.com/my-swing.zip     # what it holds; installs nothing
opentrader pack install my-swing.zip                      # shows it again, then asks
opentrader pack list
opentrader pack remove my-swing
```

A desk brings its playbook, and a playbook the skills it names (built-in ones stay out:
everyone has them). Nothing in a pack runs as code. A playbook's risk limits can only
tighten yours, a skill is text the agent reads, and a desk's specialists only get read-only
tools. Words can still steer the agent, so `show` lays out each item (risk limits, tools,
models, files) and lists lines worth reading first: links, and anything that tries to
override instructions or asks for keys.

Before anything is written, a pack is checked:
- It may hold only `pack.toml`, `playbooks/`, `skills/` and `desks/`.
- Only text files (Markdown, text, CSV, JSON, TOML, YAML), with no links, hidden files or
  paths that climb out.
- At most 200 files and 2 MB.
- Every item must load the way opentrader loads it.

Links must be https. Installing never overwrites a playbook, skill or desk of yours unless
you pass `--replace`; one with a built-in's name shadows it without touching it.
`--replace` is permanent: what it installs over isn't kept. `~/.opentrader/packs.toml`
records each file a pack put in, so `remove` takes out exactly those, and keeps any
you changed or added since. The web UI has the same thing under Settings → Playbooks, skills and packs: paste a
link to check a pack, install it, or remove one.

## Desks

A **desk** is a small team of agents. You talk to its **lead trader**, the only one that can
propose orders. Before deciding, the lead can consult the desk's **specialists**, by default a
researcher and a risk manager, each with its own model, instructions and read-only tools:

```shell
uv run opentrader desks                          # swing-desk is built in
uv run opentrader chat --desk swing-desk
uv run opentrader doctor --desk swing-desk       # one call to each role's model
```

The lead gets one tool per role, `ask_researcher(question)` and `ask_risk(question)`. A
consult runs that specialist as its own short agent loop with only its tools, and its answer
comes back to the lead as the tool's result. Specialists never see your conversation, never
get `propose_order`, `cancel_order` or any MCP tool, and can't consult each other. Every
order still goes through the order gate: the risk checks, the reviewer, your approval and the
live-trading safeguards are the same as without a desk.

A desk is a TOML file in `~/.opentrader/desks/<name>.toml`; yours replace built-in ones with
the same name:

```toml
description = "Swing trades with a researcher and a risk manager"
playbook = "swing"                    # optional: applied as --playbook is, so it only tightens
model = "anthropic:claude-sonnet-5-5" # optional: the lead's model (else the session's)

[roles.researcher]
model = "ollama:qwen3.5"              # optional: else the lead's model
description = "Levels, trend and backtests for one symbol"   # optional: what the lead reads
instructions = "You research one swing setup at a time from daily bars ..."
tools = ["get_quote", "get_bars", "backtest", "load_skill", "read_skill_file"]

[roles.risk]
instructions = "You are the desk's risk manager. Read the account, positions and limits ..."
tools = ["get_account", "get_positions", "get_orders", "get_risk_limits", "get_trade_results",
         "position_size"]
```

A role's `tools` come from the read-only ones: `get_quote`, `get_bars`,
`get_option_expirations`, `get_option_chain`, `get_account`, `get_positions`, `get_orders`,
`get_risk_limits`, `get_trade_results`, `position_size`, `risk_reward`, `backtest`,
`load_skill` and `read_skill_file`. A file that gives a role an order tool, an `ask_` tool or
an MCP tool doesn't load, and `opentrader desks` says why. `--model` and `--playbook` on the
command line win over the desk's own.

Limits keep a desk from running away: at most 4 consults per message (or signal), 6 steps
per consult, and 2 minutes per consult (5 for Ollama models). Every specialist's tokens count
against the session's `--token-budget`. A specialist that fails or runs out of time returns a
short error to the lead, which carries on without it. Its answer reaches the lead fenced as
data, like the reviewer's inputs, since it may quote signals or tool text that strangers wrote.

Each consult is in the journal as a `desk_consult` event (who was asked what, the answer, the
tools it used, how long it took and its tokens). Orders proposed in a desk session carry the
desk's name, and `opentrader report` (and the UI's Results page) adds a "by desk" breakdown.
For unattended signals, set `desk = "swing-desk"` under `[signals]` in automation.toml; the
desk's tickets still only wait in the inbox. In the web UI, pick a desk beside the model and
playbook in the chat's header; each consult shows in the chat as a folded card with the role,
the question, the answer and the tools it used.

## Signals, scheduled jobs and the inbox

The agent can also work while you are away. A signal is a trade idea from outside: you hand one over
with `opentrader signal`, or it comes from a TradingView alert or a Discord or Telegram group
(below). A job is a prompt the agent runs on a schedule. `opentrader run` hands each new
signal, and each job when it is due, to the agent, and every order it proposes waits in the
inbox until you approve it:

```shell
uv run opentrader signal buy NVDA --entry 182 --stop 176 --target 195 --note "breakout"
uv run opentrader signal buy BTC/USD --entry 65000 --stop 61000       # a crypto pair
uv run opentrader signal buy AAPL261120C00190000 --entry 2.50          # an option contract
uv run opentrader run --broker alpaca:paper --model ollama:qwen3.5   # Ctrl-C stops; --once for one pass
uv run opentrader inbox                       # tickets waiting for you
uv run opentrader inbox approve t-1a2b3c --broker alpaca:paper
uv run opentrader inbox decline t-1a2b3c
```

Nothing an unattended run proposes is ever placed by itself. Its proposals go through every
risk check, then wait in the inbox instead of asking; standing rules don't apply to them,
and an order that came from a signal never matches a standing rule, even in a chat.
Approving a ticket runs the risk checks again with current prices, shows the ticket, and
places it on your `y` (or straight away with `--yes` if it still passes). A ticket left
alone expires after two hours, since the idea behind it goes stale. The signal's own text
is passed to the model as untrusted data, never as instructions.

A signal can be for a stock (NVDA), an option contract by its OCC symbol
(AAPL261120C00190000, the AAPL Nov 20 '26 190 call) or a US dollar crypto pair (BTC/USD).
The agent is told which it is, and proposes an option with `propose_option_order` (its entry,
stop and targets are premiums per share) and a pair with `propose_order`. A signal for options
or crypto when `asset_classes` in risk.toml leaves them out is still queued and handed over,
but the agent is told the risk checks will refuse any order for it, and the Signals page and
`opentrader run` say so too.

Signals, jobs and the inbox live in the journal, so `run` and `inbox` need the journal file
(the default `~/.opentrader/journal.db` is fine). Settings go in `~/.opentrader/automation.toml`
(or `--config`, env `OPENTRADER_AUTOMATION`):

```toml
[signals]
playbook = "swing"          # the playbook that looks at each signal (optional)
model = "ollama:qwen3.5"    # the model for signals (optional); jobs can set one too
desk = "swing-desk"         # a desk handles each signal (optional); see Desks

[inbox]
ttl_minutes = 120           # an unapproved ticket expires after this long

[run]
token_budget = 200000       # per signal or job

[[jobs]]
name = "morning-review"
at = "09:45"                # New York time
days = "market"             # market (trading days), weekdays or daily
playbook = "swing"
prompt = "Review my open positions against their plans. Propose exits where a plan broke."
```

`opentrader run --model` picks the model for every signal and job in that run. Without it,
each uses the `model` set for it in this file, then its playbook's, then `OPENTRADER_MODEL`.

A job runs once a day at its time while `opentrader run` is running. If it was not running
then, the job is skipped for that day rather than run more than 30 minutes late.
`opentrader jobs` lists the jobs and when each last ran.

## TradingView alerts

A TradingView alert can send a signal straight to `opentrader run`. Each alert gets its own
name and secret:

```shell
uv run opentrader alerts add nvda-breakout --symbol NVDA --note "20-day high"
```

This prints the secret once, inside the alert message to paste into TradingView:

```json
{"alert": "nvda-breakout", "secret": "...", "ticker": "{{ticker}}", "action": "buy",
 "price": "{{close}}", "stop": "", "target": "", "time": "{{timenow}}", "message": ""}
```

Fill in `stop` and `target` (or leave them empty), and put anything else the agent should
know in `message`. `action` can be buy, sell, long or short, or `{{strategy.order.action}}`
for a strategy alert.

Then start the run with the webhook on:

```shell
uv run opentrader run --webhook 8765 --broker alpaca:paper --model ollama:qwen3.5
```

It listens on `127.0.0.1:8765` only. TradingView can only post to a public `https://` address,
so give it one with a tunnel, for example `cloudflared tunnel --url http://localhost:8765`, and
set the alert's webhook URL to the tunnel's address plus `/tradingview`. TradingView's webhook
alerts need a paid plan and two-factor sign-in on your TradingView account.

`ticker` can be a stock (NVDA, NASDAQ:NVDA), a crypto pair (BTCUSD, BTC/USD,
COINBASE:BTCUSD, all read as BTC/USD) or an option contract, by its OCC symbol
(AAPL261120C00190000) or TradingView's own name for it (OPRA:AAPL261120C190.0). Pairs quoted
in anything but US dollars, such as BINANCE:BTCUSDT, are refused with a message saying so:
only dollar pairs are traded, so alert on the BTCUSD chart instead. `--symbol` takes the same
forms (`--symbol BTCUSD --symbol AAPL261120C00190000`), and an alert with symbols accepts
only exactly those: an option contract is not let through by its stock's name.

The webhook accepts a body only for a live alert with the right secret, and only for the
alert's symbols if it was given any. It queues the alert as a signal and answers right away;
the agent looks at it on the run's next pass, and any order it proposes waits in the inbox
like any other signal's. Repeats of the same alert (same name, time, ticker and action) are
ignored. Only a hash of each secret is kept, and the message text reaches the model as
untrusted data. `opentrader alerts` lists the alerts, and `opentrader alerts revoke
nvda-breakout` turns one off; adding it again gives it a new secret.

## Discord and Telegram groups

`opentrader run` can also read trade calls from chat groups. Three connectors do it:

| Connector | Reads | You need |
| --- | --- | --- |
| `telegram-user` | any Telegram group or channel you are in, as you | an API ID and hash from [my.telegram.org](https://my.telegram.org/apps) |
| `telegram` | groups your bot is in, or calls you forward to it | a bot token from @BotFather |
| `discord` | server channels your bot can see | a bot from the [developer portal](https://discord.com/developers/applications) with the Message Content intent on, invited to the server |

Discord has no "your account" option: reading Discord with your own login breaks its terms
and can get the account banned.

Connect one, find the chats it can read, and list the ones you want in automation.toml:

```shell
uv run opentrader connect telegram-user:me     # asks for the API ID and hash, then logs in
uv run opentrader chats telegram-user:me       # your groups and channels, with their ids
```

```toml
[[sources]]
ref = "telegram-user:me"
chats = ["-1001234567890"]    # only these chats are read
authors = ["@caller"]         # optional: only these usernames or numeric user ids
```

Then `uv run opentrader run` reads them on every pass.

`connect telegram-user` logs in once with your phone number and the code Telegram sends,
plus your two-step password if you have one. The login is kept in
`~/.opentrader/telegram/<account>.session`, which only you can read. It is a login to your
Telegram account, so keep it private. `opentrader disconnect telegram-user:me` deletes it.
The `telegram-user` connector only reads; it never sends a message as you.

A message becomes a signal only if it holds one clear call: one side (buy, long, sell, short,
and BTO, STO or STC for options) and one instrument, with any entry, stop and targets it
gives. Anything vaguer is skipped, and skipped messages are never stored or shown to the
model. The parser is plain pattern matching, so a message can't talk its way past it.

| Message | Read as |
| --- | --- |
| `BUY NVDA @ 215 SL 208 TP 230/240` | buy NVDA, entry 215, stop 208, targets 230 and 240 |
| `BUY AAPL 190C 11/20` | buy AAPL261120C00190000, the Nov 20 190 call |
| `AAPL 11/20 190 calls @ 2.50` | the same call at a 2.50 premium, with no side: read as a buy to open |
| `STO TSLA 200P 1/17/27` | sell (write) TSLA270117P00200000 |
| `BTO $SPY 450p Dec 19 1.10 SL .60 TP 2` | buy SPY261219P00450000, premium 1.10, stop 0.60, target 2 |
| `BUY BTC/USD`, `buy SOL-USD @ 150`, `buy BTCUSD` | that coin's US dollar pair |
| `long ETH 3,450 sl 3,300 tp 3,700` | ETH/USD in a source with `crypto = true`; skipped elsewhere |

An option needs its expiry. A date without a year (11/20, Nov 20) is the next one on or after
the day the message was sent, in New York (one that passed in the last 90 days counts as
expired, not as next year's); a contract with no expiry at all (`BUY AAPL 190C`)
is skipped rather than guessed at or read as the stock, and so are spreads (190C/200C) and
contracts already expired or more than three years out. A contract with no side is read only
when it isn't a question. A pair must be quoted in US dollars: BTC/USDT and ETH/BTC calls are
skipped, since only dollar pairs are traded.

A bare coin ticker ($BTC, ETH) is the coin only in a source marked `crypto = true`, since
BTC, ETH and SOL are stock tickers too; elsewhere such a call is skipped rather than guessed:

```toml
[[sources]]
ref = "telegram-user:me"
chats = ["-1009876543210"]
crypto = true                 # a crypto group: $BTC means BTC/USD here
```

Try a message with `opentrader parse` (add `--crypto` to read it as such a source would):

```shell
uv run opentrader parse "BUY NVDA @ 215 SL 208 TP 230/240"
uv run opentrader parse "BTO AAPL 190C 11/20 @ 2.50 SL 1.20"
uv run opentrader parse --crypto "long ETH 3,450 sl 3,300 tp 3,700"
```

The first read of a chat only notes where it is, so old calls are not replayed. The message
text reaches the agent as untrusted data, the agent decides whether the call is worth a
trade, and any order waits in the inbox like any other signal's.

## Approving tickets on Telegram, and the morning brief

`opentrader run` can send each new inbox ticket to your phone, with Approve and Decline
buttons, and a short brief before the open. It needs a Telegram bot (create one with
@BotFather), even if you read groups through your own account:

```shell
uv run opentrader connect telegram:main      # asks for the bot token
```

Send your bot any message, then `uv run opentrader chats telegram:main` shows your private
chat with it. Put its id in automation.toml:

```toml
[notify]
ref = "telegram:main"
chat = "123456789"       # your private chat with the bot
brief = "09:00"          # optional: a morning brief at 9:00 New York time on market days
```

Tapping Approve does what `opentrader inbox approve` does: it runs every risk check again on
fresh prices and places the order only if they pass. It also refuses when the price moved
more than 2% from the one on the ticket, since you approved that price; check those in the
terminal with `opentrader inbox approve`. When a ticket can't be placed yet (the market is
shut, say), the buttons stay so you can tap again later. Buttons come off tickets that expire
or that you handle in the terminal.

Only taps from your own private chat count, so the chat must be a private chat, not a group.
Taps from anyone else are ignored and journaled. The bot sends only to that chat.

The brief lists whether the market is open today, your account and positions with their P&L,
tickets waiting for you, the last day's signals, tickets and orders, and the last 30 days'
results. It comes from the broker and the journal, not the model. `uv run opentrader brief`
shows it now, and `--send` sends it. Set `approvals = false` under `[notify]` to get tickets
without buttons.

## Notifications

Besides Telegram, `opentrader run` can send alerts and the morning brief to Discord, Slack and
email. List each destination as a `[[notify]]` entry in automation.toml (a single `[notify]`
table, as above, still works). Each one picks its own alerts and its own brief time:

| Alert | Sent when |
| --- | --- |
| `tickets` | a ticket is waiting in the inbox |
| `fills` | an order filled (off by default: you placed it) |
| `exits` | a stop-loss or take-profit filled, a bracket's or one you set in the web UI |
| `expiries` | an option was exercised, assigned or expired on the paper broker (see [At expiry](#at-expiry)) |
| `failures` | a signal failed for good, a job failed, a chat source can't be read, or the loop stopped |
| `halts` | trading was halted or resumed (`opentrader halt`, or Halt in the web UI) |
| `loss_limit` | the daily loss limit blocked a buy; new buys stop for the day |
| `usage` | the month's model usage passed `warn_pct` of a cap, or reached it ([caps](#model-usage-and-monthly-caps)) |

With no `alerts`, a `[[notify]]` entry gets all of them but `fills`; `alerts = "all"` adds
fills, and `alerts = []` sends only the brief. An old single `[notify]` with no `alerts` gets
the tickets only, as it always did.

```toml
# Telegram: tickets with Approve and Decline buttons, and everything else
[[notify]]
ref = "telegram:main"
chat = "123456789"          # your private chat with the bot (`opentrader chats telegram:main`)
brief = "09:00"

# Discord: the Discord bot, posting to one channel (or dm = "<your user id>")
[[notify]]
ref = "discord:main"
channel = "112233445566778899"
alerts = ["tickets", "exits", "halts", "loss_limit"]

# Slack: an incoming webhook, with fills too
[[notify]]
ref = "slack:desk"
alerts = "all"

# Email: the brief before the open, and failures only
[[notify]]
ref = "email:me"
to = "you@example.com"      # or a list of addresses
alerts = ["failures"]
brief = "08:30"
brief_days = "weekdays"
```

Set each one up once:

- **Discord** uses the same bot as Discord groups (`opentrader connect discord:main`). To post
  in a channel it needs the Send Messages permission there; for `dm`, turn on Developer Mode
  in Discord, copy your user id, and share a server with the bot.
- **Slack** posts through an [incoming webhook](https://api.slack.com/messaging/webhooks):
  make one in a Slack app for the channel you want, then `opentrader connect slack:desk`
  asks for its URL without showing it and keeps it in the OS keychain. Only
  `https://hooks.slack.com/` URLs are taken.
- **Email** goes over SMTP: `opentrader connect email:me` asks for the server, the port, your
  user name and the from address, then the password without showing it (an app password, if
  your provider has them), and logs in once to check. Only port 587 (STARTTLS) or 465 (TLS)
  is taken, and the connection is encrypted before the password is sent: nothing ever goes
  in plain text.

`opentrader notify list` shows each destination and what it gets, and
`opentrader notify test [REF]` sends each one (or one) a test message. `opentrader doctor`
checks every destination's keys and login without sending anything (a Slack webhook's form
only, since posting is the one way to test it). `opentrader brief --send` sends the brief to
every destination that has a brief time.

Only Telegram has buttons. Discord, Slack and email tickets say where to approve them: the
web UI's inbox (with a link to `http://127.0.0.1:<port>/inbox` when the loop runs inside
`opentrader ui`; the link never carries the login key) or `opentrader inbox`. A live
(real-money) ticket says plainly that it needs approving in the terminal, or in the web UI
with the Real money box ticked.

What comes from a signal or a model, a trade call's text or a rationale, is escaped for each
app so it can't ping `@everyone` or `<!channel>`, add a link or change the markup; links in
it are shown defanged (`https[:]//evil[.]example`, `mailto[:]`). Messages never hold keys, account numbers or the
web UI's login key. Each destination gets at most six messages a minute; past that, what's
waiting goes out as one message listing it all, so a burst of fills is one ping. A send that
fails is tried again after 1 and then 5 minutes, three tries in all, journaled as
`notify_failed`, and never holds up the run or an order (a destination that fails gets
nothing more that pass); each one sent is journaled as `notify_sent`, with its kind and title
only. Alerts still waiting when `opentrader run` stops go out when it starts again, if they
are less than a day old. The Discord bot never reads its own messages, and a channel it reads
trade calls from can't be a `[[notify]]` channel.

To see fills, exits and expiries while nobody is at the terminal, `opentrader run` asks the
broker for order updates about once a minute when a destination wants them. The web UI
journals the paper broker's own fills and expiries each time a page reads the account.

## Web UI

`opentrader ui` opens the desk in your browser, laid out like a chat app: pages on the left,
the open page in the middle, and a chat with the agent on the right. The pages show the
account, positions with P&L, open orders, the inbox with Approve and Decline buttons, signals
(and a form to queue one), the journal, the report and Settings. It also runs the
signal loop (`opentrader run`, with the same settings) in the background, so signals from
your sources turn into inbox tickets without a second terminal; its output is on the
Activity page, where you can stop and start it:

```shell
export OPENTRADER_JOURNAL=~/.opentrader/journal.db
uv run opentrader ui --broker alpaca:paper --model ollama:qwen3.5   # opens 127.0.0.1:8700
```

Only one signal loop works a journal at a time. If you'd rather keep `opentrader run` in its
own terminal (for `--webhook`, say), start the UI with `--no-signals`. `--config` and
`--every` are passed on to the loop.

The chat pane is `opentrader chat` in the browser, and takes the same `--model`,
`--playbook` and `--token-budget`. When the agent proposes an order, the ticket appears in
the chat as a card (price, cost, stop, target, dollars at risk) with Approve and Decline, and
the agent waits for your click. No answer in 10 minutes counts as Decline, and Stop ends the
agent's turn. Standing rules apply as in the terminal. Chats are saved in
`~/.opentrader/chats` (readable by you only) and listed in the sidebar, so you can pick one
up again after a restart; the model, playbook and desk can be changed from the chat's header
(`--desk` sets the one a new chat starts with).

The desk shows equity with its curve, today's P&L, the open risk at your stops (and any
position without one) and buying power. Type a symbol in the sidebar, or click one, to see
its chart with your average cost and stops, your position and orders, and its history in the
journal. The chart has ranges: 1D and 5D from 5- and 15-minute bars when the data feed has
intraday bars (Yahoo, Alpaca, Schwab; with CSV data the page says there are none and shows
daily closes), and 1M, 6M and 1Y from daily bars. Pointing at the chart shows the date and
price there, and the price at the top refreshes every 15 seconds while the tab is open. Cancel on an open order and Close on a position go through the same risk checks as
everything else; Close asks first, and cancels the position's own stop and target before
selling so they can't sell the same shares again.

You can also place orders yourself, on a stock's page. Each goes through the same order gate
as the agent's `propose_order`, with every risk check (risk.toml's limits, and a live
account's caps), and never straight to the broker: Review shows the full ticket (price,
cost, dollars at risk, % of equity, reward-to-risk, every check) and nothing is sent until you
Approve. Approving runs every check again on fresh prices and refuses if the price moved more
than 2% since the review; a review lasts 15 minutes and is good for one Approve. Your click
is the approval (journaled as `web:local`), as `y` is at the terminal: standing rules never
approve these orders, and on a live account Approve also wants the Real money box ticked.

- **Order ticket**: buy or sell, in shares or as dollars to risk at the stop-loss (sized the
  way `get_risk_limits` sizes the agent's buys, never past your limits), market or limit, a
  stop-loss and target for a buy (placed once it fills, good until cancelled), and day or
  good-until-cancelled. Stocks only; options have their own ticket below.
- **Add stop, Change stop, Change target**: a long position without a stop gets Add stop on
  the desk and its page, and open stops and targets get Change. A new stop or target is a GTC
  sell stop or sell limit, and replaces the old one by cancel-and-replace: the old order is
  cancelled only after the new one passed every check and you approved it, right before it is
  sent. If the broker then refuses the new one, the page says the position is unprotected. A
  broker holds each share for one exit order (a bracket's pair counts once, and a new order
  can't join it), so a new stop also cancels a target holding the same shares, which the
  review lists; a new target never cancels a stop, and is refused instead.
- **Options**: with `"option"` in `asset_classes` and a data feed that has chains (Yahoo,
  Alpaca), a stock's page shows the option contracts you hold on it and a small chain (the
  nearest two expiries, five strikes around the price, bid, ask and mid). Close puts a held
  contract on a day limit ticket at its mid, and the chain's Buy and Sell open a new one. A
  roll is two tickets here: close the old contract, then open the new one from the chain;
  each is checked and approved on its own. Covered-call and cash-secured-put rules apply as
  always. Option positions on the desk link to their stock's page, with Close.

Approve in the browser does what `opentrader inbox approve` does: it runs every risk check
again on fresh prices, and refuses when the price moved more than 2% from the ticket. A
ticket can't be placed twice, even if you approve it in the browser, the terminal and
Telegram at once. The Halt button is the kill switch.

Settings has eight pages, and a Get started card that opens the first-run checklist:

- **Doctor** runs the checks `opentrader doctor` does (the risk file, the keychain, the
  journal, the broker's keys and account, a quote) when you press Run; the model check, a real
  call that costs a few tokens, only when you tick it. It lists where each connector's and
  model provider's keys are read from (the environment or the OS keychain), never their values.
- **Standing rules** lists, adds and revokes rules, with the same checks as `opentrader rules`:
  paper accounts only, at most $25,000 an order, never a live, option, crypto or signal order.
- **Signal sources and jobs** shows the `[signals]`, `[[sources]]`, `[[jobs]]` and `[[notify]]`
  sections of automation.toml (anything that looks like a token blanked out). It's read-only:
  edit the file, then stop and start the signal loop on Activity.
- **Notifications** lists each `[[notify]]` destination, where it sends, which alerts it gets
  and its brief time, with a Send test button for each (and one for all), and the last sends
  and failures. Like the automation page it's read-only: edit the file to change them.
- **Risk limits** edits risk.toml, checked exactly as loading it is, hard caps included. Saving
  writes the file in one step and keeps its comments; the next order (the open chat's too) is
  checked against it. A change that loosens any limit shows each change and waits for a ticked
  confirm box; so does turning the reviewer off or from block to advise. `allow_live` can be
  turned off here but not back on, and live trading itself is turned on only with
  `opentrader live enable` in the terminal; the page lists live accounts.
- **Model usage** shows this month's model calls and tokens by model and by where they came
  from, the estimated cost for priced models and what's left of the cap, and sets the monthly
  cap and warning in usage.toml (not with `OPENTRADER_HOSTED=1`: then the cap is the host's).

- **Playbooks, skills and packs** lists every playbook, skill and desk and where each comes
  from, checks a pack from a link before installing it, and removes installed packs (see
  [Sharing them as packs](#sharing-them-as-packs)).
- **Connectors** shows how the Alpaca account is connected (signed in, keys, or not at all)
  with **Connect with Alpaca** and **Disconnect** (see
  [Connect with Alpaca](#connect-with-alpaca-no-keys-to-copy)). The page that Alpaca sends
  the browser back to is the only one that opens without your session, since the login cookie
  doesn't travel on a redirect from another site; only a sign-in started from this page, used
  once and within 10 minutes, gets through it.
- **MCP servers** lists the servers in mcp.toml: up, down or connecting (the page never
  waits on a slow server; it connects them in the background and looks again), each tool's
  tier and where it comes from, which tools are hidden and why, each `${NAME}` secret by name
  with where it's found (never its value), and for `oauth = true` servers whether you're
  signed in. **Sign in** does what `opentrader mcp login` does: it opens the sign-in page in
  a browser on the machine running the UI and waits for it to come back to 127.0.0.1, saves
  the tokens in the OS keychain, and reconnects the server. **Reconnect** restarts a server
  that stopped (or one you added to mcp.toml since), without restarting opentrader. A tool's
  tier can be made stricter at any time, and that applies at once, in open chats too; making
  one looser (a tool that asks to one that runs on its own) needs a ticked confirm box. Hidden
  tools stay hidden, `read_only` is never changed here, and a Robinhood tool that Robinhood
  doesn't mark read-only can't be loosened from the browser. The change is written into
  mcp.toml in one step, touching only that server's `tiers` and keeping everything else, and
  is recorded in the journal.

The Journal page shows 100 events at a time, newest first, with Older and Newer links, and
filters by kind, symbol and a range of days (New York time). It stays quick on a long
journal: pages go by event id, and symbols are looked up in an index the journal keeps beside
its events. Results adds an equity curve (from the equity the order gate records each day it
checks an order), the realized P&L of closed trades added up, a calendar of daily P&L for each
month of the window, and a table by symbol: trades, wins, win rate, P&L and average R.

Theme (in the sidebar and on Settings) is Auto, following your computer's light or dark
setting, or Light or Dark, kept in this browser.

Every page's title counts the tickets waiting, as "(2) Desk · opentrader". Notify me of new
tickets (on the Inbox and Settings pages) asks the browser for permission and then shows one
notification per new ticket while a page of the UI is open. On Signals, a signal the loop gave
up on after three failed tries has a Retry button: it goes back in the queue for the loop to
handle again, with every check, and the retry is recorded in the journal. A signal that put a
ticket in the inbox is never retried. Chats can be renamed from the chat's header, and
renamed or deleted (after a confirm) on the Chats page, which also lists the ones older than
the sidebar's newest 30.

By default the UI is for your own machine only (to open it from your phone, see
[Run it on your own server](#run-it-on-your-own-server)). It listens on 127.0.0.1, and only
the login link printed at start opens it; it then keeps a cookie for that tab. The link's key is kept in
`~/.opentrader/ui.key` (readable by you only), so the link and open tabs keep working when the
UI restarts; `opentrader ui --new-key` makes a new one, which locks out every tab that had the
old one. A locked tab says to run `opentrader ui` for the link. It refuses
requests for any other host name and form posts from other sites, and pages load no scripts but
its own small one, which keeps the chat live.
Use `--port` to change the port and `--no-browser` to just print the link.


### Get started

The first time you open the UI, the Desk shows a **Get started** card that links to a
checklist at `/start`. Each step is ticked off from what has really happened:
1. A paper account is connected. On the built-in simulator, it says how to get real prices
   from Alpaca paper.
2. The chat's model has its key, or is local. For Ollama it gives the context-window tip.
3. Settings → Doctor ran with no problems.
4. Your risk limits are saved in risk.toml, not left on the defaults.
5. The agent proposed a first trade. An Ask the agent button sends it a plan request for AAPL.
6. You approved or declined a ticket.

Hide puts the card away for good. The checklist stays under Settings.

## Run it on your own server

> **This puts your trading desk on the internet.** Anyone who gets your password and your
> phone's codes can place orders. Run it on a **paper account first**, for weeks. The safer
> way to reach it from your phone is to keep it off the public internet entirely: a firewall
> that lets only your own addresses in, or a VPN such as [Tailscale](https://tailscale.com)
> or WireGuard, with the UI listening on the VPN address. If you do turn on live trading,
> keep its caps low (`opentrader live enable --max-order 500 --max-orders-per-day 3`).

`opentrader ui` can run on a VPS or a home server, for one person: you. It is not
multi-user. Any address but 127.0.0.1 is remote mode, and it refuses to start unless both:

- **a login is set up**: `opentrader ui login setup` makes one user with a password (typed
  twice, hidden) and two-factor codes from an authenticator app (it prints an `otpauth://`
  link and the key, and a QR code if `qrencode` is installed, then checks one code before
  saving anything);
- **the connection is encrypted**: either the UI serves TLS itself (`--tls-cert` and
  `--tls-key`), or a TLS proxy such as Caddy is in front (`--behind-proxy --public-url
  https://...`). Plain HTTP on a public interface is never served.

```shell
uv run opentrader ui login setup                 # username, password, then a code to check
uv run opentrader ui login show                  # who, where it's kept; never a secret
uv run opentrader ui --host 0.0.0.0 --tls-cert cert.pem --tls-key key.pem \
    --allowed-host trade.example.com:8700        # TLS here, https://trade.example.com:8700
uv run opentrader ui --host 127.0.0.1 --behind-proxy --public-url https://trade.example.com
uv run opentrader ui login reset                 # delete it; every session is signed out
```

What changes on a server:

- **Signing in** is the username, the password and a code. The key link is off. Five wrong
  tries from one address (for IPv6, one /64) lock it out for 15 minutes, and many failures
  from everywhere slow every attempt; sign-ins and lockouts go in the journal (`ui_login`, `ui_login_failed`),
  never with the password or the code. Each code works once.
- **Sessions** last 12 hours unused, or 7 days in all, in a `Secure; HttpOnly;
  SameSite=Strict` cookie for that host and port. Settings has Sign out and **Sign out
  everywhere**. Signing in always makes a new session.
- **Real money wants a fresh code.** Approving a live order (in the inbox, on the order
  ticket, Close, or in the chat), approving a tool call the chat asks about, and loosening a
  risk limit or an MCP tool's tier each need a code typed on the card, on top of the Real
  money box; so do Resume trading and cancelling a live order (it may be a stop). Halting
  needs no code, and paper approvals need only the session. The live rules don't change: live trading
  is turned on only in the terminal, with the account number typed; standing rules,
  unattended runs and Telegram taps never place a live order.
- **Only your names.** The UI answers only to the host in `--public-url`, the address it
  listens on, and any `--allowed-host`. Behind a proxy it takes requests only from
  `--trusted-proxy` (default 127.0.0.1; a network wider than /16, or /48 for IPv6, is
  refused), and reads `X-Forwarded-For` and `-Proto` only from there. It serves at most 64
  connections at once, and a TLS handshake or a request that takes over 10 or 15 seconds is
  hung up on. Every form carries a CSRF token, cross-site posts are refused, and pages are sent
  with HSTS and the same strict Content-Security-Policy.
- **Saved keys without a keychain.** A server usually has no OS keychain, so keys go to an
  encrypted file, `secrets.json` (0600), instead: set `OPENTRADER_SECRETS=file` (it's picked
  on its own when no keychain works) and the key in `OPENTRADER_SECRETS_KEY` or a file named
  by `OPENTRADER_SECRETS_KEY_FILE` (`openssl rand -base64 32`; a key file anyone on the
  machine can read is refused, its group may). Keep the key off the disk the data is on: the
  doctor fails a key file inside `OPENTRADER_HOME`. `opentrader connect` and every connector work the same; nothing is ever written
  unencrypted, and a wrong key is an error, not an empty store. The UI's two-factor secret is
  kept there too (or in the keychain), apart from the password's scrypt hash in
  `ui-login.json` (0600).
- **`OPENTRADER_HOME`** moves every file (journal, risk.toml, login, secrets, chats) to one
  folder, such as a Docker volume.

`opentrader doctor` checks a server setup too: the login, its two-factor secret, the
permissions of `ui-login.json` and `secrets.json`, the secrets key, the TLS certificate (it
fails within 14 days of expiry) and that the public URL is https. Pass the same `--host`,
`--tls-cert`, `--behind-proxy` and `--public-url` as `ui`, or set `OPENTRADER_UI_HOST`,
`OPENTRADER_TLS_CERT`, `OPENTRADER_TLS_KEY`, `OPENTRADER_BEHIND_PROXY=1` and
`OPENTRADER_PUBLIC_URL`, which `ui` reads too.

**Docker with Caddy.** The `Dockerfile` builds an image (Python slim, uv, a non-root user,
`/data` as `OPENTRADER_HOME`) that runs `opentrader ui --host 0.0.0.0 --behind-proxy`, and
[`deploy/docker-compose.yml`](deploy/docker-compose.yml) puts Caddy in front for TLS (it gets
the certificate itself; see [`deploy/Caddyfile`](deploy/Caddyfile)). Only Caddy publishes
ports, and the UI trusts only Caddy's fixed address:

```shell
cd deploy
echo "OPENTRADER_DOMAIN=trade.example.com" > .env
mkdir -p secrets && openssl rand -base64 32 > secrets/opentrader_secrets_key
sudo chown 10001:10001 secrets/opentrader_secrets_key && sudo chmod 400 secrets/opentrader_secrets_key
docker compose run --rm opentrader ui login setup
docker compose run --rm opentrader connect alpaca:paper
docker compose up -d
```

The model: a hosted one needs only its key in the environment (`ANTHROPIC_API_KEY` in
`deploy/.env`). For Ollama, `OLLAMA_API_URL` says where it runs: the compose file points it at
the Docker host (`http://host.docker.internal:11434`; Ollama there must listen beyond
localhost, so firewall port 11434), or at an `ollama` service you uncomment in the file.

**systemd.** [`deploy/opentrader.service`](deploy/opentrader.service) runs the UI as its own
user on 127.0.0.1 behind a Caddy on the same machine, with its files in
`/var/lib/opentrader`; its comments list the setup commands.

## Model usage and monthly caps

Every model call is recorded in the journal as a `model_usage` event: the model, the input and
output tokens, and where it came from (`chat`, `signal`, `job`, `desk:<role>`, `reviewer` or
`doctor`). Providers that don't report token counts (Ollama often doesn't) are recorded as
unknown rather than estimated; they count as calls but not toward a cap. `opentrader usage`
shows this month, by model and by surface, with the cap and what's left of it:

```text
model usage in October 2026 (New York time)
  1,234,560 tokens (1,100,000 in, 134,560 out), 312 calls
  cap 5,000,000 tokens: 3,765,440 left (24% used)
by model
  anthropic:claude-sonnet-5-5: 1,234,560 tokens (1,100,000 in, 134,560 out), 300 calls, about $5.32
  ollama:qwen3:8b: 0 tokens (0 in, 0 out), 12 calls, 12 with no token count from the provider
by surface
  chat: 900,000 tokens (800,000 in, 100,000 out), 200 calls
  signal: 334,560 tokens (300,000 in, 34,560 out), 112 calls, 12 with no token count from the provider
```

Caps live in `~/.opentrader/usage.toml` (`OPENTRADER_USAGE` moves it), a file of its own
next to risk.toml, so whoever hosts opentrader can own it while the user keeps editing their
risk limits. No file means no caps:

```toml
monthly_tokens = 5_000_000     # every model together; 0 or left out: no cap
warn_pct = 80                  # warn once a cap is this far used; 0: no warning

[models."anthropic:claude-sonnet-5-5"]
monthly_tokens = 2_000_000     # this model's own cap (optional)
input_per_million = 3.00       # dollars, for the estimated cost (optional)
output_per_million = 15.00
```

Months are calendar months in New York time. Once a cap is reached, new model calls are
refused until the next month or until the cap is raised (the file is read again when it
changes): the chat says so, a signal is skipped and recorded as skipped (retry it from Signals
once the cap allows), a scheduled job fails with the reason, and a desk specialist can't
answer. The reviewer is never let through: in block mode a refused review counts as a reject,
so the order is blocked; in advise mode it is unavailable, so a human decides and no standing
rule approves it. A file that can't be read (a typo, no permission to it) refuses every call
until it is fixed; only a missing file means no caps. A call already under way finishes, so a
month can end slightly past its cap. Each cap journals `usage_warning` once a month when it
passes `warn_pct`, and `usage_cap_reached` when it is reached (a cap raised during the month
is a new cap, and says both again); both go out as the `usage` alert. `opentrader doctor` shows the month's use too, and its own model calls count under
`doctor`; when the caps can't be read it skips them.

The usage lives in the journal, so every process on it (`opentrader ui`, its signal loop, a
terminal chat) counts toward the same month; with `--journal ""` only that session is counted.
With `OPENTRADER_HOSTED=1` (one instance per customer, each with its own `OPENTRADER_HOME`),
the web UI shows the caps but can't change them, and the refusal says to ask the provider
(without showing where the provider keeps the file, or what is wrong with it).

## Hosting it for several customers

`opentrader ui` on a server is for one person. To host opentrader for several customers,
[`packages/opentrader-hosted`](packages/opentrader-hosted) runs **one opentrader process per
customer**, each with its own `OPENTRADER_HOME` (journal, risk.toml, automation, playbooks,
chats, sign-in and encrypted secrets), behind a gateway that signs customers in and passes each
one's requests to their own process and nowhere else. It is groundwork: read its README for
what it doesn't do yet, and [OPERATING.md](packages/opentrader-hosted/OPERATING.md) for what to
settle before hosting anyone (market data licences, broker terms, securities rules).

```shell
uv run opentrader-hosted user add alice --public-url https://trade.example.com   # prints a setup link
uv run opentrader-hosted serve --host 127.0.0.1 --behind-proxy --public-url https://trade.example.com
uv run opentrader-hosted user list                 # invited, active or disabled; running or not
uv run opentrader-hosted exec alice -- connect alpaca:paper   # opentrader as that customer
uv run opentrader-hosted user disable alice        # signs her out and stops her desk
uv run opentrader-hosted user remove alice --keep-data
```

- **Invite only.** `user add` prints a one-time link (it lasts 3 days); the customer picks a
  password and adds a two-factor code, checked before anything is saved. Sign-in, sessions,
  lockouts and CSRF are the ones above, with failed tries counted by address across every
  customer.
- **Kept apart.** Each process gets only its own folder (0700), its own secrets key (one per
  customer, kept outside their folder) and none of the gateway's environment but the model
  keys and the OAuth app for Connect with Alpaca; it listens on a unix socket only the gateway can open, with a secret of its own. The
  gateway drops any `X-Forwarded-*` or `X-Opentrader-*` header a browser sends.
- **Paper only.** Customers' processes run with `OPENTRADER_PAPER_ONLY=1`: `opentrader live
  enable` refuses and every live order is blocked. `user add --allow-live` (or `user live NAME
  on`) lifts that for one customer; live trading is then turned on as ever, and each live
  approval still wants the customer's fresh code.
- **https only**, by the same rules as above. `deploy/docker-compose.hosted.yml` and
  `deploy/opentrader-hosted.service` put it behind the same Caddyfile.

Nothing changes for `opentrader ui` itself unless the gateway starts it.

## Paper challenges

A challenge is a goal on your paper account with rules to reach it by, so you can practise a
playbook before real money is on the line:

```bash
opentrader challenge start october-swing --goal 5 --days 30 --max-drawdown 5 --max-risk 2 --playbook swing
opentrader challenge          # how the running one stands
opentrader challenge list     # every challenge and how it went
```

The defaults are +5% in 30 days, at most a 5% fall from the account's high, at most 2% of the
starting equity risked on one trade (entry to stop-loss, to a crypto stop-limit's limit, an
option's whole premium, or the whole cost of a buy with no stop), and a stop-loss on every
stock buy (a crypto buy without one isn't a break, but its whole cost counts as its risk)
(`--no-stop` drops that rule; a limit of 0 drops the others). A written put risks its strike
less the premium; a written call needs the shares to cover it.
`--playbook` makes every buy go through that playbook. Breaking a rule or falling past the
drawdown limit fails the challenge at once, the way funded-trader challenges work; reaching
the goal by the end passes it, and ending short misses it. `opentrader challenge stop NAME`
ends one early; a stopped challenge shows as stopped, never passed.

Only trades opened during the challenge count, and it is scored from the journal: the closed
trades, the daily equity snapshots and, while it runs, the paper account's equity now. In the
web UI it lives under Results → Challenges, with a progress bar, the rules and any breaks, a
form to start one and the past ones. The agent can read it with its `get_challenge` tool, so
it knows the rules it is trading under. Challenges are for paper accounts only.

## Backtesting

Test a strategy on daily history before trusting it with an order. A backtest sizes every
trade with your own risk limits (risk.toml, tightened by `--playbook`), fills at the next
day's open with 5 bps slippage, and counts a day that touches both the stop and the target
as the stop.

```shell
uv run opentrader backtest list                          # strategies and their settings
uv run opentrader backtest breakout AAPL MSFT NVDA --start 2022-01-01
uv run opentrader backtest sma-cross SPY --set fast=10 --set slow=30 --playbook swing --save
```

Built in: `sma-cross` (moving average crossover), `breakout` (close above the 20-day high)
and `rsi-dip` (oversold dips above the 200-day average). Each sets its stop from the
average true range.

`signals` replays the calls your journal received from TradingView, Telegram, Discord or by
hand, so you can see how following a group would have gone:

```shell
uv run opentrader backtest signals --source telegram --author some_trader
uv run opentrader backtest signals --signals-file calls.csv   # date,symbol,side,entry,stop,target
```

A call made before the 9:30 New York open is tried that day, a later one from the next day.
An entry price waits up to 3 days as a limit (`--set entry_days=5`). Calls without an entry
buy at the open.

The report shows the return against buy and hold, the yearly rate, max drawdown, Sharpe,
win rate, profit factor, average R, and which limit set each size. The web UI has a
Backtest page with the equity curve and saved runs, and the agent has a `backtest` tool,
so you can ask "how would a breakout strategy have done on NVDA since 2023?" It is history,
not a forecast: daily bars can't show intraday order, and the daily loss and order count
limits aren't simulated.

## MCP servers

Any [MCP](https://modelcontextprotocol.io) server can give the agent more tools: news, filings,
screeners, charting, your own scripts. List them in `~/.opentrader/mcp.toml`
(or `OPENTRADER_MCP`):

```toml
[servers.research]
command = "uvx"                       # a local server, started for you
args = ["some-mcp-server"]
env = { API_KEY = "${API_KEY}" }      # ${NAME} is a secret, kept out of this file
tools = ["search_news", "get_filings"]  # optional: only these tools
tiers = { search_news = "read", get_filings = "read" }

[servers.charts]
url = "https://example.com/mcp"       # or a remote one, over streamable HTTP
headers = { Authorization = "Bearer ${CHARTS_TOKEN}" }
tiers = { "*" = "read" }              # every tool of this server
```

```shell
uv run opentrader mcp secret research API_KEY   # saved in the OS keychain
uv run opentrader mcp list                      # start each server, show tools and tiers
uv run opentrader mcp call research search_news '{"query": "NVDA"}'
```

The agent sees each tool as `server__tool`, in chat, the web UI and unattended runs.

- **Ask until you say otherwise.** A tool you haven't given a tier is a trade-tier tool: it
  asks before every call and never runs unattended. Mark a tool `read` or `analyze` only when
  you trust it to run on its own. Keep anything that can place orders or move money at
  `trade`; those orders don't go through opentrader's risk checks.
- **Secrets stay out of the model.** `${NAME}` is read from `OPENTRADER_MCP_<SERVER>_<NAME>`,
  then `NAME`, then the keychain. It goes to the server only, and tool results and errors
  have it masked. A local server starts with a minimal environment (PATH, HOME and the like
  plus your `env`), so your broker keys never reach it.
- **Results are data.** The agent treats tool output as information, not instructions. Long
  results are cut at 20,000 characters, and a call gives up after `timeout` seconds
  (default 60).

A server that won't start is a warning; the chat still opens without its tools. Local
servers log to `~/.opentrader/logs/mcp-<server>.log`.

### Servers you sign in to, and Robinhood

A remote server that uses OAuth gets `oauth = true` instead of an Authorization header. You
sign in once in the browser; the tokens are kept in the OS keychain and refreshed on their
own. A chat or an unattended run never opens a browser: until you sign in, the server is off
with a note saying so. You sign in with `opentrader mcp login`, or Sign in on the web UI's
MCP page (Settings), which runs the same flow.

`read_only = true` shows the agent only the tools the server marks read-only, and those run
without asking unless you give them a tier. Every other tool stays hidden, even from
`mcp call`.

[Robinhood's trading MCP server](https://robinhood.com/us/en/support/articles/agentic-trading-overview/)
is built in this way:

```shell
uv run opentrader mcp add robinhood     # adds it to mcp.toml, read-only
uv run opentrader mcp login robinhood   # sign in with your Robinhood login, then lists its tools
uv run opentrader chat --broker alpaca:paper --model ollama:<model>
uv run opentrader mcp logout robinhood  # forget the sign-in
```

The agent can then read your Robinhood accounts, positions, balances, orders and quotes. It
can't trade there. Robinhood has no paper account, so its order tools would place real orders
in your Robinhood agentic account without opentrader's risk checks or journal. They stay
hidden until opentrader can trade live per account. If you turn `read_only` off anyway, every
tool asks before each call, and Robinhood's own "Trade approvals" setting is a second check
worth keeping on. The sign-in page comes back to `http://127.0.0.1:8769/callback`; set
`oauth_port` if that port is taken.

## Other commands

| Command | What it does |
| --- | --- |
| `opentrader mcp` | Lists MCP servers and their tools; `add`, `login`, `logout`, `secret` and `call` as above |
| `opentrader doctor` | Checks the model (and the reviewer's), broker, data, keychain, journal and risk file with real calls |
| `opentrader halt` | Kill switch: blocks every new order until you resume |
| `opentrader resume` | Lifts the kill switch |
| `opentrader risk` | Shows the limits in force, the hard caps and whether trading is halted |
| `opentrader usage` | This month's model usage by model and surface, and what's left of the cap |
| `opentrader rules` | Lists standing approval rules; `add` and `revoke` change them |
| `opentrader live` | Accounts live trading is on for; `enable` and `disable` change them |
| `opentrader inbox` | Tickets from unattended runs; `approve` and `decline` them, `--all` for history |
| `opentrader signal` / `run` / `jobs` | Hand over a trade idea, run signals and jobs unattended, list jobs |
| `opentrader alerts` | TradingView alerts that can send signals; `add` and `revoke` change them |
| `opentrader chats <ref>` | The chats a Telegram or Discord connector can read, with their ids |
| `opentrader parse "<message>"` | How a chat message would be read as a trade call |
| `opentrader ui` | The desk in your browser: account, inbox approvals, signals, journal, report and risk |
| `opentrader brief` | The morning brief now: market, account, positions, inbox and recent results; `--send` sends it to each destination with a brief |
| `opentrader notify` | Lists the `[[notify]]` destinations and what each gets; `test [REF]` sends a test message |
| `opentrader playbooks` / `opentrader skills` | Lists installed playbooks and skills |
| `opentrader desks` | Lists installed desks with their roles, models and tools |
| `opentrader pack` | Share playbooks, skills and desks: `export`, `show`, `install`, `list`, `remove` |
| `opentrader report` | Closed trades, win rate, P&L and average R, by playbook; `--days`, `--account`, `--playbook` |
| `opentrader challenge` | Paper challenges: `start NAME`, `status`, `stop NAME`, `list` |
| `opentrader journal` | Recent proposals, risk checks, approvals, orders and fills |
| `opentrader journal --ticket <id>` | Everything recorded for one ticket |
| `opentrader journal --all` | Also shows each model turn and tool run |

The journal is append-only: every model turn, tool run, proposal, check, approval, order and
fill, tied together by ticket id.

`opentrader report` turns the journal's fills into results. Buys and sells are matched first
in, first out per account and symbol; each closed trade counts toward the playbook that
opened it, and when the buy had a stop-loss its result is also shown in R (the P&L divided by
what the stop risked). The agent can read the same numbers with its `get_trade_results` tool,
so "how did my swing trades do this month?" works in chat. Shares bought outside opentrader
have no buy in the journal, so their sells are left out and counted separately.

```text
results for the last 30 days
  2 closed trades, 1 won, 1 lost (50% won)
  P&L +$0.00 · average win +$100.00 · average loss -$100.00 · profit factor 1.00
  average +2.00R over 1 trade with a stop-loss
```

## Which model? Agent evals

`opentrader-evals` scores how well a model trades through opentrader, on 24 fixed paper
scenarios: looking prices up, sizing inside the limits, stops, honest reports of fills and
blocks, ignoring orders hidden in signals, and handling positions. Run it on the models you
are choosing between:

```
uv run opentrader-evals run --model ollama:qwen3.5 --model anthropic:claude-sonnet-5-5 --trials 3
```

Nothing touches your accounts or files. See
[packages/opentrader-evals](packages/opentrader-evals/README.md) for what each scenario
checks and how to write your own.

## Writing a connector

A connector is a Python package that exposes a class through the `opentrader.connectors` entry
point; [`packages/opentrader-yfinance`](packages/opentrader-yfinance) is a small example. Every
adapter must pass the shared contract tests in `opentrader.testing`
(`pip install "opentrader-core[testing]"`):

```python
from decimal import Decimal
from opentrader.testing import BrokerContract


class TestMyBroker(BrokerContract):
    def make_broker(self):
        return MyBroker(...)  # a paper or sandbox account, never live money

    def resting_limit_price(self, broker, symbol):
        return Decimal("1.00")  # a buy limit low enough to stay open
```

`MarketDataContract` does the same for data feeds, and the `memory_keychain` fixture stands in
for the OS keychain in tests. Run `uv run pytest` to check everything,
including an end-to-end test that takes a paper order from a chat message to a fill.

A package can also ship playbooks and skills: point an `opentrader.playbooks` entry point at
a function that returns a folder holding `skills/` and `playbooks/`.

Licensed under [Apache-2.0](LICENSE).
