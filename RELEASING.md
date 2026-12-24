# Releasing

Every package is released together at one version. `opentrader` on PyPI is the one most
people install: it pulls in `opentrader-core` and every connector. `opentrader-hosted` is
published for operators; `opentrader-evals` is not published.

## One-time setup

1. On GitHub, under Settings → Environments, create an environment named `pypi`, with
   yourself as a required reviewer, so every release waits for your click.
2. On GitHub, under Settings → Pages, set Source to "GitHub Actions", for the docs site.

## The first release

Later releases use PyPI trusted publishing, with no token. The first can't: PyPI accepts only
one pending publisher for a given repository, workflow and environment, and there are ten
projects to create. So the first release uses a token once:

1. On PyPI, under Account settings → API tokens, create a token with the scope "Entire
   account". Save it on GitHub as a secret named `PYPI_API_TOKEN` **in the `pypi`
   environment**, not as a repository secret, so only an approved release can read it.
2. Push the tag, as below, and approve the release when it asks.
3. Straight after, delete the token on PyPI and the secret on GitHub.
4. In each project's settings on PyPI, under Publishing, add a trusted publisher: owner
   `sateeshkadiyala`, repository `opentrader`, workflow `release.yml`, environment `pypi`. The
   projects are `opentrader`, `opentrader-core`, `opentrader-alpaca`, `opentrader-discord`,
   `opentrader-hosted`, `opentrader-ibkr`, `opentrader-schwab`, `opentrader-slack`,
   `opentrader-telegram` and `opentrader-yfinance`. The release run's summary links to each
   form (enter the environment yourself).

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
