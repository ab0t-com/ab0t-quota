"""Typed commit outcome + the client's overrun option (0.6.10, additive).

THE GAP. `commit_reservation()` returns False for EVERY billing error (clients.py), so a caller that
over-ran its hold cannot tell "insufficient funds — nothing charged, the hold is still live" from
"already settled" from "billing is down" — and it can only send the deprecated caller-priced body
(no started_at/stopped_at), so it could never use billing's record-debt commit. Worse:
called with its default `actual_usage={}` the body fails billing's usage-record validation and billing
answers 500, so the method can never succeed without `actual_usage`.

THE CONTRACT pinned here:
  * `commit_reservation_result()` -> CommitResult; CommitOutcome classified from status + billing's
    stable code (never the text): COMMITTED / RECORDED_DEBT / INSUFFICIENT_FUNDS / ALREADY_SETTLED /
    NOT_ACTIVE / NOT_FOUND / CONFLICT / UNAVAILABLE / FAILED. Never raises for a billing answer or a
    transport failure; ValueError (no network) for a request billing would refuse or could not price.
  * Billing-priced inputs + `on_insufficient_funds` ride the body only when given.
  * `commit_reservation()` (bool): signature and wire body UNCHANGED.
  * `FakeBilling.commit_reservation_result()` — same validation, real classification, scriptable.
"""

import inspect
import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from ab0t_quota.billing import CommitOutcome as ExportedOutcome, CommitResult as ExportedResult
from ab0t_quota.billing.clients import BillingServiceClient, CommitOutcome, CommitResult
from ab0t_quota.billing.testing import FakeBilling

pytestmark = pytest.mark.asyncio

T_START = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)
T_STOP = datetime(2026, 11, 20, 13, 0, tzinfo=timezone.utc)


def _client(status: int = 200, body=None, seen: list | None = None, raise_exc=None) -> BillingServiceClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(json.loads(request.content))
        if raise_exc is not None:
            raise raise_exc
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body if body is not None else {})
    c = BillingServiceClient("http://test:8002", "test_key", service_name="sandbox-platform")
    c.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return c


def _ok(**extra):
    return {"status": "committed", "reservation_id": "res-1", "reserved_amount": "0.50",
            "actual_cost": "3.00", "refunded_amount": "0", "message": "m", **extra}


async def _commit(c, **kw):
    kw.setdefault("started_at", T_START)
    kw.setdefault("stopped_at", T_STOP)
    kw.setdefault("hourly_rate", Decimal("1.00"))
    return await c.commit_reservation_result("org-1", "res-1", **kw)


# --- success ------------------------------------------------------------------------------------

async def test_committed_billing_priced_sends_the_inputs_and_no_policy_key():
    seen: list = []
    r = await _commit(_client(200, _ok(), seen))
    assert r.outcome is CommitOutcome.COMMITTED and r.accounted and not r.hold_may_remain
    assert (r.reserved_amount, r.actual_cost, r.refunded_amount) == (Decimal("0.50"), Decimal("3.00"), Decimal("0"))
    assert r.unfunded_overrun is None and r.commit_mode is None and r.status_code is None
    body = seen[0]
    assert body["started_at"] == T_START.isoformat() and body["stopped_at"] == T_STOP.isoformat()
    assert body["hourly_rate"] == "1.00"
    assert "allocation_fee" not in body
    assert "on_insufficient_funds" not in body, "absent = the body billing has always seen"
    # the usage-record shape billing's /commit validates even on the billing-priced path
    usage = body["actual_usage"]
    assert {"org_id", "user_id", "tool_id", "session_id", "cost", "platform_fee"} <= set(usage)
    assert usage["tool_id"] == "sandbox-platform" and usage["reservation_id"] == "res-1"


async def test_recorded_debt_is_typed_with_billing_numbers():
    seen: list = []
    r = await _commit(_client(200, _ok(commit_mode="record_debt", unfunded_overrun="2.00",
                                       new_balance="-2.00"), seen),
                      on_insufficient_funds="record_debt")
    assert r.outcome is CommitOutcome.RECORDED_DEBT and r.accounted
    assert r.unfunded_overrun == Decimal("2.00") and r.new_balance == Decimal("-2.00")
    assert r.commit_mode == "record_debt"
    assert seen[0]["on_insufficient_funds"] == "record_debt"


async def test_record_debt_with_an_affordable_overrun_is_committed():
    r = await _commit(_client(200, _ok(commit_mode="record_debt", unfunded_overrun="0", new_balance="4")),
                      on_insufficient_funds="record_debt")
    assert r.outcome is CommitOutcome.COMMITTED and r.commit_mode == "record_debt"
    assert r.unfunded_overrun == Decimal("0")


