# opentrader-alpaca

[Alpaca](https://alpaca.markets) for [opentrader](https://github.com/sateeshkadiyala/opentrader):
a broker (account, positions, orders) and a market data feed (quotes and bars) in one connector.
Paper accounts, and live ones after `opentrader live enable`.

Save your paper API keys to the OS keychain, or export `APCA_API_KEY_ID` and
`APCA_API_SECRET_KEY` instead:

```shell
uv run opentrader connect alpaca:paper
uv run opentrader chat --broker alpaca:paper
```

Or, where the operator has registered an Alpaca OAuth app (`OPENTRADER_ALPACA_OAUTH_CLIENT_ID`
and `OPENTRADER_ALPACA_OAUTH_CLIENT_SECRET`, or `opentrader connect alpaca --oauth-app`), sign
in at Alpaca instead: Settings → Connectors → Connect with Alpaca in the web UI, or
`opentrader connect alpaca:paper --oauth`. The access token is kept where keys are, sent as
`Authorization: Bearer`, and never shown. It asks for the `trading` and `data` scopes and
`env=paper`; a live ref signs in only once `opentrader live enable` is on for it. See
"Connect with Alpaca" in docs/brokers.md.

`opentrader_alpaca.fake.FakeAlpaca` speaks the OAuth endpoints too (`grant()` plays the
user's Allow, `/oauth/token`, bearer calls, `revoke()`), so the whole sign-in is tested
without the network.

Market data uses the free IEX feed by default; set `OPENTRADER_ALPACA_FEED=sip` if your plan
includes it.
