# opentrader-alpaca

[Alpaca](https://alpaca.markets) for [opentrader](https://github.com/sateeshkadiyala/opentrader):
a broker (account, positions, orders) and a market data feed (quotes and bars) in one connector.
Paper accounts only for now.

Save your paper API keys to the OS keychain, or export `APCA_API_KEY_ID` and
`APCA_API_SECRET_KEY` instead:

```shell
uv run opentrader connect alpaca:paper
uv run opentrader chat --broker alpaca:paper
```

Market data uses the free IEX feed by default; set `OPENTRADER_ALPACA_FEED=sip` if your plan
includes it.
