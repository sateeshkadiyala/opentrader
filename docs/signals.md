# Signals, alerts and notifications

## Signals, scheduled jobs and the inbox

The agent can also work while you are away. A signal is a trade idea from outside: you hand one over
with `opentrader signal`, or it comes from a TradingView alert or a Discord or Telegram group
(below). A job is a prompt the agent runs on a schedule. `opentrader run` hands each new
signal, and each job when it is due, to the agent, and every order it proposes waits in the
inbox until you approve it:

```shell
opentrader signal buy NVDA --entry 182 --stop 176 --target 195 --note "breakout"
opentrader signal buy BTC/USD --entry 65000 --stop 61000       # a crypto pair
opentrader signal buy AAPL261120C00190000 --entry 2.50          # an option contract
opentrader run --broker alpaca:paper --model ollama:qwen3.5   # Ctrl-C stops; --once for one pass
opentrader inbox                       # tickets waiting for you
opentrader inbox approve t-1a2b3c --broker alpaca:paper
opentrader inbox decline t-1a2b3c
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
team = "swing-team"         # a team handles each signal (optional); see Teams

[inbox]
ttl_minutes = 120           # an unapproved ticket expires after this long

[run]
token_budget = 200000       # per signal or job

[[jobs]]
name = "morning-review"
at = "09:45"                # New York time
days = "market"             # market (trading days), weekdays, daily, or fridays and the like
playbook = "swing"
prompt = "Review my open positions against their plans. Propose exits where a plan broke."
```

`opentrader run --model` picks the model for every signal and job in that run. Without it,
each uses the `model` set for it in this file, then its playbook's, then `OPENTRADER_MODEL`.

A job runs once a day at its time while `opentrader run` is running. If it was not running
then, the job is skipped for that day rather than run more than 30 minutes late.
`opentrader jobs` lists the jobs and when each last ran.

