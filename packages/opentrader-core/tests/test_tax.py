import csv
import io
from datetime import UTC, datetime
from decimal import Decimal

from opentrader import cli
from opentrader.core import Instrument, Order, OrderIntent, OrderStatus, Side
from opentrader.governance.calendar import MARKET_TZ
from opentrader.journal import Journal, tax_year, trade_results
from opentrader.journal.tax import _long_term
from opentrader.surfaces.web import Snapshot, WebApp

D = Decimal
LIVE = "alpaca:live"


class Book:
    """Fills written to a journal the way the gate records them, on chosen days."""

    def __init__(self, journal):
        self.journal = journal
        self.now = datetime(2026, 1, 2, 16, tzinfo=UTC)
        journal._clock = lambda: self.now
        self.n = 0

    def fill(self, day, side, qty, price, symbol="AAPL", account=LIVE):
        self.now = datetime.fromisoformat(day).replace(hour=16, tzinfo=UTC)
        self.n += 1
        oid = f"o-{self.n}"
        intent = OrderIntent(account, Instrument(symbol), side, D(qty))
        order = Order(oid, intent, OrderStatus.FILLED, D(qty), D(price))
        self.journal.record("order", {"order": order}, order_id=oid, account_ref=account)
        self.journal.record(
            "fill", {"quantity": str(qty), "price": str(price)}, order_id=oid, account_ref=account
        )

    def buy(self, day, qty, price, **kw):
        self.fill(day, Side.BUY, qty, price, **kw)

    def sell(self, day, qty, price, **kw):
        self.fill(day, Side.SELL, qty, price, **kw)


def year(journal, y=2026, paper=False):
    from opentrader.governance.live import is_live_ref

    return tax_year(trade_results(journal), y, MARKET_TZ, lambda r: paper or is_live_ref(r))


def book():
    j = Journal()
    return Book(j), j


def test_a_gain_and_a_loss_with_no_buyback():
    b, j = book()
    b.buy("2026-01-05", 10, 100)
    b.sell("2026-02-05", 10, 110)
    b.buy("2026-03-02", 5, 200, symbol="MSFT")
    b.sell("2026-04-01", 5, 180, symbol="MSFT")
    tax = year(j)
    first, second = tax.sales
    assert (first.description, first.acquired.isoformat(), first.sold.isoformat()) == (
        "10 AAPL",
        "2026-01-05",
        "2026-02-05",
    )
    assert (first.proceeds, first.cost, first.gain, first.wash) == (D(1100), D(1000), D(100), 0)
    assert second.gain == D(-100) and not second.wash and not second.long_term
    assert tax.totals().gain == 0 and tax.totals(long_term=True).sales == 0


def test_held_more_than_a_year_is_long_term():
    assert not _long_term(datetime(2025, 3, 10).date(), datetime(2026, 3, 10).date())
    assert _long_term(datetime(2025, 3, 10).date(), datetime(2026, 3, 11).date())
    assert not _long_term(datetime(2024, 2, 29).date(), datetime(2025, 3, 1).date())
    assert _long_term(datetime(2024, 2, 29).date(), datetime(2025, 3, 2).date())
    b, j = book()
    b.buy("2025-03-10", 10, 100)
    b.sell("2026-03-11", 10, 150)
    (sale,) = year(j).sales
    assert sale.long_term and year(j).totals(long_term=True).gain == D(500)


def test_a_loss_bought_back_within_30_days_is_a_wash_sale():
    b, j = book()
    b.buy("2026-01-02", 10, 100)
    b.sell("2026-02-02", 10, 90)  # a $100 loss
    b.buy("2026-02-12", 10, 92)  # bought back ten days later
    b.sell("2026-03-20", 10, 95)
    washed, later = year(j).sales
    assert washed.wash == D(100) and washed.gain == 0
    # the loss moves into the new shares' cost, and their holding period takes over the
    # 31 days the sold shares were held
    assert later.cost == D(920) + D(100) and later.gain == D(950) - D(1020)
    assert later.acquired.isoformat() == "2026-01-12" and not later.wash
    rows = list(csv.reader(io.StringIO(year(j).to_csv())))
    assert rows[0][:8] == [
        "Description",
        "Date acquired",
        "Date sold",
        "Proceeds",
        "Cost basis",
        "Code",
        "Adjustment",
        "Gain or loss",
    ]
    assert rows[1] == [
        "10 AAPL",
        "2026-01-02",
        "2026-02-02",
        "900.00",
        "1000.00",
        "W",
        "100.00",
        "0.00",
        "short",
        LIVE,
    ]