async def test_an_older_billing_that_ignores_the_option_is_visible():
    r = await _commit(_client(200, _ok()), on_insufficient_funds="record_debt")
    assert r.outcome is CommitOutcome.COMMITTED
    assert r.commit_mode is None, "the caller can tell its option was NOT honoured"


async def test_explicit_refuse_is_sent_when_given():
    seen: list = []
    await _commit(_client(200, _ok(), seen), on_insufficient_funds="refuse")
    assert seen[0]["on_insufficient_funds"] == "refuse"


async def test_caller_priced_with_actual_usage_is_still_supported():
    seen: list = []
    usage = {"org_id": "org-1", "user_id": "u", "tool_id": "t", "session_id": "s", "cost": "3",
             "platform_fee": "0"}
    r = await _client(200, _ok(), seen).commit_reservation_result("org-1", "res-1", actual_usage=usage)
    assert r.outcome is CommitOutcome.COMMITTED
    assert seen[0] == {"reservation_id": "res-1", "actual_usage": usage}


# --- refusals and failures ----------------------------------------------------------------------

@pytest.mark.parametrize("status,body,outcome", [
    (402, {"detail": "Insufficient balance for additional charge", "code": "INSUFFICIENT_BALANCE"},
     CommitOutcome.INSUFFICIENT_FUNDS),
    (402, "Payment Required", CommitOutcome.INSUFFICIENT_FUNDS),
    (409, {"detail": "x", "code": "RESERVATION_ALREADY_SETTLED"}, CommitOutcome.ALREADY_SETTLED),
    (409, {"detail": "x", "code": "RESERVATION_NOT_ACTIVE"}, CommitOutcome.NOT_ACTIVE),
    (409, {"detail": "x", "code": "CONCURRENT_MODIFICATION"}, CommitOutcome.CONFLICT),
    (409, {"detail": "x", "code": "RESERVATION_COMMIT_CONFLICT"}, CommitOutcome.CONFLICT),
    (409, {"detail": "Prior commit request did not complete; retry with same reservation_id"},
     CommitOutcome.FAILED),
    (404, {"detail": "x", "code": "RESERVATION_NOT_FOUND"}, CommitOutcome.NOT_FOUND),
    (404, {"detail": "Reservation not found"}, CommitOutcome.NOT_FOUND),
    (404, {"detail": "x", "code": "BILLING_ACCOUNT_NOT_FOUND"}, CommitOutcome.FAILED),
    (422, {"detail": "record_debt requires a billing-priced commit",
           "code": "RECORD_DEBT_REQUIRES_BILLING_PRICING"}, CommitOutcome.FAILED),
    (403, {"detail": "Forbidden"}, CommitOutcome.FAILED),
    (500, {"detail": "Failed to commit reservation", "code": "COMMIT_FAILED"}, CommitOutcome.UNAVAILABLE),
    (503, {"detail": "Service temporarily unavailable"}, CommitOutcome.UNAVAILABLE),
])
async def test_error_answers_are_classified_by_status_and_code(status, body, outcome):
    r = await _commit(_client(status, body))
    assert r.outcome is outcome
    assert r.status_code == status
    assert not (r.outcome.accounted and r.outcome is not CommitOutcome.ALREADY_SETTLED)


async def test_insufficient_funds_means_nothing_charged_and_the_hold_may_remain():
    r = await _commit(_client(402, {"detail": "x", "code": "INSUFFICIENT_BALANCE"}))
    assert not r.accounted and r.hold_may_remain and not r.retryable


@pytest.mark.parametrize("exc", [
    httpx.ConnectError("refused"),
    httpx.ReadTimeout("slow"),
    httpx.RemoteProtocolError("peer closed"),
])
async def test_transport_failures_are_unavailable_never_committed(exc):
    r = await _commit(_client(raise_exc=exc))
    assert r.outcome is CommitOutcome.UNAVAILABLE
    assert not r.accounted and r.hold_may_remain and r.retryable


async def test_a_2xx_without_json_is_unknown_not_committed():
    r = await _commit(_client(200, "<html>proxy page</html>"))
    assert r.outcome is CommitOutcome.UNAVAILABLE


async def test_outcome_helpers_table():
    accounted = {CommitOutcome.COMMITTED, CommitOutcome.RECORDED_DEBT, CommitOutcome.ALREADY_SETTLED}
    retryable = {CommitOutcome.CONFLICT, CommitOutcome.UNAVAILABLE}
    for o in CommitOutcome:
        assert o.accounted is (o in accounted), o
        assert o.retryable is (o in retryable), o
        if o.accounted:
            assert not o.hold_may_remain, o
    assert not CommitOutcome.NOT_ACTIVE.hold_may_remain and not CommitOutcome.NOT_FOUND.hold_may_remain


