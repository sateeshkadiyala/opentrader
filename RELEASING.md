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
3. On GitHub, under Settings → Pages, set Source to "GitHub Actions", for the docs site.

## Each release

1. Set the new version in `packages/opentrader-core/src/opentrader/__init__.py` and in every
   `packages/*/pyproject.toml`, including the `==` pins. The packaging tests fail if one is
   missed.
2. Merge that to main, then tag it: `git tag v0.1.1 && git push origin v0.1.1`.
3. The release workflow checks the tag matches the code, runs the tests, builds and
   publishes.

## The docs site

The pages in `docs/` are also a website, https://sateeshkadiyala.github.io/opentrader/, built
with MkDocs (`mkdocs.yml`) and hosted on GitHub Pages. Preview it with
`uv run --group docs mkdocs serve`, then open http://127.0.0.1:8000.

The docs workflow (`.github/workflows/docs.yml`) publishes it whenever a change to the docs
reaches main, so it follows main rather than the latest release. On a pull request it only
builds the site and checks the links: the build is strict, so a broken link or heading fails
it. To publish again without a change, open Actions → docs and press Run workflow.