def test_a_partial_buyback_washes_only_that_share_of_the_loss():
    b, j = book()
    b.buy("2026-01-02", 10, 100)
    b.sell("2026-02-02", 10, 90)
    b.buy("2026-02-20", 4, 91)
    washed = year(j).sales[0]
    assert washed.wash == D(40) and washed.gain == D(-60)
    assert year(j).carried == D(40)  # still held: it counts when they're sold


def test_shares_bought_before_the_loss_count_and_a_buyback_is_used_once():
    b, j = book()
    b.buy("2026-01-02", 10, 100)
    b.buy("2026-01-20", 10, 100)  # bought 13 days before the sale below
    b.sell("2026-02-02", 10, 90)  # closes the first lot at a $100 loss
    b.sell("2026-02-03", 10, 80)  # the second lot, $200 down, plus the $100 carried in
    first, second = year(j).sales
    assert first.wash == D(100)
    assert second.cost == D(1100) and second.wash == 0 and second.gain == D(-300)


def test_a_december_loss_bought_back_in_january_is_washed_in_that_year():
    b, j = book()
    b.buy("2025-11-03", 10, 100)
    b.sell("2025-12-22", 10, 90)
    b.buy("2026-01-05", 10, 90)
    last_year = year(j, 2025)
    assert last_year.sales[0].wash == D(100) and last_year.totals().gain == 0
    assert year(j, 2026).sales == () and year(j, 2026).carried == D(100)


def test_paper_accounts_are_left_out_unless_asked_and_accounts_share_wash_sales():
    b, j = book()
    b.buy("2026-01-02", 10, 100, account="alpaca:paper")
    b.sell("2026-02-02", 10, 90, account="alpaca:paper")
    b.buy("2026-01-02", 10, 100)
    b.sell("2026-03-02", 10, 90)
    b.buy("2026-03-10", 10, 90, account="ibkr:live-ira")  # another real account
    tax = year(j)
    assert [s.account_ref for s in tax.sales] == [LIVE]
    assert tax.sales[0].wash == D(100)  # the IRA buyback still counts
    assert len(year(j, paper=True).sales) == 2


def test_csv_cells_never_run_as_formulas():
    b, j = book()
    b.buy("2026-01-02", 1, 10, symbol="=CMD", account="alpaca:live")
    b.sell("2026-01-03", 1, 11, symbol="=CMD", account="alpaca:live")
    assert "'1 =CMD" not in year(j).to_csv()  # the description starts with the quantity
    b.buy("2026-01-05", 1, 10, account="=evil:live")
    b.sell("2026-01-06", 1, 9, account="=evil:live")
    assert ",'=evil:live" in year(j).to_csv()


