# opentrader

An open-source agent harness for traders: one AI assistant that works across your brokers,
market data, signal sources and charting tools, with a risk engine and approval gate between
the model and your money.

Status: early development (phase 0). Paper trading only.

## Try it

```shell
uv sync --all-packages
export ANTHROPIC_API_KEY=...        # or OPENAI_API_KEY with --model openai:<model>
uv run opentrader chat              # default model: anthropic:claude-sonnet-5-5
```

To run a local model with [Ollama](https://ollama.com) instead, with no API key, pick one that
supports tool calling:

```shell
ollama pull qwen3:8b
uv run opentrader chat --model ollama:qwen3:8b    # OLLAMA_API_URL if Ollama runs elsewhere
```

The agent reads quotes and price history, checks a simulated paper account (starting with
$100,000), sizes positions and computes reward-to-risk. It can also propose orders: each
proposal runs the risk checks first, and if they pass you get a ticket to approve:

```text
  Order ticket t-2c0d420a2f (paper account paper:main)
    BUY 40 AAPL market, about $9,260.00 at 231.5
    Why: Holding above 230 support
    Risk checks: all 12 passed
  Place this order? [y/N]
```

Nothing is placed without your yes. A blocked proposal goes back to the agent with the reason,
so it can adjust or stop.

| Option | Default | What it does |
| --- | --- | --- |
| `--model` / `OPENTRADER_MODEL` | `anthropic:claude-sonnet-5-5` | Any [aisuite](https://github.com/andrewyng/aisuite) `provider:model` string |
| `--data` / `OPENTRADER_DATA` | `yfinance` | Market data connector: `yfinance` (delayed, personal use) or `csv` |
| `--data-dir` | | Folder of `<SYMBOL>.csv` files (`date,open,high,low,close,volume`) for `--data csv` |
| `--paper-state` | `~/.opentrader/paper.json` | Where the paper account is kept; `""` keeps it in memory |
| `--risk` / `OPENTRADER_RISK` | `~/.opentrader/risk.toml` | Risk limits; defaults apply when the file is missing |
| `--journal` / `OPENTRADER_JOURNAL` | `~/.opentrader/journal.db` | The SQLite journal; `""` keeps it in memory |

`OPENTRADER_HOME` moves the whole `~/.opentrader` folder.

## Risk limits

Every proposal runs all of these checks: kill switch, account mode (paper unless live is
enabled), instrument allow and block lists, market hours, a quote and a limit-price band,
per-order size, buying power, position size as a share of equity, number of open positions,
orders per day, daily loss, and duplicate orders. The model has no way to change them. Edit
`~/.opentrader/risk.toml` to set your own; anything left out keeps its default:

```toml
max_order_notional = 10000      # dollars per order
max_position_pct = 25           # of equity, after the order
max_open_positions = 10
max_orders_per_day = 20
max_daily_loss_pct = 3          # of start-of-day equity; blocks new buys, sells still allowed
price_band_pct = 5              # how far a limit price may sit from the latest quote
market_hours_only = false       # weekdays 9:30 to 16:00 New York; holidays are not known yet
symbols = []                    # allow list; empty allows any symbol
blocked_symbols = []
```

## Other commands

| Command | What it does |
| --- | --- |
| `opentrader halt` | Kill switch: blocks every new order until you resume |
| `opentrader resume` | Lifts the kill switch |
| `opentrader risk` | Shows the limits in force and whether trading is halted |
| `opentrader journal` | Recent proposals, risk checks, approvals, orders and fills |
| `opentrader journal --ticket <id>` | Everything recorded for one ticket |
| `opentrader journal --all` | Also shows each model turn and tool run |

The journal is append-only: every model turn, tool run, proposal, check, approval, order and
fill, tied together by ticket id.

## Writing a connector

A connector is a Python package that exposes a class through the `opentrader.connectors` entry
point; [`packages/opentrader-yfinance`](packages/opentrader-yfinance) is a small example. Every
adapter must pass the shared contract tests in `opentrader.testing`
(`pip install "opentrader[testing]"`):

```python
from decimal import Decimal
from opentrader.testing import BrokerContract

class TestMyBroker(BrokerContract):
    def make_broker(self):
        return MyBroker(...)                # a paper or sandbox account, never live money

    def resting_limit_price(self, broker, symbol):
        return Decimal("1.00")              # a buy limit low enough to stay open
```

`MarketDataContract` does the same for data feeds. Run `uv run pytest` to check everything,
including an end-to-end test that takes a paper order from a chat message to a fill.

Licensed under [Apache-2.0](LICENSE).
