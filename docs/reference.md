# Other commands and choosing a model

## Other commands

| Command | What it does |
| --- | --- |
| `opentrader setup` | Start here: picks a model, checks it with the paper account and a quote, and saves the pick (see [Getting started](getting-started.md#set-up)) |
| `opentrader mcp` | Lists MCP servers and their tools; `add`, `login`, `logout`, `secret` and `call` (see [MCP servers](mcp.md)) |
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
| `opentrader teams` | Lists installed teams with their roles, models and tools |
| `opentrader plugins [info ID]` | Lists every plugin (what ships with opentrader, connector packages, packs, your own files), what each brings and what it can do |
| `opentrader pack` | Share playbooks, skills and teams: `export`, `show`, `install`, `list`, `remove` |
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
[packages/opentrader-evals](../packages/opentrader-evals/README.md) for what each scenario
checks and how to write your own.