def test_tax_command(capsys, tmp_path):
    path = tmp_path / "journal.db"
    b = Book(Journal(str(path)))
    b.buy("2026-01-02", 10, 100)
    b.sell("2026-02-02", 10, 90)
    b.buy("2026-02-12", 10, 92)
    b.sell("2026-03-20", 10, 95)
    b.buy("2026-01-02", 1, 50, account="alpaca:paper")
    b.sell("2026-01-09", 1, 60, account="alpaca:paper")
    out_csv = tmp_path / "8949.csv"
    assert cli.main(["tax", "--journal", str(path), "--year", "2026", "--csv", str(out_csv)]) == 0
    out = capsys.readouterr().out
    assert "tax worksheet for 2026 (real-money accounts)" in out
    assert "short term: 2 sales, proceeds $1,850.00, cost $2,020.00" in out
    assert "wash sales disallowed $100.00, gain or loss -$70.00" in out
    assert "2026-02-02  10 AAPL        bought 2026-01-02  +$0.00  short  W 100.00" in out
    assert "not tax advice" in out and "wrote 2 rows" in out
    assert out_csv.read_text().count("\n") == 3
    assert cli.main(["tax", "--journal", str(path), "--year", "2026", "--paper"]) == 0
    assert "practice only" in capsys.readouterr().out
    assert cli.main(["tax", "--journal", str(path), "--year", "2024"]) == 0
    assert "no sales in 2024; --paper shows paper accounts too" in capsys.readouterr().out
    assert cli.main(["tax", "--journal", str(path), "--year", "99"]) == 2


def get(web, path, cookie=True):
    headers = {"host": "127.0.0.1:8700", **({"cookie": "opentrader_ui_8700=k3y"} if cookie else {})}
    return web.handle("GET", path, headers)


def test_tax_page_and_csv_download(tmp_path):
    journal = Journal(check_same_thread=False)
    web = WebApp(
        journal,
        snapshot=lambda: Snapshot(error="no broker"),
        place=lambda item, by: "",
        halt_path=tmp_path / "HALT",
        limits=lambda: {},
        describe=cli.summarize,
        key="k3y",
        port=8700,
    )
    b = Book(journal)
    b.buy("2026-01-02", 10, 100)
    b.sell("2026-02-02", 10, 90)
    b.buy("2026-02-12", 4, 92)
    body = get(web, "/report/tax?year=2026").body
    assert "Tax worksheet for 2026" in body and "Form 1099-B" in body
    assert "$40.00" in body and "-$60.00" in body  # washed share, and what's left
    assert "of disallowed losses is in the cost of shares you still hold" in body
    assert 'href="/report/tax.csv?year=2026"' in body
    assert 'href="/report" class="here"' in body  # Results stays lit in the menu
    resp = get(web, "/report/tax.csv?year=2026")
    assert resp.status == 200 and resp.content_type.startswith("text/csv")
    assert ("Content-Disposition", 'attachment; filename="opentrader-8949-2026.csv"') in (
        resp.headers
    )
    assert resp.body.splitlines()[1].startswith("10 AAPL,2026-01-02,2026-02-02,900.00")
    assert "No sales in 2025" in get(web, "/report/tax?year=2025").body
    assert "Tax worksheet for" in get(web, "/report/tax?year=abc").body
    assert 'href="/report/tax"' in get(web, "/report").body
    assert get(web, "/report/tax.csv", cookie=False).status != 200  # signed in only


def test_options_count_per_contract_and_a_written_call_reads_as_sold_then_bought():
    from opentrader.journal import Results, Trade

    def at(day):
        return datetime.fromisoformat(day).replace(hour=16, tzinfo=UTC)

    common = dict(account_ref=LIVE, playbook=None, multiplier=100)
    bought = Trade(
        symbol="AAPL261120C00200000",
        quantity=D(2),
        entry_price=D("1.50"),
        exit_price=D("2.25"),
        opened_at=at("2026-03-02"),
        closed_at=at("2026-03-20"),
        exit="sell",
        **common,
    )
    written = Trade(
        symbol="AAPL261120C00220000",
        quantity=D(1),
        entry_price=D("3.00"),
        exit_price=D("1.00"),
        opened_at=at("2026-04-01"),
        closed_at=at("2026-04-15"),
        exit="buy",
        short=True,
        **common,
    )
    tax = tax_year(Results((bought, written), ()), 2026, MARKET_TZ)
    long_call, short_call = tax.sales
    assert (long_call.proceeds, long_call.cost, long_call.gain) == (D(450), D(300), D(150))
    assert (short_call.proceeds, short_call.cost, short_call.gain) == (D(300), D(100), D(200))
    assert short_call.description == "1 AAPL261120C00220000 (short)"
