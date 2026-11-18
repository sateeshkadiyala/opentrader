import pytest

from opentrader.testing import memory_keychain  # noqa: F401  (a fixture)


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep every test away from the real ~/.opentrader."""
    home = tmp_path / "opentrader-home"
    monkeypatch.setenv("OPENTRADER_HOME", str(home))
    for var in (
        "OPENTRADER_RISK",
        "OPENTRADER_JOURNAL",
        "OPENTRADER_PAPER_STATE",
        "OPENTRADER_USAGE",
        "OPENTRADER_HOSTED",
        "OPENTRADER_BROKER",  # a starter kit sets these two for its own process
        "OPENTRADER_PLAYBOOK",
        "OPENTRADER_STRATEGY",  # `--strategy NAME` sets it for the rest of the process
    ):
        monkeypatch.setenv(var, "")  # recorded, so whatever a test sets is undone after it
        monkeypatch.delenv(var)
    from opentrader.firstrun import FILLED

    FILLED.clear()  # what settings.toml filled in for an earlier test
    return home


@pytest.fixture
def old_quotes_ok(tmp_path, monkeypatch):
    """CSV prices are dated by their last bar, so during market hours the quote-age check
    would refuse them, and outside them a market buy is checked 5% above the quote. Chat
    tests that trade off CSV data turn both off, so they pass at any hour."""
    risk = tmp_path / "old-quotes-ok.toml"
    risk.write_text("check_quote_age = false\nmarket_gap_pct = 0\n")
    monkeypatch.setenv("OPENTRADER_RISK", str(risk))
    return risk
