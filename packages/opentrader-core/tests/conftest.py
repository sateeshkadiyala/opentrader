import pytest

from opentrader.testing import memory_keychain  # noqa: F401  (a fixture)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep every test away from the real ~/.opentrader."""
    home = tmp_path / "opentrader-home"
    monkeypatch.setenv("OPENTRADER_HOME", str(home))
    for var in ("OPENTRADER_RISK", "OPENTRADER_JOURNAL", "OPENTRADER_PAPER_STATE"):
        monkeypatch.delenv(var, raising=False)
    return home
