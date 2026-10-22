"""Connectors that ship with the core: the paper broker, CSV market data and email."""

from .csvdata import CsvConnector, CsvMarketData
from .paper import PaperBroker, PaperConnector
from .smtp import EmailConnector, EmailSender

BUILTIN_CONNECTORS = (PaperConnector, CsvConnector, EmailConnector)

__all__ = [
    "BUILTIN_CONNECTORS",
    "CsvConnector",
    "CsvMarketData",
    "EmailConnector",
    "EmailSender",
    "PaperBroker",
    "PaperConnector",
]
