# Playbooks, skills and teams

## Playbooks and skills

A **playbook** is a trading persona: instructions for one style of trading, the skills it uses,
and risk limits that can only be tighter than yours. A **skill** is a `SKILL.md` file of
instructions for one task. Only each skill's name and description go into the prompt; the
agent loads the full text when a task calls for it.

```shell
opentrader playbooks                       # swing is built in
opentrader skills                          # position-sizing and trade-plan are built in
opentrader chat --playbook swing
opentrader risk --playbook swing           # the limits as the playbook tightens them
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

A pack is a .zip of playbooks, skills and teams, so a trader can hand theirs to someone else:

```bash
opentrader pack export my-swing --team swing-team --playbook breakout -o my-swing.zip
opentrader pack show https://example.com/my-swing.zip     # what it holds; installs nothing
opentrader pack install my-swing.zip                      # shows it again, then asks
opentrader pack list
opentrader pack remove my-swing
```

A team brings its playbook, and a playbook the skills it names (built-in ones stay out:
everyone has them). Nothing in a pack runs as code, except an MCP server that starts a
program (see [MCP servers from a pack](mcp.md#mcp-servers-from-a-pack)). A playbook's risk limits can only
tighten yours, a skill is text the agent reads, and a team's specialists only get read-only
tools. Words can still steer the agent, so `show` lays out each item (risk limits, tools,
models, files) and lists lines worth reading first: links, and anything that tries to
override instructions or asks for keys.

Before anything is written, a pack is checked:
- It may hold only `pack.toml`, `playbooks/`, `skills/`, `teams/`, `mcp/`, `commands/`,
  `watchlists/` and `automations/`.
- Only text files (Markdown, text, CSV, JSON, TOML, YAML), with no links, hidden files or
  paths that climb out.
- At most 200 files and 2 MB.
- Every item must load the way opentrader loads it.

Links must be https. Installing never overwrites a playbook, skill or team of yours unless
you pass `--replace`; one with a built-in's name shadows it without touching it.
`--replace` is permanent: what it installs over isn't kept. `~/.opentrader/packs.toml`
records each file a pack put in, so `remove` takes out exactly those (and the jobs its
automations added to automation.toml), and keeps any you changed or added since.

A pack can be a new version of one you have, or replace a built-in playbook. Each playbook
only tightens your risk.toml, but a new one can still let more through than the one you use
now: a higher position limit, a stop-loss no longer required, more tools, or a team role with
more tools. Install lists each of those (worked out with your risk.toml, so a limit
risk.toml already caps doesn't count) and asks first. `--yes` alone won't install it; add
`--allow-looser` once you've read the list. The web UI wants a box ticked, and on a server
a fresh code too. The web UI has the same thing under Settings → Playbooks, skills and packs: paste a
link to check a pack, install it, or remove one.

## Commands, watchlists and automations

Three more kinds of plain text, in `~/.opentrader` or in a pack. None of them is code, and
none can place an order: what they start goes through the same agent, risk limits and
approvals as anything you type.

- **A command** is `commands/NAME.md`: front matter with a `description` (and optionally an
  `args` hint and a `watchlist`), then the prompt. Type `/NAME words` in chat and the prompt
  goes in its place, with `{args}` replaced by your words (or your words added at the end).
  `/help` lists them. opentrader comes with `/brief` and `/review SYMBOL`.
- **A watchlist** is `watchlists/NAME.toml`: a `description` and `symbols = ["AAPL", "MSFT"]`.
  The agent reads it with its `get_watchlist` tool; a command or a job can name one, and its
  symbols are added to the prompt.
- **An automation** is `automations/NAME.toml`: a job ready to add, with `description`, `at`,
  `days`, `prompt`, and optionally `playbook` and `watchlist` (no `model`: that's yours to
  pick). It does nothing until you add it with `opentrader automations add NAME` or Add
  automation on its plugin's page in the Marketplace, which writes a `[[jobs]]` entry into
  automation.toml (you can change its time and days, and edit it after). opentrader comes with
  `friday-review`.

```markdown
---
description: Scan my techs for breakouts
watchlist: techs
---
Which of these are breaking out of a base today: {watchlist}? Only list setups; don't
propose orders.
```

A plugin's commands, watchlists and automations follow the desk like the rest of it: off,
none of them load, and the jobs its automations added are skipped.

## Teams

A **team** is a small group of agents. You talk to its **lead trader**, the only one that can
propose orders. Before deciding, the lead can consult the team's **specialists**, by default a
researcher and a risk manager, each with its own model, instructions and read-only tools:

```shell
opentrader teams                          # swing-team is built in
opentrader chat --team swing-team
opentrader doctor --team swing-team       # one call to each role's model
```

The lead gets one tool per role, `ask_researcher(question)` and `ask_risk(question)`. A
consult runs that specialist as its own short agent loop with only its tools, and its answer
comes back to the lead as the tool's result. Specialists never see your conversation, never
get `propose_order`, `cancel_order` or any MCP tool, and can't consult each other. Every
order still goes through the order gate: the risk checks, the reviewer, your approval and the
live-trading safeguards are the same as without a team.

A team is a TOML file in `~/.opentrader/teams/<name>.toml`; yours replace built-in ones with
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
instructions = "You are the team's risk manager. Read the account, positions and limits ..."
tools = ["get_account", "get_positions", "get_orders", "get_risk_limits", "get_trade_results",
         "position_size"]
```

A role's `tools` come from the read-only ones: `get_quote`, `get_bars`,
`get_option_expirations`, `get_option_chain`, `get_account`, `get_positions`, `get_orders`,
`get_risk_limits`, `get_trade_results`, `position_size`, `risk_reward`, `backtest`,
`load_skill` and `read_skill_file`. A file that gives a role an order tool, an `ask_` tool or
an MCP tool doesn't load, and `opentrader teams` says why. `--model` and `--playbook` on the
command line win over the team's own.

Limits keep a team from running away: at most 4 consults per message (or signal), 6 steps
per consult, and 2 minutes per consult (5 for Ollama models). Every specialist's tokens count
against the session's `--token-budget`. A specialist that fails or runs out of time returns a
short error to the lead, which carries on without it. Its answer reaches the lead fenced as
data, like the reviewer's inputs, since it may quote signals or tool text that strangers wrote.

Each consult is in the journal as a `team_consult` event (who was asked what, the answer, the
tools it used, how long it took and its tokens). Orders proposed in a team session carry the
team's name, and `opentrader report` (and the UI's Results page) adds a "by team" breakdown.
For unattended signals, set `team = "swing-team"` under `[signals]` in automation.toml; the
team's tickets still only wait in the inbox. In the web UI, pick a team beside the model and
playbook in the chat's header; each consult shows in the chat as a folded card with the role,
the question, the answer and the tools it used.

Teams used to be called desks, and the old names still work: `--desk`, `opentrader desks`,
files in `~/.opentrader/desks/`, `desk =` under `[signals]`, packs with a `desks/` folder, and
`swing-desk` for the built-in team. Older journals and saved chats read as before.
