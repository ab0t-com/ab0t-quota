"""Typed billing funds events + dispatcher (0.6.10, additive).

The wire contract is the one billing publishes:
`event_type` billing.funds_low | billing.funds_exhausted, `trigger` heartbeat | commit_overrun |
settlement_debt, `org_id`, `timestamp`, and per-trigger fields; at-least-once delivery; idempotency
key (reservation_id, event_type, trigger). Pinned here: every transport shape parses to the same
event, non-funds events are IGNORED (shared queue), money is Decimal-or-None, the dispatcher dedups
inside a window, re-arms after it, releases on hook failure, and is LOUD when no hook is registered.
"""

import json
import logging
from decimal import Decimal

import pytest

from ab0t_quota.billing.funds_events import (
    DispatchResult,
    FundsEventDispatcher,
    FundsEventKind,
    InMemoryEventDedup,
    parse_funds_event,
)

HEARTBEAT_EXHAUSTED = {
    "event_type": "billing.funds_exhausted", "trigger": "heartbeat", "org_id": "org-1",
    "timestamp": "2026-11-23T10:00:00+00:00", "reservation_id": "reservation_1", "resource_id": "box-1",
    "state": "exhausted", "accrued": "1.000000", "hold_amount": "1.000000", "available": "0",
    "hourly_rate": "0.25", "started_at": "2026-11-23T06:00:00+00:00", "runway_seconds": 0,
}
HEARTBEAT_LOW = {**HEARTBEAT_EXHAUSTED, "event_type": "billing.funds_low", "state": "low",
                 "accrued": "0.90", "runway_seconds": 1440}
COMMIT_OVERRUN = {
    "event_type": "billing.funds_exhausted", "trigger": "commit_overrun", "org_id": "org-1",
    "timestamp": "2026-11-23T10:20:00Z", "reservation_id": "reservation_1", "actual_cost": "1.083334",
    "reserved_amount": "1.000000", "unfunded_overrun": "0.083334", "new_balance": "-0.083334",
}
SETTLEMENT_DEBT = {
    "event_type": "billing.funds_exhausted", "trigger": "settlement_debt", "org_id": "org-1",
    "timestamp": "2026-11-23T10:20:00Z", "reservation_id": "reservation_2", "settlement_key": "reservation_2",
    "actual_cost": "3.10", "new_balance": "-1.10",
}


def _sqs(payload):
    return {"MessageId": "m1", "Body": json.dumps({"Type": "Notification", "Message": json.dumps(payload)})}


@pytest.mark.parametrize("shape", [
    lambda p: _sqs(p),                                                    # boto3 SQS entry, SNS envelope
    lambda p: {"Type": "Notification", "Message": json.dumps(p)},        # SNS envelope
    lambda p: json.dumps({"Type": "Notification", "Message": json.dumps(p)}),
    lambda p: json.dumps(p),                                              # raw-delivery JSON
    lambda p: json.dumps(p).encode(),
    lambda p: dict(p),
])
def test_every_transport_shape_parses_to_the_same_event(shape):
    ev = parse_funds_event(shape(HEARTBEAT_EXHAUSTED))
    assert ev.kind is FundsEventKind.EXHAUSTED
    assert ev.event_type == "billing.funds_exhausted"
    assert (ev.trigger, ev.org_id, ev.reservation_id, ev.resource_id) == ("heartbeat", "org-1", "reservation_1", "box-1")
    assert ev.accrued == Decimal("1.000000") and ev.available == Decimal("0")
    assert ev.hourly_rate == Decimal("0.25") and ev.runway_seconds == 0
    assert ev.started_at.isoformat() == "2026-11-23T06:00:00+00:00"
    assert ev.is_running_resource and ev.is_debt


def test_kind_event_type_matches_billing_wire_names():
    assert FundsEventKind.LOW.event_type == "billing.funds_low"
    assert FundsEventKind.EXHAUSTED.event_type == "billing.funds_exhausted"


def test_low_is_running_and_not_debt():
    ev = parse_funds_event(HEARTBEAT_LOW)
    assert ev.kind is FundsEventKind.LOW and ev.is_running_resource and not ev.is_debt
    assert ev.runway_seconds == 1440


@pytest.mark.parametrize("payload", [COMMIT_OVERRUN, SETTLEMENT_DEBT])
def test_after_stop_triggers_are_debt_but_not_running(payload):
    ev = parse_funds_event(payload)
    assert ev.is_debt and not ev.is_running_resource
    assert ev.new_balance < 0


def test_commit_overrun_fields_and_absent_money_is_none():
    ev = parse_funds_event(COMMIT_OVERRUN)
    assert ev.unfunded_overrun == Decimal("0.083334")
    assert ev.accrued is None and ev.hold_amount is None       # absent ⇒ None, never 0
    assert ev.timestamp.tzinfo is not None                      # "Z" accepted


