"""Typed refund outcome (0.6.8) — "was a hold actually stranded?" becomes answerable.

THE GAP. `BillingServiceClient.refund_reservation` collapsed EVERY non-2xx to False, so
a consumer could not tell "billing refused because the reservation is ALREADY refunded /
committed / gone — nothing is held" from "the refund failed — a hold may be stranded".
A consumer that alarms on False therefore paged "hold stranded" for a 409 on an
already-refunded reservation.

THE CONTRACT pinned here:
  * new `refund_reservation_outcome()` returns a RefundOutcome from billing's stable
    error `code` (billing error body {"detail", "code"}):
      2xx                                   → REFUNDED
      409 RESERVATION_NOT_ACTIVE            → ALREADY_TERMINAL (nothing held)
      409 RESERVATION_ALREADY_SETTLED       → ALREADY_SETTLED  (committed; nothing held)
      404 RESERVATION_NOT_FOUND             → NOT_FOUND        (nothing held under that id)
      anything else (5xx, 401/403, timeout, other 4xx/409 codes) → FAILED (a hold MAY remain)
  * `refund_reservation()` is UNCHANGED for existing callers: True only on 2xx, False otherwise.
  * `BillingServiceError` gains an optional `.code` (None when absent) — constructor stays compatible.
"""

import httpx
import pytest

from ab0t_quota.billing.clients import BillingServiceClient, BillingServiceError


def _client(status: int, body: dict) -> BillingServiceClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body)
    c = BillingServiceClient("http://test:8002", "test_key")
    c.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return c


def _outcome_enum():
    from ab0t_quota.billing.clients import RefundOutcome
    return RefundOutcome


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body,expected", [
    (200, {"status": "refunded", "reservation_id": "r1", "refunded_amount": "0.07"}, "REFUNDED"),
    (409, {"detail": "Reservation is not active", "code": "RESERVATION_NOT_ACTIVE"}, "ALREADY_TERMINAL"),
    (409, {"detail": "Reservation has already been settled", "code": "RESERVATION_ALREADY_SETTLED"}, "ALREADY_SETTLED"),
    (404, {"detail": "Reservation not found or expired", "code": "RESERVATION_NOT_FOUND"}, "NOT_FOUND"),
    (409, {"detail": "Conflict", "code": "INSUFFICIENT_RESERVED_STATE"}, "FAILED"),
    (409, {"detail": "Reservation is not active"}, "FAILED"),          # no code ⇒ cannot prove nothing is held
    (404, {"detail": "Reservation not found"}, "FAILED"),              # e.g. org-mismatch 404 without a code
    (500, {"detail": "Failed to refund reservation"}, "FAILED"),
    (503, {"detail": "Service temporarily unavailable"}, "FAILED"),
    (403, {"detail": "Forbidden"}, "FAILED"),
])
async def test_refund_outcome_is_typed_from_billing_code(status, body, expected):
    RefundOutcome = _outcome_enum()
    outcome = await _client(status, body).refund_reservation_outcome("org-1", "r1", reason="launch_failed")
    assert outcome is getattr(RefundOutcome, expected)


@pytest.mark.asyncio
async def test_transport_timeout_is_failed_not_raised():
    RefundOutcome = _outcome_enum()

    async def handler(request):
        raise httpx.ReadTimeout("slow", request=request)
    c = BillingServiceClient("http://test:8002", "k")
    c.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert await c.refund_reservation_outcome("org-1", "r1") is RefundOutcome.FAILED


def test_outcome_says_whether_a_hold_may_remain():
    RefundOutcome = _outcome_enum()
    assert RefundOutcome.FAILED.hold_may_remain is True
    for o in (RefundOutcome.REFUNDED, RefundOutcome.ALREADY_TERMINAL,
              RefundOutcome.ALREADY_SETTLED, RefundOutcome.NOT_FOUND):
        assert o.hold_may_remain is False


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body,expected", [
    (200, {"status": "refunded"}, True),
    (409, {"detail": "Reservation is not active", "code": "RESERVATION_NOT_ACTIVE"}, False),
    (500, {"detail": "boom"}, False),
])
async def test_refund_reservation_bool_is_unchanged(status, body, expected):
    assert await _client(status, body).refund_reservation("org-1", "r1") is expected


def test_billing_service_error_is_backward_compatible():
    e = BillingServiceError(409, "Reservation is not active")
    assert e.status_code == 409 and e.detail == "Reservation is not active"
    assert getattr(e, "code", "missing") is None
    e2 = BillingServiceError(409, "x", code="RESERVATION_NOT_ACTIVE")
    assert e2.code == "RESERVATION_NOT_ACTIVE"
