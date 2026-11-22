# Brokers and live trading

## Alpaca paper trading

Create a paper account at [alpaca.markets](https://alpaca.markets), generate paper API keys,
and save them to your OS keychain (macOS Keychain, Windows Credential Manager or the Linux
Secret Service):

```shell
opentrader connect alpaca:paper           # asks for the keys, checks them, saves them
opentrader chat --broker alpaca:paper     # quotes and bars come from Alpaca too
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
opentrader connect alpaca:paper --oauth           # prints Alpaca's sign-in link
opentrader connect alpaca:paper --oauth --paste   # no browser here: paste where it lands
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

Real money is off for every strategy until you turn it on for one strategy on one account.
With Alpaca and a strategy called `swing`:

```shell
opentrader connect alpaca:live                          # your live API keys, kept apart
opentrader strategy account swing alpaca:live           # its orders stay blocked for now
opentrader live enable alpaca:live --strategy swing     # shows the account, type its number
opentrader live                                         # where real money is on
opentrader live disable alpaca:live --strategy swing    # blocks its orders again
opentrader live disable alpaca:live --all               # for every strategy on that account
```

The strategy's page in the web UI does the same: **Real money** moves it to another account,
**Check the account** shows what the broker reports, and you type the account number to turn
it on (on your own server, with a fresh two-factor code too). **Turn real money off** needs
nothing more. Without `--strategy`, `live enable` and `live disable` work on the current
strategy.

A broker ref whose account is `live` (or starts with `live-`, such as `alpaca:live-ira`) opens
the broker's real-money account. Until `live enable`, every order there is blocked. After it:

- **Caps of its own.** Each order is at most $1,000 and the account places at most 5 a day,
  on top of everything in `risk.toml`. Set them with `--max-order` (up to $25,000) and
  `--max-orders-per-day` (up to 50). The agent sizes trades to them.
- **Only that strategy.** Turning it on for one strategy turns it on for no other, even one
  on the same account: each asks for its own confirm and has its own caps. risk.toml and the
  daily order count stay shared: every strategy's orders on the account count toward the
  day's cap. Moving a strategy off the account, or archiving it, turns real money off for
  it, and a new strategy never inherits it from an archived one of the same name.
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
opentrader connect schwab:live         # app key + secret, then a browser sign-in
opentrader live enable schwab:live     # pick the account by typing its number
opentrader chat --broker schwab:live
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
opentrader chat --broker ibkr:paper   # IB Gateway paper on port 4002
opentrader connect ibkr:paper         # optional: save a port, host, client id or account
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

`connect` asks for each setting the way the connector describes it: secrets hidden as you
type, a whole number where one is needed, the choices when there are a few (Alpaca's feed is
`iex` or `sip`), and the default an empty answer takes. The web UI's Settings → Connectors
draws the same form for each account the UI uses, checks the keys with one real call before
saving them, and has **Test**: keys that stop working (revoked at the broker, say) mark the
account as needing sign-in again, with the form open. A live account takes keys there only
once `opentrader live enable` is on for it.
