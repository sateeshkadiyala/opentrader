# Writing a plugin

Everything that adds to opentrader is a plugin, and there are two kinds:

- a **connector package** is Python code: a broker, a market data feed, a signal source (a
  chat app the agent reads trade calls from) or a notifier (somewhere alerts go). It is a
  normal Python package with an `opentrader.connectors` entry point and an
  `opentrader-plugin.toml` manifest next to its module.
- a **pack** is text only: playbooks, skills, teams, `/commands`, watchlists, automations and
  MCP servers, shared as a .zip. Nothing in it runs as code.

The plugin kit makes either, checks it the way opentrader will read it, and packages it:

```sh
opentrader plugins new acme --ports broker,market_data   # a connector package
opentrader plugins new momentum --kind pack              # a pack
opentrader plugins check PATH                            # what opentrader would trip on
opentrader plugins pack PATH                             # the wheel or .zip, in dist/
```

No plugin can change your risk limits, approvals or live trading settings. Every order a
broker plugin carries still goes through them.

## A connector package

`opentrader plugins new acme --ports broker,market_data,signals,notifier` writes
`opentrader-acme/` with:

| File | What it is |
| --- | --- |
| `pyproject.toml` | The package, with its `opentrader.connectors` entry point |
| `src/opentrader_acme/opentrader-plugin.toml` | The manifest: id, title, summary, the opentrader versions it works with, and which port contracts each connector implements (`broker@1`) |
| `src/opentrader_acme/__init__.py` | `AcmeConnector`: a descriptor (what `opentrader connect` asks for), `validate` and `open`, plus an adapter for each port that works in memory |
| `tests/test_contracts.py` | The contract tests for each port, run against that adapter |

The in-memory adapter passes its contract tests from the start. Replace its methods with
calls to the real service one at a time, and keep the tests passing:

```sh
cd opentrader-acme
pip install -e ".[test]"
opentrader plugins check
```

The ports are `broker`, `market_data`, `signals` and `notifier`. Each has a contract in
`opentrader.testing` that holds the behaviour the rest of opentrader relies on: the order
gate, the journal, the signal loop and the alerts. A vendor's own quirks are not part of it.

| Contract | What it checks |
| --- | --- |
| `ConnectorContract` | The descriptor can be shown on the setup screens, and `validate` answers bad keys without raising or repeating them |
| `BrokerContract` | Account and positions agree, only approved orders are taken, market and limit orders, cancel, finding an order by client id, brackets |
| `MarketDataContract` | Quotes have prices and a time zone, bars are in order and sane, an unknown symbol raises `LookupError` |
| `SignalSourceContract` | A new message comes back once, oldest first, with its chat, id and time |
| `NotifierContract` | A notification arrives with its title and body, and a failed send says why instead of raising |

Subclass a contract and fill in its hooks:

```python
from decimal import Decimal
from opentrader.testing import BrokerContract


class TestMyBroker(BrokerContract):
    def make_broker(self):
        return MyBroker(...)  # a paper or sandbox account, never live money

    def resting_limit_price(self, broker, symbol):
        return Decimal("1.00")  # a buy limit low enough to stay open
```

Once the adapter talks to the real service, point the tests at a paper or sandbox account.
The `memory_keychain` fixture stands in for the OS keychain in tests.

`opentrader plugins check` reads the manifest and matches it against `pyproject.toml`. Each
entry point needs a `[[connectors]]` entry with the same id, and the reverse. Each connector
must implement exactly the ports its manifest names, at this opentrader's contract version,
and the opentrader versions in `requires` must include this one. Then it runs your tests.
Checking imports your code, so run it on your own folder.

`opentrader plugins pack` checks first, then builds the wheel with `uv build` (or
`python -m build`). People install it with `pip install` where opentrader runs, then
`opentrader plugins enable acme` puts it on their desk. A newly installed package stays off
until they do. The Marketplace shows it with its manifest's title and summary, marked as by
its publisher. Only plugins listed in opentrader's own catalog are marked Official.

[`packages/opentrader-slack`](../packages/opentrader-slack) is a small real example.

## A pack

`opentrader plugins new momentum --kind pack` writes `momentum/` with a `pack.toml` (name and
description), a playbook, a skill, a `/momentum` command and a watchlist. The folders are the
same ones opentrader reads from `~/.opentrader`: `playbooks/`, `skills/`, `teams/`,
`commands/`, `watchlists/`, `automations/` and `mcp/`. See
[Playbooks, skills and teams](playbooks-and-teams.md) for what goes in each.

`opentrader plugins check momentum` runs the same checks as `opentrader pack install`: only
those folders and text files, size limits, every item loading under its folder's name, and
playbook risk limits that can only tighten. It also lists the lines people should read
before they trust a pack, such as links and words that try to override instructions.
`opentrader plugins pack momentum` writes `dist/momentum.zip`. The same files always make
the same .zip, so its sha256 stays the same until something changes. Others install it with
`opentrader pack install momentum.zip`, or from an https link.

A connector package can carry a pack too: point `library` in its manifest at a folder
holding those same folders, and `check` reads it as a pack.
