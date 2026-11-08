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

## The docs site

The pages in `docs/` are also a website, built with MkDocs (`mkdocs.yml`). Preview it with
`uv run --group docs mkdocs serve`, then open http://127.0.0.1:8000. The build is strict,
so a broken link or heading fails it.

To publish it, from an up-to-date main:

1. `uv run --group docs mkdocs gh-deploy` builds the site and pushes it to the `gh-pages`
   branch.
2. The first time only: on GitHub, under Settings → Pages, set Source to "Deploy from a
   branch", with branch `gh-pages` and folder `/ (root)`. The site then appears at
   https://sateeshkadiyala.github.io/opentrader/.

Run step 1 again whenever the docs change. GitHub copies the branch onto the site with its
own Actions job, so a publish waits while Actions can't run on the account.
