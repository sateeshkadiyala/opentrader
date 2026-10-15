# opentrader

An open-source agent harness for traders: one AI assistant that works across your brokers,
market data, signal sources and charting tools, with a risk engine and approval gate between
the model and your money.

Status: early development (phase 0).

## Try it

```shell
uv sync --all-packages
export ANTHROPIC_API_KEY=...        # or OPENAI_API_KEY with --model openai:<model>
uv run opentrader chat              # default model: anthropic:claude-sonnet-5-5
```

The agent can read quotes and price history, check a simulated paper account (starting with
$100,000, saved in `~/.opentrader/paper.json`), size positions and compute reward-to-risk. It
cannot place orders yet; the risk gate and order tickets come in the next step.

| Option | Default | What it does |
| --- | --- | --- |
| `--model` / `OPENTRADER_MODEL` | `anthropic:claude-sonnet-5-5` | Any [aisuite](https://github.com/andrewyng/aisuite) `provider:model` string |
| `--data` / `OPENTRADER_DATA` | `yfinance` | Market data connector: `yfinance` (delayed, personal use) or `csv` |
| `--data-dir` | | Folder of `<SYMBOL>.csv` files for `--data csv` |
| `--paper-state` | `~/.opentrader/paper.json` | Where the paper account is kept; `""` keeps it in memory |

Licensed under [Apache-2.0](LICENSE).
