# opentrader

An open-source agent harness for traders: one AI assistant that works across your brokers,
market data, signal sources and charting tools, with a risk engine and approval gate between
the model and your money. Paper trading by default.

```shell
uv tool install --python 3.12 opentrader   # or: pipx install --python 3.12 opentrader
opentrader doctor --skip-model
opentrader chat --model ollama:qwen3:8b
```

This package installs opentrader with every connector: Alpaca, Interactive Brokers, Charles
Schwab, Yahoo Finance, Telegram, Discord and Slack. For the core alone, install
`opentrader-core`.

Documentation: https://sateeshkadiyala.github.io/opentrader/

Source: https://github.com/sateeshkadiyala/opentrader
