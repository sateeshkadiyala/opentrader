"""opentrader for several customers: one `opentrader ui` process per customer, each with its own
OPENTRADER_HOME, behind a gateway that signs customers in and passes their requests on to
their own process only. See `customers` (the roster and the files), `gateway` (sign-in,
instances, the proxy) and `cli` (`opentrader-hosted`)."""

from .customers import Customer, HostedError, Layout, Roster
from .gateway import Gateway, Instances

__all__ = ["Customer", "Gateway", "HostedError", "Instances", "Layout", "Roster"]