# --- local validation (no network) --------------------------------------------------------------

@pytest.mark.parametrize("kwargs", [
    {"on_insufficient_funds": "record_debt"},                                   # caller-priced debt
    # The case above also trips "nothing to price" first, so on its own it never isolated the record_debt guard
    # (a mutant that allowed caller-priced debt still passed). This one has caller-priced usage, so ONLY the guard
    # can refuse it.
    {"on_insufficient_funds": "record_debt", "actual_usage": {"cost": "1"}},    # caller-priced debt WITH usage
    {"on_insufficient_funds": "record_debt", "started_at": T_START},            # half the lifetime
    {"started_at": T_START},
    {"stopped_at": T_STOP},
    {"on_insufficient_funds": "allow_negative", "started_at": T_START, "stopped_at": T_STOP},
    {},                                                                         # nothing to price
])
async def test_requests_billing_would_refuse_raise_before_any_network(kwargs):
    seen: list = []
    c = _client(200, _ok(), seen)
    with pytest.raises(ValueError):
        await c.commit_reservation_result("org-1", "res-1", **kwargs)
    assert seen == [], "a refused request must not reach billing"


# --- the old method is untouched ----------------------------------------------------------------

async def test_commit_reservation_bool_signature_and_body_unchanged():
    sig = inspect.signature(BillingServiceClient.commit_reservation)
    assert list(sig.parameters) == ["self", "org_id", "reservation_id", "actual_usage"]
    assert sig.parameters["actual_usage"].default is None
    seen: list = []
    assert await _client(200, _ok(), seen).commit_reservation("org-1", "res-1", {"cost": "1"}) is True
    assert seen == [{"reservation_id": "res-1", "actual_usage": {"cost": "1"}}]
    assert await _client(402, {"detail": "x"}).commit_reservation("org-1", "res-1") is False


async def test_exported_from_the_package():
    assert ExportedOutcome is CommitOutcome and ExportedResult is CommitResult


# --- FakeBilling --------------------------------------------------------------------------------

async def _fake_with_hold():
    fake = FakeBilling({"org-1": "10"}, service_name="sandbox-platform")
    rid = (await fake.reserve_funds_result("org-1", "u-1", "2")).reservation_id
    return fake, rid


async def test_fake_commit_follows_billing_classification():
    fake, rid = await _fake_with_hold()
    first = await fake.commit_reservation_result("org-1", rid, started_at=T_START, stopped_at=T_STOP)
    assert first.outcome is CommitOutcome.COMMITTED and fake.reservation(rid).status == "committed"
    again = await fake.commit_reservation_result("org-1", rid, started_at=T_START, stopped_at=T_STOP)
    assert again.outcome is CommitOutcome.ALREADY_SETTLED
    missing = await fake.commit_reservation_result("org-1", "nope", started_at=T_START, stopped_at=T_STOP)
    assert missing.outcome is CommitOutcome.NOT_FOUND
    other_org = await fake.commit_reservation_result("org-2", rid, started_at=T_START, stopped_at=T_STOP)
    assert other_org.outcome is CommitOutcome.NOT_FOUND


async def test_fake_commit_after_refund_is_not_active():
    fake, rid = await _fake_with_hold()
    await fake.refund_reservation_outcome("org-1", rid)
    r = await fake.commit_reservation_result("org-1", rid, started_at=T_START, stopped_at=T_STOP)
    assert r.outcome is CommitOutcome.NOT_ACTIVE


async def test_fake_scripted_insufficient_then_record_debt_story():
    """A client's policy test: refuse -> the hold stays -> retry with record_debt -> recorded."""
    fake, rid = await _fake_with_hold()
    fake.commit_outcomes = [CommitOutcome.INSUFFICIENT_FUNDS, CommitOutcome.RECORDED_DEBT]
    first = await fake.commit_reservation_result("org-1", rid, started_at=T_START, stopped_at=T_STOP)
    assert first.outcome is CommitOutcome.INSUFFICIENT_FUNDS
    assert fake.reservation(rid).status == "reserved", "a refused commit leaves the hold live"
    second = await fake.commit_reservation_result("org-1", rid, started_at=T_START, stopped_at=T_STOP,
                                                  on_insufficient_funds="record_debt")
    assert second.outcome is CommitOutcome.RECORDED_DEBT and second.commit_mode == "record_debt"
    assert fake.reservation(rid).status == "committed"
    assert [c.get("on_insufficient_funds") for c in fake.commit_calls] == [None, "record_debt"]


async def test_fake_validates_like_the_real_client():
    fake, rid = await _fake_with_hold()
    with pytest.raises(ValueError):
        await fake.commit_reservation_result("org-1", rid, on_insufficient_funds="record_debt")
    assert fake.commit_calls == []
