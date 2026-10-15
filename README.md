# opentrader

An open-source agent harness for traders: one AI assistant that works across your brokers,
market data, signal sources and charting tools, with a risk engine and approval gate between
the model and your money.

Status: early development (phase 0). Architecture and roadmap:
[design doc](https://claude.ai/code/artifact/97894bfd-b0e9-4f00-ae7b-b5634c6216df).

## Try it

```shell
uv sync --all-packages
export ANTHROPIC_API_KEY=...        # or OPENAI_API_KEY with --model openai:<model>
uv run opentrader chat              # default model: anthropic:claude-sonnet-5-5
```

Phase 0 tools so far: position sizing and reward-to-risk. Market data and a paper broker come next.
Any [aisuite](https://github.com/andrewyng/aisuite) `provider:model` string works with `--model`
or the `OPENTRADER_MODEL` environment variable.

Licensed under [Apache-2.0](LICENSE).