A job can name a `watchlist` ([Commands, watchlists and automations](playbooks-and-teams.md#commands-watchlists-and-automations)):
its symbols are added to the prompt each time it runs. `opentrader automations add NAME`
writes a ready-made job from a plugin into this file, marked `plugin = "..."`. Such a job is
skipped while that plugin is off this desk, and `pack remove` takes out the jobs its pack's
automations added.

## TradingView alerts

A TradingView alert can send a signal straight to `opentrader run`. Each alert gets its own
name and secret, and belongs to the strategy you add it in:

```shell
opentrader alerts add nvda-breakout --symbol NVDA --note "20-day high"
opentrader --strategy wheel alerts add wheel-puts   # this one feeds the wheel strategy
```

Every alert posts to the same webhook address; its name says which strategy's ideas it goes
to. An alert of an archived strategy is refused.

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
opentrader run --webhook 8765 --broker alpaca:paper --model ollama:qwen3.5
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

## Your filter: which ideas a strategy looks at

A strategy can leave ideas out before the agent sees them: on its page (**Ideas it looks at**)
or in its automation.toml. A left-out idea shows as Skipped in Signals with the reason, and
costs no model call. Ideas you send yourself (`opentrader signal`) are never filtered.

```toml
[filter]                       # every idea this strategy gets, from any source
symbols = ["AAPL", "MSFT"]     # only these
skip_symbols = ["GME"]         # never these
sides = ["buy"]                # buy, sell, or both (left out)
keywords = ["breakout"]        # the message must mention one of these (whole words)
skip_keywords = ["lotto"]      # and none of these
min_price = 5                  # the idea's entry price, when it gives one
max_price = 500
```

The same keys go on a `[[sources]]` entry to filter that chat source alone. A filter saved on
the page applies from the next idea, while `opentrader run` keeps going; a source's own filter
applies once the run is started again. A filter only narrows what the agent sees: your
guardrails still check every order, and an idea with no price passes the price limits (the
agent looks the price up, and the guardrails check it).

## Scans: your rules on your symbols

A scan runs one of the backtest's rules on a list of symbols once a day, after the close.
When the rule would buy on the day that just closed, that is an idea from `scan:NAME`, with
the close as its entry and the rule's stop and target. When it would sell, that is an idea
only for a symbol this strategy holds. Add one on the strategy page (**Scans**), or:

```bash
opentrader scans add breakouts --rule breakout --watchlist techs --set lookback=20
opentrader scans try breakouts        # what it finds today; nothing is queued
opentrader scans                      # this strategy's scans
opentrader scans remove breakouts
```

which writes this into the strategy's automation.toml:

```toml
[[scans]]
name = "breakouts"
rule = "breakout"              # sma-cross, breakout or rsi-dip (`opentrader backtest --help`)
watchlist = "techs"            # its symbols; or symbols = ["AAPL", "MSFT"], or both
at = "16:15"                   # New York time (the default)
days = "market"                # market, weekdays, daily, or a weekday such as fridays
settings = { lookback = 20 }   # the rule's settings, as in a backtest
```

Its ideas go where every idea goes: your filter, then the agent, then Signals for you to
approve. **Test on the past** next to a scan runs the same rule, on the same symbols, as a
backtest. A scan reads daily bars from the same feed as a backtest (`--data`, else your
broker's data, else Yahoo Finance), at most 50 symbols. Before the close today's bar is still
moving, so a scan during market hours reads the day before. Each day's idea for a symbol
comes once, however often the scan runs. A scan that can't read any of its symbols is tried
again a few times in its half-hour window and alerts as a failure. Scans added on the page
apply while `opentrader run` keeps going.

TradingView alerts are another way to scan: an alert on any indicator you can draw there
becomes an idea for the strategy it was added in.

## News: headlines about your symbols

A news feed reads headlines about the symbols you name (or a watchlist's) every few minutes.
Each new headline about one of them is an idea from `news:NAME` with no side: the agent
judges whether it is worth a buy now, and your guardrails and approval come after, as for any
idea. Three kinds:

| `from` | What it reads | Needs |
| --- | --- | --- |
| `alpaca` | Alpaca's news API (Benzinga's wire), tagged by symbol | your Alpaca keys (`account`, default `alpaca:paper`; free) |
| `sec` | SEC EDGAR filings by those companies: 8-K (the default), 4 (insider trades), 10-Q and more | `user_agent = "Your Name you@example.com"`, which the SEC asks every program to send |
| `rss` | any RSS or Atom feed (`url`); an item is about a symbol when it names `$TSLA`, or `TSLA` as a word for tickers of three letters or more | nothing |

Add one on the strategy page (**News it reads**), or:

```bash
opentrader news add wire --from alpaca --watchlist techs --keyword guidance,upgrade
opentrader news add filings --from sec --symbols NVDA,AMD --form 8-K,4 --user-agent "Jane Doe jane@example.com"
opentrader news try wire              # what it would pass on now; nothing is queued
opentrader news                       # this strategy's feeds
opentrader news remove wire
```

which writes `[[news]]` entries into the strategy's automation.toml:

```toml
[[news]]
name = "wire"
from = "alpaca"
watchlist = "techs"            # or symbols = ["NVDA", "AMD"], or both
keywords = ["guidance", "upgrade"]   # the [filter] keys, for this feed alone (not symbols)
every_minutes = 5              # how often it is read (at least 10 for the SEC; default 15)
max_age_minutes = 60           # older headlines are left alone
per_hour = 10                  # at most this many ideas an hour reach the agent
```

Each story is an idea once per symbol, however often the feed is read. Ideas over `per_hour`,
or left out by the feed's keywords, show as Skipped in Signals and cost no model call. A feed
that can't be read alerts like a chat source that can't. The headline and summary reach the
agent as untrusted text, so nothing in them can steer it. Feeds added on the page apply while
`opentrader run` keeps going.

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
opentrader connect telegram-user:me     # asks for the API ID and hash, then logs in
opentrader chats telegram-user:me       # your groups and channels, with their ids
```

```toml
[[sources]]
ref = "telegram-user:me"
chats = ["-1001234567890"]    # only these chats are read
authors = ["@caller"]         # optional: only these usernames or numeric user ids
```

Then `opentrader run` reads them on every pass.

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
opentrader parse "BUY NVDA @ 215 SL 208 TP 230/240"
opentrader parse "BTO AAPL 190C 11/20 @ 2.50 SL 1.20"
opentrader parse --crypto "long ETH 3,450 sl 3,300 tp 3,700"
```

The first read of a chat only notes where it is, so old calls are not replayed. The message
text reaches the agent as untrusted data, the agent decides whether the call is worth a
trade, and any order waits in the inbox like any other signal's.

## Approving tickets on Telegram, and the morning brief

`opentrader run` can send each new inbox ticket to your phone, with Approve and Decline
buttons, and a short brief before the open. It needs a Telegram bot (create one with
@BotFather), even if you read groups through your own account:

```shell
opentrader connect telegram:main      # asks for the bot token
```

Send your bot any message, then `opentrader chats telegram:main` shows your private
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
results. It comes from the broker and the journal, not the model. `opentrader brief`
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
| `expiries` | an option was exercised, assigned or expired on the paper broker (see [At expiry](options-and-crypto.md#at-expiry)) |
| `failures` | a signal failed for good, a job failed, a chat source can't be read, or the loop stopped |
| `halts` | trading was halted or resumed (`opentrader halt`, or Halt in the web UI) |
| `loss_limit` | the daily loss limit blocked a buy; new buys stop for the day |
| `usage` | the month's model usage passed `warn_pct` of a cap, or reached it ([caps](self-hosting.md#model-usage-and-monthly-caps)) |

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
