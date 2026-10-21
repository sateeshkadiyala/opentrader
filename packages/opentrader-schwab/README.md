# opentrader-schwab

Charles Schwab for [opentrader](../../README.md): balances, positions, orders, quotes and bars
for a live Schwab brokerage account, through Schwab's Trader API.

Schwab's API has no paper trading, so this connector is live only. Its orders stay blocked
until you turn live trading on for the account with `opentrader live enable schwab:live`.

You need an app at [developer.schwab.com](https://developer.schwab.com/) with the
"Accounts and Trading Production" and "Market Data Production" products and the callback URL
`https://127.0.0.1:8182`. Schwab has to approve the app, which takes a few days.
