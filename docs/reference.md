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
| `opentrader plugins enable ID` / `disable ID` | Puts a plugin on this desk or takes it off (see below) |
| `opentrader plugins new NAME` / `check [PATH]` / `pack [PATH]` | The plugin kit, for writing your own: see [Writing a plugin](writing-a-plugin.md) |
| `opentrader strategy` | Your strategies; `new NAME [--template KIT]`, `use NAME`, `show [NAME]` (see [Strategies](#strategies)) |
| `opentrader kits` | Starter kits and your kit's readiness checklist; `show NAME`, `use NAME` sets one up |
| `opentrader commands` | Lists the `/commands` you can type in chat |
| `opentrader watchlists [NAME]` | Lists your watchlists, or one with its symbols |
| `opentrader automations` | Lists the automations on this desk; `add NAME [--at HH:MM] [--days D] [--name JOB]` writes one into automation.toml as a job, `remove JOB` takes it out |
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

### Strategies

A strategy is one way you trade: its own account, playbook, plugins on, schedule
(`automation.toml`) and chats. The one you have is `main`, which is the opentrader home
itself, so nothing moves on disk. Each new one is a folder:

```bash
opentrader strategy new wheel --template options-wheel   # starts on paper money
opentrader strategy use wheel     # commands work on it from now on
opentrader --strategy main inbox  # or pick one for a single command (env OPENTRADER_STRATEGY)
opentrader strategy list
```

Every strategy shares your keys, `risk.toml` and its caps, installed plugins and packs, your
playbooks and watchlists, and one journal, where each entry carries its strategy. A
strategy's inbox, signals, jobs and alerts are its own; risk checks count every strategy's
orders. `opentrader run` runs one loop per strategy, each line marked with its name (a
`--webhook` is main's); `--strategy NAME run` runs just one. `opentrader ui` shows the strategy
commands work on. A chat source (a Telegram or Discord channel) belongs in one strategy's
`automation.toml`.

### Plugins on this desk

`~/.opentrader/desk.toml` lists the plugins on this desk. Without the file every installed
plugin is on. The first `opentrader plugins disable ID` (or Take off this desk in the
Marketplace) writes it with everything that is installed, minus that plugin:

```toml
plugins = ["alpaca", "csv", "email", "paper", "starter", "yfinance"]
```

Once the file exists, only the plugins it lists load. A connector package you install later
stays off, and its code never runs, until you add it with `opentrader plugins enable ID` or
Add to this desk. A plugin that is off isn't imported at all: its connectors don't open (the
error names the command that turns it on) and its playbooks, skills and teams aren't offered.
Your own files (Yours) are always on. A desk file that can't be read stops commands that load
plugins with an error, rather than turning everything on. Changes apply to sessions started
after them; restart `opentrader ui` or `opentrader run` to pick them up. In hosted mode the
Marketplace shows the command instead of the button, so only the operator changes the desk.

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
