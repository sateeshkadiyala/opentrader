# opentrader architecture

opentrader is a local-first Python agent harness for traders, built on
[aisuite](https://github.com/andrewyng/aisuite) for model access. Every broker, data feed and
signal source plugs in through a small set of typed ports. The model reasons and proposes;
deterministic code checks risk, and a human (or a rule they set) approves before any order
reaches a broker.

## Design goals

- **Pluggable everywhere.** Models, brokers, market data, signals, charting, notifiers and
  playbooks are plugins discovered by entry point. The core never imports a vendor SDK.
- **One trading vocabulary.** `Instrument`, `Quote`, `Bar`, `Order`, `Position`, `Fill` and
  `Signal` look the same whichever broker or feed produced them, the way aisuite makes every
  LLM look like one chat API.
- **Safety is architecture, not a prompt.** Orders pass a risk engine and an approval gate the
  agent cannot bypass. Paper mode is the default, and there is a kill switch.
- **Start bare, grow by adding packages.** Phase 0 is an agent loop, a CLI, one data feed and a
  simulated paper broker. Everything after it is a new plugin, not a rewrite.

What we borrow: from **aisuite**, `provider:model` routing, the provider interface, tool schemas
generated from Python signatures, tool policies and MCP support. From
[**openworker**](https://github.com/andrewyng/openworker), a runtime-owned agent loop,
permission tiers with hard floors, an audit trail with approval provenance, data-driven
connector descriptors, personas with SKILL.md skills, scheduled automations, and inbound events
that start sessions.

## Layers

Dependencies point one way: surfaces call the runtime, the runtime calls core services, core
services talk to ports, and plugins implement ports.

```text
Surfaces        CLI (phase 0) · web UI / local API · chat notifiers · signal webhooks
                  │ requests, signals
Runtime         engine (agent loop) · playbooks and skills · scheduler and event bus
                  │ tool calls
Core services   governance (risk + approvals) · tool registry · model gateway · journal
                  │ reads through generated tools;  orders only after approval
Ports           broker · market data · signals · research · charting · notifier
                  │ implemented by plugins
Adapters        paper sim, Alpaca, IBKR · Polygon, broker feeds · TradingView, Discord,
                Telegram · news, EDGAR · chart rendering, Pine Script · Telegram, Slack, email
```

## Core components and plugin contracts

Every extension point is a small Python `Protocol` in `opentrader.core`. A plugin is any
installed package that registers an implementation under an entry-point group.

| Component | Responsibility | Entry-point group |
| --- | --- | --- |
| Engine | Owns the agent loop: build context, call the model, route tool calls through governance, record every step | none |
| Model gateway | Wraps aisuite: `provider:model` routing, capabilities, token and cost tracking | `opentrader.models` |
| Tool registry | Turns Python functions into tool schemas tagged with a risk tier | `opentrader.tools` |
| Connector registry | Discovers adapters, validates credentials, exposes each port as tools | `opentrader.connectors` |
| Governance | Permission tiers, risk engine, approvals, kill switch | `opentrader.risk_rules` |
| Journal | Append-only SQLite record of proposals, checks, approvals, orders, fills and model calls | `opentrader.sinks` |
| Playbooks | Desk personas plus SKILL.md skills loaded on demand | `opentrader.playbooks` |
| Event bus and scheduler | Signals, alerts and schedules that start or wake a session | `opentrader.triggers` |
| Surfaces | CLI first, later a local API, web UI and chat notifiers | `opentrader.surfaces`, `opentrader.notifiers` |

Two rules keep this decoupled:

1. `BrokerPort.submit` accepts only an `ApprovedOrder`, a type only the governance layer can
   issue, so no tool or plugin can place an order around the gate.
2. The agent never calls port methods directly. The connector registry generates tools from
   them and tags each with a tier, so a new adapter gets tools for free.

Connectors are addressed the way aisuite addresses models: `alpaca:paper`, `ibkr:main`,
`polygon`, `tradingview`. The account label is part of every order and journal row.

## Connector families

| Port | What the agent gets | Direction | First candidates |
| --- | --- | --- | --- |
| Broker | Account, positions, orders; propose and cancel orders | Read and gated write | Built-in paper simulator, Alpaca, then Interactive Brokers, Schwab, Tradier; crypto via CCXT |
| Market data | Quotes, bars, option chains, streaming | Read | Broker feeds, Polygon, Alpha Vantage |
| Signals | Signals that wake a playbook | Inbound | TradingView alert webhooks, Discord and Telegram trading groups, an indicator engine, screeners |
| Research | News, filings, earnings and economic calendars | Read | News APIs, SEC EDGAR, an economic calendar feed |
| Charting | Render or annotate charts; write Pine Script for the user to paste | Outbound | Local rendering first; TradingView as a Pine Script target |
| Notifier | Briefs, alerts, approval requests | Outbound, with approve and deny replies | Terminal, then Telegram, Slack, Discord, email |

The candidates are a starting list, not yet checked against each vendor's current API terms.

**TradingView** fits as an inbound signal source, since its alerts can POST to a webhook URL,
and as a target for generated Pine Script. The webhook receiver authenticates each alert with a
per-alert secret and turns the payload into a `Signal`.

**Discord and Telegram groups** are signal sources too. An extraction step turns a free-text
call ("long NVDA above 140, stop 132") into a structured `Signal` with its source, author and
original message. Anyone in a group can post, so these signals are untrusted: they can open a
ticket, never approve one, and the journal tracks each source's hit rate. Discord is read only
through a bot added to the server, because its terms forbid automating a user account.

Anything with an **MCP server** plugs in through a generic MCP bridge built on aisuite's MCP
client. Bridged tools default to the highest risk tier until the user classifies them.

## Safety and risk model

```text
agent proposes order ──> risk checks pass? ──yes──> approved? ──yes──> broker submits ApprovedOrder ──> fills to journal
                               │ no                    │ no
                               └────────> reason back to the agent (adjust or stop)
```

Every tool has one of four tiers, set in code, never by the model:

| Tier | Examples | Default handling |
| --- | --- | --- |
| Read | Quotes, bars, positions, news | Runs without asking |
| Analyze | Indicators, position sizing, backtests | Runs without asking |
| Notify | Briefs and alerts to the user's own channels | Runs to configured destinations only |
| Trade | Propose, modify or cancel an order; change a standing rule | Risk engine, then approval |

The **risk engine** is plain code with a config file. Its checks are: kill switch, account mode
(paper unless live is enabled per account), symbol and asset-class allowlist, market hours,
maximum order notional, maximum position size as a share of equity, maximum open positions,
maximum daily loss and order count, buying power, duplicate orders, and a price sanity band
against the latest quote. Plugins can add rules but cannot remove the built-in ones.

**Approval** follows a ladder. By default each order shows a ticket and waits for the user. A
user can write a standing rule, such as "paper account, under $500, from the swing playbook",
which is visible, logged and revocable. Some actions are hard floors that no rule can lower:
the first live order on a new account, raising gross exposure above a ceiling, turning off the
kill switch, and changing risk limits. Unattended runs never approve their own orders: their
tickets wait in an inbox.

Credentials live in the OS keychain and never enter the model's context. Text from news,
webhooks and chat groups is wrapped as untrusted data. The **journal** ties each model call,
proposal, check result, approval, broker order and fill together, so "why did I buy this"
always has an answer.

## Repository layout

```text
packages/
  opentrader-core/        pip install opentrader
    src/opentrader/
      core/               domain models, ports, the ApprovedOrder type
      connectors/         descriptors, registry, port-to-tool generation, MCP bridge
      models/             model gateway over aisuite
      tools/              tool registry, tiers, built-in analysis tools
      runtime/            engine loop, sessions
      governance/         risk engine, approvals, kill switch          (phase 0, step 4)
      journal/            SQLite journal                               (phase 0, step 4)
  opentrader-alpaca/      broker + market data plugin                  (phase 1)
  opentrader-tradingview/ signal plugin                                (phase 2)
docs/
```

A plugin registers itself in its `pyproject.toml`:

```toml
[project.entry-points."opentrader.connectors"]
alpaca = "opentrader_alpaca:AlpacaConnector"
```

A shared contract test suite keeps the ports honest. Every broker adapter must pass the same
tests as the paper broker (submit, partial fill, cancel, reject, reconnect).

## Roadmap

Phases are ordered, not dated. Each one starts when the gate before it is met.

| Phase | Scope | Gate to the next phase |
| --- | --- | --- |
| 0. Bare bones | aisuite agent loop, CLI, one data feed, paper broker simulator, order ticket and journal | A paper order works end to end with approval |
| 1. First broker | Plugin SDK, contract tests, Alpaca paper, risk engine v1, playbooks and skills | The simulator and Alpaca pass the contract tests |
| 2. Signals | TradingView alerts, Discord and Telegram groups, indicator engine, scheduler and inbox, Telegram approvals, morning brief | A webhook becomes a ticket without a session open |
| 3. Breadth | IBKR, Schwab, options, crypto, MCP bridge, backtesting, web UI | Journal reviewed; live trading opt-in per account |
| 4. Desks | Multi-agent desks, reviewer model, standing rules, more notifiers, hosted option | |

Phase 0 deliberately includes the risk gate and journal. Adding safety later to an order path
that already works is the expensive mistake to avoid.

## Path to retail

The end goal is a complete ecosystem for everyday retail traders. This architecture is its
engine, not the whole product. A product layer comes after phases 0 to 2 prove the engine:

| Gap | What it takes |
| --- | --- |
| Distribution | A hosted multi-user mode with web and mobile apps and one-tap broker login, beside the local mode |
| Model cost | Bundled model access and pricing that covers it |
| Broker reach | Aggregators or read-only links where popular retail brokers lack trading APIs |
| Market data | Licensing and exchange redistribution fees for real-time quotes |
| Regulation | Legal review of personalized suggestions, auto-trading and relayed group signals, per country |
| Retail features | Education, journal with P&L and tax reports, alerts, paper challenges, a playbook marketplace |
| Honest scope | Built for swing trading, research and position management, not scalping |

## Decisions

Python 3.11+, Alpaca as the first broker, US equities then options, paper trading only through
phase 1, local-first, Apache-2.0.