@pytest.mark.parametrize("other", [
    {"event_type": "tier.changed", "org_id": "o"},
    {"event_type": "billing.hold_expired", "org_id": "o"},     # unknown billing kind: not ours (yet)
    {"event_type": "resource.heartbeat", "org_id": "o"},
    {"no_event_type": True},
    ["not", "a", "dict"],
])
def test_non_funds_events_are_none(other):
    assert parse_funds_event(other) is None


def test_funds_event_without_org_is_malformed():
    with pytest.raises(ValueError):
        parse_funds_event({**HEARTBEAT_LOW, "org_id": ""})


def test_garbage_json_raises():
    with pytest.raises(ValueError):
        parse_funds_event("{not json")


def test_unreadable_money_is_none_and_kept_in_raw():
    ev = parse_funds_event({**HEARTBEAT_LOW, "accrued": "lots"})
    assert ev.accrued is None and ev.raw["accrued"] == "lots"


def test_dedup_key_is_billing_documented_key():
    ev = parse_funds_event(HEARTBEAT_EXHAUSTED)
    assert ev.dedup_key == "reservation_1|billing.funds_exhausted|heartbeat"
    assert parse_funds_event(COMMIT_OVERRUN).dedup_key != ev.dedup_key   # different trigger


# ---------------------------------------------------------------- dispatcher

@pytest.mark.asyncio
async def test_dispatch_routes_by_kind_and_dedups():
    seen = []
    d = FundsEventDispatcher(on_low=lambda e: seen.append(("low", e.reservation_id)),
                             on_exhausted=lambda e: seen.append(("exhausted", e.trigger)))
    assert await d.handle(_sqs(HEARTBEAT_LOW)) is DispatchResult.HANDLED
    assert await d.handle(_sqs(HEARTBEAT_LOW)) is DispatchResult.DUPLICATE
    assert await d.handle(_sqs(HEARTBEAT_EXHAUSTED)) is DispatchResult.HANDLED
    assert await d.handle(_sqs(COMMIT_OVERRUN)) is DispatchResult.HANDLED     # different trigger
    assert seen == [("low", "reservation_1"), ("exhausted", "heartbeat"), ("exhausted", "commit_overrun")]


@pytest.mark.asyncio
async def test_async_hooks_are_awaited():
    seen = []

    async def on_exhausted(e):
        seen.append(e.org_id)
    d = FundsEventDispatcher(on_exhausted=on_exhausted)
    assert await d.handle(HEARTBEAT_EXHAUSTED) is DispatchResult.HANDLED
    assert seen == ["org-1"]


@pytest.mark.asyncio
async def test_a_rearmed_transition_is_delivered_again_after_the_window():
    now = [0.0]
    d = FundsEventDispatcher(on_low=lambda e: None,
                             dedup=InMemoryEventDedup(ttl_seconds=60, clock=lambda: now[0]))
    assert await d.handle(HEARTBEAT_LOW) is DispatchResult.HANDLED
    now[0] = 59
    assert await d.handle(HEARTBEAT_LOW) is DispatchResult.DUPLICATE
    now[0] = 61
    assert await d.handle(HEARTBEAT_LOW) is DispatchResult.HANDLED


@pytest.mark.asyncio
async def test_hook_failure_releases_the_claim_so_redelivery_retries():
    calls = []

    def flaky(e):
        calls.append(e)
        if len(calls) == 1:
            raise RuntimeError("could not stop the box")
    d = FundsEventDispatcher(on_exhausted=flaky)
    with pytest.raises(RuntimeError):
        await d.handle(HEARTBEAT_EXHAUSTED)
    assert await d.handle(HEARTBEAT_EXHAUSTED) is DispatchResult.HANDLED
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_no_hook_is_loud_not_silent(caplog):
    d = FundsEventDispatcher(on_low=lambda e: None)
    with caplog.at_level(logging.WARNING, logger="ab0t_quota.billing.funds_events"):
        assert await d.handle(HEARTBEAT_EXHAUSTED) is DispatchResult.NO_HOOK
    assert any(r.levelno >= logging.ERROR and "NO hook" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_ignored_and_malformed():
    d = FundsEventDispatcher(on_low=lambda e: None, on_exhausted=lambda e: None)
    assert await d.handle({"event_type": "tier.changed", "org_id": "o"}) is DispatchResult.IGNORED
    assert await d.handle("{nope") is DispatchResult.MALFORMED
    assert await d.handle({**HEARTBEAT_LOW, "org_id": None}) is DispatchResult.MALFORMED


@pytest.mark.asyncio
async def test_dedup_none_calls_the_hook_every_time():
    seen = []
    d = FundsEventDispatcher(on_low=seen.append, dedup=None)
    await d.handle(HEARTBEAT_LOW)
    await d.handle(HEARTBEAT_LOW)
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_dedup_store_is_bounded():
    dd = InMemoryEventDedup(ttl_seconds=3600, max_entries=3)
    for i in range(10):
        assert await dd.claim(f"k{i}")
    assert len(dd._seen) <= 3
