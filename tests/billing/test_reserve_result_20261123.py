"""Typed reserve outcome + optional request_id (0.6.10, additive).

THE GAP. `reserve_funds` returns None on 402 and throws billing's body away
(`{"detail": {"error": "insufficient_balance", "available_balance", "requested_amount",
"required_topup"}}`), raises on every 429 (a daily/monthly cap and
the per-org rate limit look the same), and sends no `request_id`, so a retried reserve outside
billing's short fingerprint window is a SECOND hold.

THE CONTRACT pinned here:
  * `reserve_funds_result()` → ReserveResult: RESERVED (id, amount, expiry, available) ·
    INSUFFICIENT_FUNDS (billing's numbers as Decimal) · LIMITED (billing's error code, else
    "rate_limited"); anything else RAISES BillingServiceError (fail closed).
  * `request_id` rides the body only when given; `reserve_funds()` without it sends the exact body
    it always sent.
  * `BillingServiceError.body` carries the parsed JSON error body (None when not JSON).
"""

import json
from decimal import Decimal

import httpx
import pytest

from ab0t_quota.billing.clients import (
    BillingServiceClient,
    BillingServiceError,
    ReserveOutcome,
)


def _client(status: int, body, seen: list | None = None) -> BillingServiceClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(request.content))
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)
    c = BillingServiceClient("http://test:8002", "test_key")
    c.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return c


@pytest.mark.asyncio
async def test_reserved_is_typed_with_billing_numbers():
    c = _client(200, {"reservation_id": "reservation_abc", "reserved_amount": "0.35",
                      "expires_at": "2026-11-24T10:00:00+00:00", "available_balance": "4.65",
                      "session_id": "s"})
    r = await c.reserve_funds_result("org-1", "u-1", "0.35", request_id="launch-1")
    assert r.outcome is ReserveOutcome.RESERVED and r.reserved
    assert r.reservation_id == "reservation_abc"
    assert r.reserved_amount == Decimal("0.35")
    assert r.available_balance == Decimal("4.65")
    assert r.expires_at == "2026-11-24T10:00:00+00:00"
    assert r.request_id == "launch-1"


@pytest.mark.asyncio
async def test_402_keeps_billing_numbers():
    c = _client(402, {"detail": {"error": "insufficient_balance", "message": "Insufficient balance for reservation",
                                 "available_balance": "0.10", "requested_amount": "0.35",
                                 "required_topup": "0.25"}})
    r = await c.reserve_funds_result("org-1", "u-1", "0.35")
    assert r.outcome is ReserveOutcome.INSUFFICIENT_FUNDS and not r.reserved
    assert (r.available_balance, r.requested_amount, r.required_topup) == (
        Decimal("0.10"), Decimal("0.35"), Decimal("0.25"))
    assert r.reason == "insufficient_balance"


@pytest.mark.asyncio
async def test_402_without_structured_body_is_still_insufficient_funds_with_none_numbers():
    r = await _client(402, "Payment Required").reserve_funds_result("org-1", "u-1", "1")
    assert r.outcome is ReserveOutcome.INSUFFICIENT_FUNDS
    assert r.available_balance is None and r.required_topup is None   # absent is never 0


@pytest.mark.asyncio
@pytest.mark.parametrize("body,reason", [
    ({"detail": {"error": "daily_limit_exceeded", "message": "x"}}, "daily_limit_exceeded"),
    ({"detail": {"error": "monthly_limit_exceeded", "message": "x"}}, "monthly_limit_exceeded"),
    ({"detail": "Reserve rate limit exceeded (60/min/org)."}, "rate_limited"),
])
async def test_429_is_limited_with_billing_reason(body, reason):
    r = await _client(429, body).reserve_funds_result("org-1", "u-1", "1")
    assert r.outcome is ReserveOutcome.LIMITED
    assert r.reason == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 500, 503])
async def test_other_failures_raise_fail_closed(status):
    with pytest.raises(BillingServiceError) as ei:
        await _client(status, {"detail": "nope"}).reserve_funds_result("org-1", "u-1", "1")
    assert ei.value.status_code == status


@pytest.mark.asyncio
async def test_2xx_without_reservation_id_raises():
    with pytest.raises(BillingServiceError):
        await _client(200, {"reserved_amount": "1"}).reserve_funds_result("org-1", "u-1", "1")


@pytest.mark.asyncio
async def test_request_id_only_on_the_wire_when_given():
    seen: list = []
    c = _client(200, {"reservation_id": "r1"}, seen)
    await c.reserve_funds("org-1", "u-1", "1")
    await c.reserve_funds("org-1", "u-1", "1", request_id="attempt-7")
    await c.reserve_funds_result("org-1", "u-1", "1")
    assert "request_id" not in seen[0]
    assert seen[1]["request_id"] == "attempt-7"
    assert "request_id" not in seen[2]


@pytest.mark.asyncio
async def test_reserve_funds_body_is_byte_for_byte_unchanged_without_request_id():
    seen: list = []
    c = _client(200, {"reservation_id": "r1"}, seen)
    await c.reserve_funds("org-1", "u-1", "0.5", tool_id="t", session_id="s",
                          operation_type="compute", metadata={"k": "v"})
    assert seen[0] == {"org_id": "org-1", "user_id": "u-1", "tool_id": "t", "estimated_cost": "0.5",
                       "session_id": "s", "operation_type": "compute", "metadata": {"k": "v"}}


@pytest.mark.asyncio
async def test_reserve_funds_402_still_returns_none():
    assert await _client(402, {"detail": {"error": "insufficient_balance"}}).reserve_funds("o", "u", "1") is None


@pytest.mark.asyncio
async def test_billing_service_error_carries_parsed_body():
    with pytest.raises(BillingServiceError) as ei:
        await _client(409, {"detail": "Reservation is not active", "code": "RESERVATION_NOT_ACTIVE"}).get_balance("o")
    assert ei.value.body == {"detail": "Reservation is not active", "code": "RESERVATION_NOT_ACTIVE"}
    assert ei.value.code == "RESERVATION_NOT_ACTIVE"
    with pytest.raises(BillingServiceError) as ei2:
        await _client(500, "Internal Server Error").get_balance("o")
    assert ei2.value.body is None


def test_billing_service_error_constructor_stays_compatible():
    e = BillingServiceError(503, "down")
    assert (e.status_code, e.detail, e.code, e.body) == (503, "down", None, None)
