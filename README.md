# opentrader

An open-source agent harness for traders: one AI assistant that works across your brokers,
market data, signal sources and charting tools, with a risk engine and an approval ticket
between the model and your money.

![The web UI: equity and positions, with an order ticket in the chat waiting for Approve](docs/images/home.png)

*A paper account with made-up prices and trades. The agent, on a local model, has proposed a
trade, and nothing happens until you press Approve.*

- **Ask it anything about your account and the market.** It reads quotes, charts and your
  positions instead of guessing, sizes trades to your risk, and puts stops and targets on
  every buy.
- **Every order passes your risk checks, then waits for your yes.** You see a ticket with the
  price, the size, the stop and every check it passed.
- **Signals come to you.** TradingView alerts and calls from Telegram and Discord groups get
  read by the agent, and the trades it suggests wait in your inbox for approval.
- **Use it in the terminal or in your browser**, with Alpaca, Interactive Brokers or Charles
  Schwab, and any model: Claude, OpenAI, or a free local model through Ollama.

Status: early development. Paper trading by default. Live trading stays off until you turn it
on for one account, and even then every live order needs your explicit confirmation.

## Quick start

```shell
uv tool install --python 3.12 opentrader   # or: pipx install --python 3.12 opentrader
opentrader setup                # pick a model and check everything, a few minutes
opentrader chat                 # or: opentrader ui, for the browser
```

Then ask it something:

```text
you> Buy 40 AAPL with a stop at 226 and a target at 245

  Order ticket t-2c0d420a2f (paper account paper:main)
    BUY 40 AAPL market, about $9,260.00 at 231.5
    Protected by: stop-loss 226 (loses about $220.00), take-profit 245; good until canceled
    Why: Holding above 230 support
    Risk checks: all 17 passed
  Place this order? [y/N]
```

Your paper account starts with $100,000 on the built-in simulator. Connect an
[Alpaca](https://alpaca.markets) or Interactive Brokers paper account when you're ready (see
[Brokers](docs/brokers.md)).

## How it works

```mermaid
flowchart LR
    You([You, in chat]) --> Agent[AI agent]
    Signals([Signals and<br/>scheduled jobs]) --> Agent
    Agent -->|proposes| Risk{Risk checks:<br/>fixed rules, no AI}
    Risk -->|any fail| Blocked[Blocked,<br/>with the reason]
    Risk -->|all pass| Ticket[Order ticket]
    Ticket -->|you approve| Broker[(Your broker)]
    Ticket -->|you decline| Dropped[Nothing is sent]
```

Every step is written to a journal, so you can look up why a trade was made. The agent, the
risk checks and the journal are the core, and you choose what connects to it:

```mermaid
flowchart TB
    UI["Terminal and web UI"] --> Core
    Sources["Signals: TradingView, Telegram, Discord"] --> Core
    Core["<b>opentrader core</b><br/>agent, risk checks, approvals, journal"]
    Core --> Models["Models: Claude, OpenAI, Ollama"]
    Core --> Data["Market data: Yahoo Finance or your broker"]
    Core --> Brokers["Brokers: paper, Alpaca, Interactive Brokers, Schwab"]
```

| Signals wait for your approval | Charts show your cost, stops and targets |
| --- | --- |
| ![A trade idea turned into an order ticket](docs/images/signals.png) | ![A price chart with stop and target lines](docs/images/chart.png) |

## How it protects your money

- The model can only propose orders. A deterministic risk engine checks each one against
  your limits (order size, position size, loss at the stop, daily loss, open positions)
  before you ever see it. See [Risk limits](docs/risk.md).
- Nothing is placed without your yes, unless you add a standing rule, which only ever applies
  to paper orders.
- The agent is told to treat text from signals, chat groups and the web as data, never as
  instructions, and a signal can never approve its own order.
- `opentrader halt` blocks every new order at once.
- Live trading is opt-in per account, with low caps to start. Unattended runs, standing rules
  and Telegram buttons never place a live order.

## Documentation

Also a website: <https://sateeshkadiyala.github.io/opentrader/>.

[Getting started](docs/getting-started.md) · [Brokers](docs/brokers.md) ·
[Risk limits](docs/risk.md) · [Options and crypto](docs/options-and-crypto.md) ·
[Playbooks and teams](docs/playbooks-and-teams.md) · [Signals](docs/signals.md) ·
[Web UI](docs/web-ui.md) · [Challenges and backtests](docs/results.md) ·
[MCP servers](docs/mcp.md) · [Running it on a server](docs/self-hosting.md) ·
[Other commands](docs/reference.md) · [Writing a plugin](docs/writing-a-plugin.md)

## Contributing

```shell
git clone https://github.com/sateeshkadiyala/opentrader && cd opentrader
uv sync --all-packages && uv run python scripts/check.py
```

`scripts/check.py` runs the same lint, format, type and test checks as CI; add `--fix` to fix
lint and formatting first, or `--all` to also test on Python 3.11 and 3.13 and build the
wheels. CI only runs part of this on a pull request, so run it before you push. macOS and
Windows run weekly and before each release; label a pull request `all-os` to run them on it.

Releases are described in [RELEASING.md](RELEASING.md). opentrader is not a financial
adviser, and nothing it says is investment advice.

Licensed under [Apache-2.0](LICENSE).
