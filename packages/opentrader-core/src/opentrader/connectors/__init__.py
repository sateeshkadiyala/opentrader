"""Connector contract, descriptors and the plugin registry."""

from .credentials import (
    KeychainUnavailableError,
    MissingCredentialsError,
    credential_sources,
    forget_credentials,
    require_keychain,
    resolve_credentials,
    store_credentials,
)
from .descriptor import AuthField, Connector, ConnectorDescriptor, Mode, ValidationResult
from .registry import (
    ENTRY_POINT_GROUP,
    ConnectorError,
    ConnectorOffError,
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
    "KeychainUnavailableError",
    "MissingCredentialsError",
    "Mode",
    "ConnectorOffError",
    "PortMismatchError",
    "UnknownConnectorError",
    "ValidationResult",
    "check_ports",
    "credential_sources",
    "forget_credentials",
    "require_keychain",
    "resolve_credentials",
    "store_credentials",
]
