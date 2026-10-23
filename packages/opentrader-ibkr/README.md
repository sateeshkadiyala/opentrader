# opentrader-ibkr

[Interactive Brokers](https://www.interactivebrokers.com) for
[opentrader](https://github.com/sateeshkadiyala/opentrader): a broker (account, positions,
orders) and market data (quotes, bars, option chains) for US stocks and options, through TWS
or IB Gateway running on your machine.

Log IB Gateway in to paper trading, enable the socket API (port 4002 for IB Gateway paper,
7497 for TWS paper), then:

```shell
uv run opentrader chat --broker ibkr:paper
```

Quotes and bars come from IBKR too unless you name another feed (`--data yfinance`). Without
an IBKR market data subscription IBKR's quotes are delayed 15 minutes; opentrader stamps them
15 minutes old, so the quote-age risk check blocks orders on them while the market is open.

`ibkr:live` uses a live login instead (port 4001 for IB Gateway, 7496 for TWS). Its orders
stay blocked until you run `opentrader live enable ibkr:live`.
