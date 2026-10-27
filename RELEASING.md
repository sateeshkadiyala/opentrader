# Releasing

Every package is released together at one version. `opentrader` on PyPI is the one most
people install: it pulls in `opentrader-core` and every connector. `opentrader-hosted` is
published for operators; `opentrader-evals` is not published.

## One-time setup

1. On PyPI, under Your account → Publishing, add a pending trusted publisher for each of
   these projects: `opentrader`, `opentrader-core`, `opentrader-alpaca`,
   `opentrader-discord`, `opentrader-hosted`, `opentrader-ibkr`, `opentrader-schwab`,
   `opentrader-slack`, `opentrader-telegram` and `opentrader-yfinance`. For each one, give
   owner `sateeshkadiyala`, repository `opentrader`, workflow `release.yml` and environment
   `pypi`.
2. On GitHub, under Settings → Environments, create an environment named `pypi`. Adding
   yourself as a required reviewer makes every release wait for your click.

## Each release

1. Set the new version in `packages/opentrader-core/src/opentrader/__init__.py` and in every
   `packages/*/pyproject.toml`, including the `==` pins. The packaging tests fail if one is
   missed.
2. Merge that to main, then tag it: `git tag v0.1.1 && git push origin v0.1.1`.
3. The release workflow checks the tag matches the code, runs the tests, builds and
   publishes.
