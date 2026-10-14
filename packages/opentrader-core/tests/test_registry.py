from decimal import Decimal

import pytest

from opentrader.connectors import (
    Connector,
    ConnectorDescriptor,
    ConnectorError,
    ConnectorRef,
    ConnectorRegistry,
    PortMismatchError,
    UnknownConnectorError,
    ValidationResult,
)
from opentrader.core import Account, Port


class FakeBroker:
    mode = "paper"

    def account(self):
        return Account("fake:paper", "USD", Decimal(1000), Decimal(1000), Decimal(1000))

    def positions(self):
        return []

    def orders(self, status=None):
        return []

    def submit(self, order):
        raise NotImplementedError

    def cancel(self, order_id):
        raise NotImplementedError


class FakeConnector:
    descriptor = ConnectorDescriptor(id="fake", title="Fake", ports=frozenset({Port.BROKER}))

    def __init__(self, adapter=None):
        self.adapter = adapter if adapter is not None else FakeBroker()

    def validate(self, credentials, mode):
        return ValidationResult(ok=True, identity="fake-user")

    def open(self, credentials, mode):
        return self.adapter


class FakeEntryPoint:
    def __init__(self, name, target):
        self.name, self._target = name, target

    def load(self):
        if isinstance(self._target, Exception):
            raise self._target
        return self._target


@pytest.mark.parametrize(
    "ref, expected",
    [("alpaca:paper", ("alpaca", "paper")), ("Polygon", ("polygon", None))],
)
def test_parse_ref(ref, expected):
    parsed = ConnectorRef.parse(ref)
    assert (parsed.connector, parsed.account) == expected


@pytest.mark.parametrize("ref", ["", ":paper", "alpaca:"])
def test_parse_ref_rejects_malformed(ref):
    with pytest.raises(ValueError):
        ConnectorRef.parse(ref)


def test_fake_connector_satisfies_contract():
    assert isinstance(FakeConnector(), Connector)


def test_register_and_open():
    reg = ConnectorRegistry()
    reg.register(FakeConnector())
    adapter = reg.open("fake:paper", {}, "paper")
    assert adapter.account().equity == Decimal(1000)


def test_duplicate_registration_is_an_error():
    reg = ConnectorRegistry()
    reg.register(FakeConnector())
    with pytest.raises(ConnectorError):
        reg.register(FakeConnector())


def test_unknown_connector_lists_installed():
    reg = ConnectorRegistry()
    reg.register(FakeConnector())
    with pytest.raises(UnknownConnectorError, match="fake"):
        reg.get("alpaca")


def test_live_mode_refused_when_not_declared():
    reg = ConnectorRegistry()
    reg.register(FakeConnector())
    with pytest.raises(ConnectorError, match="live"):
        reg.open("fake:main", {}, "live")


def test_adapter_missing_declared_port_is_rejected():
    reg = ConnectorRegistry()
    reg.register(FakeConnector(adapter=object()))
    with pytest.raises(PortMismatchError, match="broker"):
        reg.open("fake", {}, "paper")


def test_discover_loads_plugins_and_survives_broken_ones():
    reg = ConnectorRegistry()
    found = reg.discover(
        [FakeEntryPoint("fake", FakeConnector), FakeEntryPoint("broken", ImportError("no sdk"))]
    )
    assert found == ["fake"]
    assert [e.entry_point for e in reg.discovery_errors] == ["broken"]


@pytest.mark.parametrize("bad_id", ["", "Alpaca", "has space", "a:b"])
def test_descriptor_rejects_bad_ids(bad_id):
    with pytest.raises(ValueError):
        ConnectorDescriptor(id=bad_id, title="x", ports=frozenset({Port.BROKER}))


def test_descriptor_requires_ports():
    with pytest.raises(ValueError, match="no ports"):
        ConnectorDescriptor(id="x", title="x", ports=frozenset())
