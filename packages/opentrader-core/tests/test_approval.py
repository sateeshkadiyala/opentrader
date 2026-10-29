from datetime import UTC, datetime
from decimal import Decimal

import pytest

from opentrader.core import Approval, ApprovalError, ApprovedOrder, Instrument, OrderIntent, Side
from opentrader.core.approval import issue

INTENT = OrderIntent("paper:main", Instrument("AAPL"), Side.BUY, Decimal(1))
APPROVAL = Approval("user:local", datetime.now(UTC), ("max_notional",))


def test_cannot_build_approved_order_without_issuer():
    with pytest.raises(ApprovalError):
        ApprovedOrder(INTENT, APPROVAL, "ot-1", _issuer=object())


def test_issue_builds_an_immutable_approved_order():
    order = issue(INTENT, APPROVAL)
    assert order.intent is INTENT and order.approval is APPROVAL
    with pytest.raises(AttributeError):
        order.intent = INTENT  # type: ignore[misc]
