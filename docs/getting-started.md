# Getting started

## Install

```shell
uv tool install --python 3.12 opentrader   # or: pipx install --python 3.12 opentrader
```

That installs opentrader with every connector. It needs Python 3.11 or newer; uv downloads 3.12
if you don't have it. From a clone of this repository, `uv sync`
installs the same, and every command runs as `uv run opentrader ...`.

## Set up

```shell
opentrader setup
```

Setup picks a model and checks everything with one real call each. For the model, it uses an
API key that's already set, a model Ollama is serving on your computer, or a key you paste,
which goes to the OS keychain. It then checks the model, the paper account and a quote. Your
pick is saved to `~/.opentrader/settings.toml`, so every command uses it. Variables you set in
the environment still win.

### Starter kits

Setup's second step offers a starter kit: a desk for one way of trading, so you don't have to
put the parts together yourself.

| Kit | What you get |
|---|---|
| `learn-paper` | The built-in simulator with $100,000, the swing playbook. Nothing to sign up for. |
| `swing-alpaca` | An Alpaca paper account, the swing playbook, a review of open positions every Friday. |
| `options-wheel` | Alpaca paper, the wheel playbook and watchlist, a Monday check for the next put or call. |
| `follow-discord` | Calls from a Discord channel become tickets in your inbox, checked by the swing playbook. |

A kit saves its account and playbook as defaults in settings.toml, puts the plugins it uses on
this desk, and adds its automations as jobs in automation.toml. It never writes your risk
limits, keys, standing rules or live settings. What it still needs from you is its readiness
checklist, each item worked out from your files and keychain, with the command that does it:

```shell
opentrader kits                     # every kit, and your kit's checklist
opentrader kits use options-wheel   # set one up, or switch
opentrader setup --kit swing-alpaca # or --no-kit for the built-in paper account only
```

`opentrader doctor` ends with the same checklist, and the web UI shows it on Get started, with
a Use this kit button for each kit.

To use a model without setup, export its key and name it:

```shell
export ANTHROPIC_API_KEY=...        # or OPENAI_API_KEY with --model openai:<model>
opentrader chat                     # default model: anthropic:claude-sonnet-5-5
```

## Check it

Before trading, `opentrader doctor` checks each piece with one real call: the risk
file, the keychain, the journal, the broker account, a quote (and how old it is) and the
model, including whether it calls tools. It exits 1 if anything fails. Add `--skip-model` to
save the model call, or the same `--model`, `--broker` and `--data` you give `chat`.

Then `opentrader smoke --broker alpaca:paper` tries a real round trip on a paper account.
It places a one-share limit buy and a bracket buy for SPY, a little under the market so they
rest, through the same risk checks as any order. It finds each one at the broker and in the
journal, then cancels it. Last, it asks the model for SPY's price and checks that it looked
the quote up with a tool. It refuses a live account, leaves nothing open, and keeps its
journal in memory so the test orders stay out of your results. `--symbol` changes the stock
and `--skip-model` skips the model turn. If an order fills before it is canceled, it is one
paper share, and the output says so.

## A local model

To run a local model with [Ollama](https://ollama.com) instead, with no API key, pick one that
supports tool calling:

```shell
ollama pull qwen3:8b
opentrader chat --model ollama:qwen3:8b    # OLLAMA_API_URL if Ollama runs elsewhere
```

## Your first trade

The agent reads quotes and price history, checks a simulated paper account (starting with
$100,000), sizes positions and computes reward-to-risk. It can also propose orders: each
proposal runs the risk checks first, and if they pass you get a ticket to approve:

```text
  Order ticket t-2c0d420a2f (paper account paper:main)
    BUY 40 AAPL market, about $9,260.00 at 231.5
    Protected by: stop-loss 226 (loses about $220.00), take-profit 245; good until canceled
    Why: Holding above 230 support
    Risk checks: all 17 passed
  Place this order? [y/N]
```

Nothing is placed without your yes, unless a [standing rule](risk.md#standing-approval-rules) you added covers it. A
blocked proposal goes back to the agent with the reason, so it can adjust or stop.

Give the agent a stop and a target ("buy 40 AAPL, stop 226, target 245") and the buy goes in
as a bracket: once it fills, the broker holds a sell stop at 226 and a sell limit at 245, and
when one fills the other is canceled. Both stay until canceled, so the position is protected
after you close the chat. The agent can also put a sell stop under shares you already hold.
The paper simulator and Alpaca both support this.

## Options

| Option | Default | What it does |
| --- | --- | --- |
| `--model` / `OPENTRADER_MODEL` | the playbook's model, else `anthropic:claude-sonnet-5-5` | Any [aisuite](https://github.com/andrewyng/aisuite) `provider:model` string |
| `--playbook` / `OPENTRADER_PLAYBOOK` | none | A persona with its own skills and tighter limits, such as `swing` |
| `--broker` / `OPENTRADER_BROKER` | `paper` | `paper` (the built-in simulator) or `alpaca:paper` |
| `--data` / `OPENTRADER_DATA` | the broker's data, else `yfinance` | Market data connector: `yfinance` (delayed, personal use), `csv` or `alpaca` |
| `--data-dir` | | Folder of `<SYMBOL>.csv` files (`date,open,high,low,close,volume`) for `--data csv` |
| `--paper-state` | `~/.opentrader/paper.json` | Where the paper account is kept; `""` keeps it in memory |
| `--risk` / `OPENTRADER_RISK` | `~/.opentrader/risk.toml` | Risk limits; defaults apply when the file is missing |
| `--journal` / `OPENTRADER_JOURNAL` | `~/.opentrader/journal.db` | The SQLite journal; `""` keeps it in memory |
| `--token-budget` / `OPENTRADER_TOKEN_BUDGET` | 2,000,000 | Ends the chat once the model has used this many tokens; `0` for no limit |
| `--reviewer` | `[reviewer] model` in risk.toml | A second model that reads each ticket first (see [The reviewer](risk.md#the-reviewer)); also on `run` and `ui` |

`OPENTRADER_HOME` moves the whole `~/.opentrader` folder.

Long chats stay in bounds: once the conversation passes about 50,000 tokens, the oldest
exchanges are dropped (the journal keeps everything). Providers that do not report token use,
such as some local models, are not counted against the budget. Every model call is also
recorded in the journal, and usage.toml can cap a month's use (see
[Model usage and monthly caps](self-hosting.md#model-usage-and-monthly-caps)).
