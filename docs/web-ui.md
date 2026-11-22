# The web UI

`opentrader ui` opens the desk in your browser, laid out like a chat app: pages on the left,
the open page in the middle, and a chat with the agent on the right. The pages show the
account, positions with P&L, open orders, the inbox with Approve and Decline buttons, signals
(and a form to queue one), the journal, the report and Settings. It also runs the
signal loop (`opentrader run`, with the same settings) in the background, so signals from
your sources turn into inbox tickets without a second terminal; its output is on the
Activity page, where you can stop and start it:

```shell
export OPENTRADER_JOURNAL=~/.opentrader/journal.db
opentrader ui --broker alpaca:paper --model ollama:qwen3.5   # opens 127.0.0.1:8700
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
up again after a restart; the model, playbook and team can be changed from the chat's header
(`--team` sets the one a new chat starts with).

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
  turned off here but not back on. Real money itself is turned on per strategy, from the
  strategy's page (type the account number) or `opentrader live enable`; this page lists
  where it is on.
- **Model usage** shows this month's model calls and tokens by model and by where they came
  from, the estimated cost for priced models and what's left of the cap, and sets the monthly
  cap and warning in usage.toml (not with `OPENTRADER_HOSTED=1`: then the cap is the host's).

- **Playbooks, skills and packs** lists every playbook, skill and team and where each comes
  from, checks a pack from a link before installing it, and removes installed packs (see
  [Sharing them as packs](playbooks-and-teams.md#sharing-them-as-packs)).
- **Connectors** shows how each account the UI uses is connected (signed in, keys and where
  they come from, needs sign-in again, or not at all), with a form for its keys, **Test**,
  **Connect with Alpaca** and **Disconnect** (see [Connectors](brokers.md#connectors) and
  [Connect with Alpaca](brokers.md#connect-with-alpaca-no-keys-to-copy)). The page that Alpaca sends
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
[Run it on your own server](self-hosting.md#run-it-on-your-own-server)). It listens on 127.0.0.1, and only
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
