"""Connector contract, descriptors and the plugin registry."""

from .descriptor import AuthField, Connector, ConnectorDescriptor, Mode, ValidationResult
from .registry import (
    ENTRY_POINT_GROUP,
    ConnectorError,
    ConnectorRef,
    ConnectorRegistry,
    PortMismatchError,
    UnknownConnectorError,
    check_ports,
)

__all__ = [
    "ENTRY_POINT_GROUP",
    "AuthField",
    "Connector",
    "ConnectorDescriptor",
    "ConnectorError",
    "ConnectorRef",
    "ConnectorRegistry",
    "Mode",
    "PortMismatchError",
    "UnknownConnectorError",
    "ValidationResult",
    "check_ports",
]
