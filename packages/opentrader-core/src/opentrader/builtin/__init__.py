"""Connectors that ship with the core: the paper broker and CSV market data."""

from .csvdata import CsvConnector, CsvMarketData
from .paper import PaperBroker, PaperConnector

BUILTIN_CONNECTORS = (PaperConnector, CsvConnector)

__all__ = ["BUILTIN_CONNECTORS", "CsvConnector", "CsvMarketData", "PaperBroker", "PaperConnector"]
