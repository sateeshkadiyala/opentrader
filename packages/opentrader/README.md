# opentrader

An open-source agent harness for traders: one AI assistant that works across your brokers,
market data, signal sources and charting tools, with a risk engine and approval gate between
the model and your money. Paper trading by default.

```shell
uv tool install opentrader      # or: pipx install opentrader
opentrader doctor --skip-model
opentrader chat --model ollama:qwen3:8b
```

This package installs opentrader with every connector: Alpaca, Interactive Brokers, Charles
Schwab, Yahoo Finance, Telegram, Discord and Slack. For the core alone, install
`opentrader-core`.

Documentation: https://github.com/sateeshkadiyala/opentrader
