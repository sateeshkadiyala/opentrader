# opentrader documentation

opentrader is an open-source agent harness for traders: one AI assistant that works across
your brokers, market data and signal sources, with a risk engine and an approval ticket
between the model and your money. It trades on paper until you turn on live trading.

![The web UI: equity and positions, with an order ticket in the chat waiting for Approve](images/home.png)

*A paper account with made-up prices and trades.*

Start with [Getting started](getting-started.md): install, set up, check and make a first
paper trade.

| Page | What it covers |
| --- | --- |
| [Getting started](getting-started.md) | Install, `opentrader setup`, `doctor`, local models, a first trade, chat options |
| [Brokers and live trading](brokers.md) | Alpaca, Interactive Brokers, Charles Schwab, connecting accounts, turning on live trading |
| [Risk limits and approvals](risk.md) | risk.toml, the reviewer model, standing approval rules |
| [Options and crypto](options-and-crypto.md) | Option orders, expiry, spreads, crypto pairs and stops |
| [Playbooks, skills and teams](playbooks-and-teams.md) | Personas with tighter limits, skills, sharing packs, teams of agents |
| [Signals, alerts and notifications](signals.md) | The signal loop and inbox, TradingView, Telegram and Discord groups, notifications |
| [The web UI](web-ui.md) | `opentrader ui`: chat, charts, the desk, the journal and settings |
| [Challenges and backtests](results.md) | Paper challenges and backtesting |
| [MCP servers](mcp.md) | Tools from MCP servers, Robinhood |
| [Running it on a server](self-hosting.md) | Your own server, monthly model caps, hosting for several customers |
| [Other commands and choosing a model](reference.md) | Everything else on the command line, agent evals |
| [Writing a plugin](writing-a-plugin.md) | `opentrader plugins new`, `check` and `pack`: a broker, data feed, signal source or notifier, or a pack of playbooks and commands |
