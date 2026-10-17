# opentrader-alpaca

[Alpaca](https://alpaca.markets) for [opentrader](https://github.com/sateeshkadiyala/opentrader):
a broker (account, positions, orders) and a market data feed (quotes and bars) in one connector.
Paper accounts only for now.

Set your paper API keys in the environment (or the OS keychain, see the main README):

```shell
export APCA_API_KEY_ID=...
export APCA_API_SECRET_KEY=...
uv run opentrader chat --broker alpaca:paper --data alpaca
```

Market data uses the free IEX feed by default; set `OPENTRADER_ALPACA_FEED=sip` if your plan
includes it.
