# Writing a connector

A connector is a Python package that exposes a class through the `opentrader.connectors` entry
point; [`packages/opentrader-yfinance`](../packages/opentrader-yfinance) is a small example. Every
adapter must pass the shared contract tests in `opentrader.testing`
(`pip install "opentrader-core[testing]"`):

```python
from decimal import Decimal
from opentrader.testing import BrokerContract


class TestMyBroker(BrokerContract):
    def make_broker(self):
        return MyBroker(...)  # a paper or sandbox account, never live money

    def resting_limit_price(self, broker, symbol):
        return Decimal("1.00")  # a buy limit low enough to stay open
```

`MarketDataContract` does the same for data feeds, and the `memory_keychain` fixture stands in
for the OS keychain in tests. Run `uv run pytest` to check everything,
including an end-to-end test that takes a paper order from a chat message to a fill.

A package can also ship playbooks and skills: point an `opentrader.playbooks` entry point at
a function that returns a folder holding `skills/` and `playbooks/`.
