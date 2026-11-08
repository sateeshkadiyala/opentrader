"""CSV market data: bars from local files, for offline use, demos and tests.

One file per symbol, `<SYMBOL>.csv`, with a header row `date,open,high,low,close,volume`
(`date` in ISO format). The latest close stands in for the quote.
"""

from __future__ import annotations

import csv
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..connectors.descriptor import AuthField, ConnectorDescriptor, Mode, ValidationResult
from ..core.models import AssetClass, Bar, Instrument, Quote, Timeframe
from ..core.ports import Port


class CsvMarketData:
    intraday = False  # daily bars only: the web UI's 1D and 5D charts say so, and show days

    def __init__(self, directory: Path) -> None:
        self._dir = directory

    def _read(self, instrument: Instrument) -> list[Bar]:
        path = self._dir / f"{instrument.symbol.upper()}.csv"
        if not path.exists():
            raise KeyError(f"no data for {instrument.symbol} in {self._dir}")
        with path.open(newline="") as fh:
            rows = list(csv.DictReader(fh))
        bars = []
        for row in rows:
            ts = datetime.fromisoformat(row["date"])
            bars.append(
                Bar(
                    instrument,
                    Timeframe.D1,
                    ts if ts.tzinfo else ts.replace(tzinfo=UTC),
                    *(Decimal(row[k]) for k in ("open", "high", "low", "close", "volume")),
                )
            )
        return sorted(bars, key=lambda b: b.ts)

    def quote(self, instrument: Instrument) -> Quote:
        last = self._read(instrument)[-1]
        return Quote(instrument, bid=None, ask=None, last=last.close, ts=last.ts)

    def bars(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        if timeframe is not Timeframe.D1:
            raise ValueError("CSV data has daily bars only")
        return [b for b in self._read(instrument) if start <= b.ts <= end]


class CsvConnector:
    descriptor = ConnectorDescriptor(
        id="csv",
        title="CSV files",
        ports=frozenset({Port.MARKET_DATA}),
        asset_classes=frozenset({AssetClass.EQUITY}),
        modes=frozenset({"paper", "live"}),
        auth_fields=(
            AuthField("directory", "Folder with one <SYMBOL>.csv file per symbol", kind="path"),
        ),
        description="Daily bars from local CSV files.",
    )

    def validate(
        self, credentials: Mapping[str, str], mode: Mode, **context: Any
    ) -> ValidationResult:
        directory = Path(credentials.get("directory", "")).expanduser()
        if not directory.is_dir():
            return ValidationResult(ok=False, error=f"{directory} is not a folder")
        return ValidationResult(ok=True, identity=str(directory))

    def open(self, credentials: Mapping[str, str], mode: Mode, **context: Any) -> CsvMarketData:
        return CsvMarketData(Path(credentials["directory"]).expanduser())
