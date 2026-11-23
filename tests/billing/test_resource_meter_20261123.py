"""ResourceMeter + FakeBilling (0.6.10, additive).

What a client used to have to REMEMBER, and what is pinned here as happening by itself:
  * every heartbeat carries hourly_rate + allocation_fee + started_at (billing's funded hold engages
    only then — an unpriced heartbeat is a silent TTL-only extension);
  * heartbeats are scheduled; a stop carries start, stop, rate and fee; leaving a session stops it,
    a never-started run is refunded, never charged;
  * reserve retries reuse one request_id (no second hold); each launch gets a fresh one;
  * prices come from pricing.products when declared (incomplete pricing refused at CONSTRUCTION);
  * a missing billing client / emitter / topic, or billing OFF, fails at construction;
  * funds events reach the client's hook with the run; with no hook they are loud and recorded.
The fake prices nothing (billing owns the cost law) — it records and lets the test drive signals.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from ab0t_quota.billing.clients import BillingServiceError, RefundOutcome
from ab0t_quota.billing.funds_events import DispatchResult
from ab0t_quota.billing.lifecycle import LifecycleEmitter
from ab0t_quota.billing.meter import (
    InsufficientFundsError,
    MeterConfigError,
    MeterStateError,
    ReservationLimitedError,
    ResourceMeter,
    strict_price_book,
)
from ab0t_quota.billing.testing import FakeBilling

T0 = datetime(2026, 11, 23, 6, 0, tzinfo=timezone.utc)
PRICING = {"products": {
    "vm": {"variants": {
        "small": {"price_per_hour": "0.25", "allocation_price": "0.01", "default": True},
        "large": {"price_per_hour": "1.00", "allocation_price": "0"},
    }},
}}


def _meter(fake=None, **kw):
    fake = fake or FakeBilling({"org-1": "5"})
    kw.setdefault("heartbeat_interval_seconds", 0.01)
    return fake, ResourceMeter(billing=fake, emitter=fake, **kw)


def _args(**over):
    base = dict(org_id="org-1", user_id="u-1", resource_id="box-1", resource_type="vm",
                hourly_rate="0.25", allocation_fee="0.01")
    base.update(over)
    return base


# ---------------------------------------------------------------- construction fails loudly

@pytest.mark.parametrize("billing", [None, object()])
def test_construction_requires_a_billing_client(billing):
    with pytest.raises(MeterConfigError, match="billing client"):
        ResourceMeter(billing=billing, emitter=FakeBilling())


@pytest.mark.parametrize("emitter", [None, object()])
def test_construction_requires_an_emitter(emitter):
    with pytest.raises(MeterConfigError, match="lifecycle emitter"):
        ResourceMeter(billing=FakeBilling(), emitter=emitter)


def test_construction_refuses_an_emitter_without_a_topic():
    fake = FakeBilling(topic_configured=False)
    with pytest.raises(MeterConfigError, match="no SNS topic"):
        ResourceMeter(billing=fake, emitter=fake)
    ResourceMeter(billing=fake, emitter=fake, allow_missing_topic=True)  # knowingly accepted


def test_real_emitter_without_topic_is_refused(monkeypatch):
    monkeypatch.delenv("AB0T_MESH_SNS_LIFECYCLE_TOPIC_ARN", raising=False)
    monkeypatch.delenv("SNS_LIFECYCLE_TOPIC_ARN", raising=False)
    emitter = LifecycleEmitter(outbox_enabled=False)
    assert emitter.topic_configured is False
    with pytest.raises(MeterConfigError, match="no SNS topic"):
        ResourceMeter(billing=FakeBilling(), emitter=emitter)
    with_topic = LifecycleEmitter(sns_topic_arn="arn:aws:sns:us-east-1:000000000000:lifecycle", outbox_enabled=False)
    assert with_topic.topic_configured is True


def test_construction_refuses_billing_off():
    fake = FakeBilling()
    fake.billing_status = lambda: "OFF — no durable outbox"
    with pytest.raises(MeterConfigError, match="OFF"):
        ResourceMeter(billing=fake, emitter=fake)


@pytest.mark.parametrize("kw", [{"heartbeat_interval_seconds": 0}, {"hold_hours": 0}, {"hold_hours": "x"}])
def test_construction_refuses_bad_settings(kw):
    with pytest.raises(MeterConfigError):
        _meter(**kw)


def test_slow_heartbeat_is_allowed_but_logged(caplog):
    with caplog.at_level(logging.WARNING, logger="ab0t_quota.billing.meter"):
        _meter(heartbeat_interval_seconds=1800)
    assert any("low-water" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("pricing,needle", [
    ({}, "no products"),
    ({"products": {"vm": {"variants": {"small": {"allocation_price": "0"}}}}}, "missing price_per_hour"),
    ({"products": {"vm": {"variants": {"small": {"price_per_hour": "0.1"}}}}}, "missing allocation_price"),
    ({"products": {"vm": {"variants": {"small": {"price_per_hour": "0", "allocation_price": "0"}}}}}, "not allowed"),
    ({"products": {"vm": {"variants": {}}}}, "no variants"),
])
def test_incomplete_pricing_is_refused_at_construction(pricing, needle):
    with pytest.raises(MeterConfigError, match=needle):
        _meter(pricing=pricing)


def test_strict_price_book_accepts_complete_pricing():
    book = strict_price_book(PRICING)
    assert book.costs("vm") == (Decimal("0.25"), Decimal("0.01"))            # the one default
    assert book.costs("vm", "large") == (Decimal("1.00"), Decimal("0"))


def test_price_book_never_guesses_a_default_variant():
    two_no_default = {"products": {"vm": {"variants": {
        "a": {"price_per_hour": "1", "allocation_price": "0"},
        "b": {"price_per_hour": "2", "allocation_price": "0"}}}}}
    book = strict_price_book(two_no_default)
    with pytest.raises(MeterConfigError, match="mark exactly one default"):
        book.costs("vm")
    assert book.costs("vm", "b") == (Decimal("2"), Decimal("0"))
    with pytest.raises(MeterConfigError, match="not declared"):
        book.costs("vm", "c")
    single = strict_price_book({"products": {"job": {"variants": {"only": {"price_per_hour": "3", "allocation_price": "0"}}}}})
    assert single.costs("job") == (Decimal("3"), Decimal("0"))


# ---------------------------------------------------------------- reserve

@pytest.mark.asyncio
@pytest.mark.parametrize("over,needle", [
    ({"hourly_rate": None}, "price is required"),
    ({"hourly_rate": "0"}, "hourly_rate must be > 0"),
    ({"hourly_rate": "-1"}, "hourly_rate must be > 0"),
    ({"allocation_fee": "-0.01"}, "allocation_fee"),
    ({"org_id": " "}, "org_id"),
    ({"resource_id": ""}, "resource_id"),
    ({"hourly_rate": "nan"}, "finite"),
])
async def test_reserve_refuses_the_silent_paths_before_money_moves(over, needle):
    fake, meter = _meter()
    with pytest.raises(MeterConfigError, match=needle):
        await meter.reserve(**_args(**over))
    assert fake.reserve_calls == []


@pytest.mark.asyncio
async def test_reserve_sizes_the_hold_and_sends_a_fresh_request_id_per_launch():
    fake, meter = _meter()
    a = await meter.reserve(**_args())
    b = await meter.reserve(**_args(resource_id="box-2"))
    first, second = fake.reserve_calls
    assert Decimal(first["estimated_cost"]) == Decimal("0.26")          # fee + 1 h
    assert first["operation_type"] == "vm" and first["session_id"] == "box-1"
    assert first["request_id"] and first["request_id"] != second["request_id"]
    assert a.reservation_id != b.reservation_id
    assert fake.reservation(a.reservation_id).status == "reserved"


@pytest.mark.asyncio
async def test_reserve_from_declared_pricing_tags_product_and_variant():
    fake, meter = _meter(pricing=PRICING)
    run = await meter.reserve(org_id="org-1", user_id="u", resource_id="b", product="vm", variant="large")
    assert run.hourly_rate == Decimal("1.00") and run.allocation_fee == Decimal("0")
    assert run.resource_type == "vm"
    assert run.metadata == {"product": "vm", "variant": "large"}
    await run.started(started_at=T0)
    assert fake.events("started")[0]["metadata"] == {"product": "vm", "variant": "large"}
    await run.stop()
    assert fake.events("stopped")[0]["metadata"] == {"product": "vm", "variant": "large"}


@pytest.mark.asyncio
async def test_product_and_explicit_rate_are_mutually_exclusive():
    _, meter = _meter(pricing=PRICING)
    with pytest.raises(MeterConfigError, match="not both"):
        await meter.reserve(org_id="org-1", user_id="u", resource_id="b", product="vm", hourly_rate="1")
    with pytest.raises(MeterConfigError, match="not declared"):
        await meter.reserve(org_id="org-1", user_id="u", resource_id="b", product="gpu")
    _, bare = _meter()
    with pytest.raises(MeterConfigError, match="pricing="):
        await bare.reserve(org_id="org-1", user_id="u", resource_id="b", product="vm")


@pytest.mark.asyncio
async def test_insufficient_funds_is_typed_with_budget_exceeded_shape():
    fake, meter = _meter(FakeBilling({"org-1": "0.10"}))
    with pytest.raises(InsufficientFundsError) as ei:
        await meter.reserve(**_args())
    err = ei.value.to_api_error()
    assert err["error"] == "budget_exceeded"
    assert err["available_balance"] == "0.10" and err["required_topup"] == "0.16"


@pytest.mark.asyncio
async def test_limited_is_typed():
    fake = FakeBilling({"org-1": "5"})
    fake.limited_orgs["org-1"] = "daily_limit_exceeded"
    _, meter = _meter(fake)
    with pytest.raises(ReservationLimitedError) as ei:
        await meter.reserve(**_args())
    assert ei.value.reason == "daily_limit_exceeded"


@pytest.mark.asyncio
async def test_transient_failure_retries_once_with_the_same_request_id():
    fake = FakeBilling({"org-1": "5"})
    fake.reserve_failures.append(BillingServiceError(504, "Billing service timeout"))
    _, meter = _meter(fake)
    run = await meter.reserve(**_args(request_id="launch-42"))
    assert [c["request_id"] for c in fake.reserve_calls] == ["launch-42", "launch-42"]
    assert run.request_id == "launch-42"


@pytest.mark.asyncio
async def test_same_request_id_returns_the_same_reservation_not_a_second_hold():
    fake, meter = _meter()
    a = await meter.reserve(**_args(request_id="launch-1"))
    b = await meter.reserve(**_args(request_id="launch-1"))
    assert a.reservation_id == b.reservation_id
    assert fake.held("org-1") == Decimal("0.26")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 500])
async def test_non_transient_failures_raise_without_retry(status):
    fake = FakeBilling({"org-1": "5"})
    fake.reserve_failures.append(BillingServiceError(status, "no"))
    _, meter = _meter(fake)
    with pytest.raises(BillingServiceError):
        await meter.reserve(**_args())
    assert len(fake.reserve_calls) == 1


# ---------------------------------------------------------------- heartbeats carry the price

@pytest.mark.asyncio
async def test_started_schedules_priced_heartbeats():
    fake, meter = _meter()
    run = await meter.start(**_args(), started_at=T0)
    await asyncio.sleep(0.15)
    beats = fake.heartbeats(run.reservation_id)
    assert len(beats) >= 2
    for b in beats:
        assert b["hourly_rate"] == "0.25" and b["allocation_fee"] == "0.01"
        assert b["started_at"] == T0.isoformat()
    assert fake.unpriced_heartbeats() == []
    assert fake.reservation(run.reservation_id).status == "running"
    await run.stop()


@pytest.mark.asyncio
async def test_heartbeat_emit_failure_does_not_kill_the_loop():
    fake, meter = _meter()
    run = await meter.start(**_args(), started_at=T0)
    real = fake.resource_heartbeat
    calls = {"n": 0}

    async def flaky(**kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("outbox store down")
        return await real(**kw)
    fake.resource_heartbeat = flaky
    await asyncio.sleep(0.15)
    assert run.heartbeat_failures == 1 and run.heartbeats_sent >= 1
    await run.stop()


# ---------------------------------------------------------------- stop / abort / close

@pytest.mark.asyncio
async def test_stop_carries_start_stop_rate_and_fee_and_ends_heartbeats():
    fake, meter = _meter(clock=lambda: T0 + timedelta(hours=2))
    run = await meter.start(**_args(), started_at=T0)
    assert await run.stop(reason="user_stopped") is True
    stop = fake.events("stopped")[-1]
    assert stop["started_at"] == T0.isoformat()
    assert stop["stopped_at"] == (T0 + timedelta(hours=2)).isoformat()
    assert (stop["hourly_rate"], stop["allocation_fee"], stop["reason"]) == ("0.25", "0.01", "user_stopped")
    assert fake.reservation(run.reservation_id).status == "committed"
    n = len(fake.heartbeats())
    await asyncio.sleep(0.04)
    assert len(fake.heartbeats()) == n                    # loop is gone
    assert await run.stop() is True                       # idempotent, no second event
    assert len(fake.events("stopped")) == 1


@pytest.mark.asyncio
async def test_deleted_emits_resource_deleted():
    fake, meter = _meter()
    run = await meter.start(**_args(), started_at=T0)
    await run.stop(reason="user_deleted", deleted=True)
    assert len(fake.events("deleted")) == 1 and fake.events("stopped") == []


@pytest.mark.asyncio
async def test_stop_on_a_never_started_run_refunds_instead():
    fake, meter = _meter()
    run = await meter.reserve(**_args())
    assert await run.stop() is False
    assert run.status == "aborted"
    assert fake.reservation(run.reservation_id).status == "refunded"
    assert fake.events("stopped") == []


@pytest.mark.asyncio
async def test_abort_refuses_to_refund_real_runtime():
    _, meter = _meter()
    run = await meter.start(**_args(), started_at=T0)
    with pytest.raises(MeterStateError):
        await run.abort()
    await run.stop()


@pytest.mark.asyncio
async def test_abort_keeps_the_run_retryable_when_a_hold_may_remain():
    fake, meter = _meter()
    run = await meter.reserve(**_args())
    fake.refund_outcomes.append(RefundOutcome.FAILED)
    assert (await run.abort()) is RefundOutcome.FAILED
    assert run.status == "reserved"
    assert (await run.abort()) is RefundOutcome.REFUNDED
    assert run.status == "aborted"


@pytest.mark.asyncio
async def test_close_does_the_right_thing_for_each_state():
    fake, meter = _meter()
    never = await meter.reserve(**_args())
    await never.close()
    assert fake.reservation(never.reservation_id).status == "refunded"
    running = await meter.start(**_args(resource_id="box-2"), started_at=T0)
    await running.close()
    assert fake.reservation(running.reservation_id).status == "committed"
    await running.close()                                   # finished: nothing
    assert len(fake.events("stopped")) == 1


@pytest.mark.asyncio
async def test_session_commits_on_exit():
    fake, meter = _meter()
    async with meter.session(**_args()) as run:
        assert run.status == "running"
    assert run.status == "stopped"
    assert fake.events("stopped")[0]["reason"] == "completed"


@pytest.mark.asyncio
async def test_session_still_stops_when_the_block_raises():
    fake, meter = _meter()
    with pytest.raises(ValueError):
        async with meter.session(**_args()) as run:
            raise ValueError("job crashed")
    assert run.status == "stopped" and fake.events("stopped")[0]["reason"] == "failed"


@pytest.mark.asyncio
async def test_session_without_start_refunds():
    fake, meter = _meter()
    with pytest.raises(RuntimeError):
        async with meter.session(auto_start=False, **_args()) as run:
            raise RuntimeError("provisioning failed")
    assert fake.reservation(run.reservation_id).status == "refunded"
    assert fake.events("started") == [] and fake.events("stopped") == []


# ---------------------------------------------------------------- restart-safe

@pytest.mark.asyncio
async def test_state_round_trips_and_resume_restarts_heartbeats():
    fake, meter = _meter()
    run = await meter.start(**_args(), started_at=T0)
    state = run.state()
    await meter.shutdown()                                   # process going away
    n = len(fake.heartbeats())
    await asyncio.sleep(0.03)
    assert len(fake.heartbeats()) == n

    _, meter2 = _meter(fake)                                  # new process
    resumed = await meter2.resume(state)
    assert (resumed.reservation_id, resumed.started_at, resumed.hourly_rate) == (
        run.reservation_id, T0, Decimal("0.25"))
    await asyncio.sleep(0.15)
    assert len(fake.heartbeats()) > n
    assert meter2.active_run(run.reservation_id) is resumed
    await resumed.stop()


@pytest.mark.asyncio
async def test_stateless_heartbeat_for_a_sweeper():
    fake, meter = _meter()
    run = await meter.reserve(**_args())
    assert await meter.heartbeat(run.state()) is False       # not running: skipped
    await run.started(started_at=T0)
    state = run.state()
    await meter.shutdown()
    assert await meter.heartbeat(state) is True
    assert fake.heartbeats()[-1]["hourly_rate"] == "0.25"


def test_resume_refuses_foreign_state():
    _, meter = _meter()
    with pytest.raises(MeterConfigError):
        asyncio.run(meter.resume({"version": 99}))


# ---------------------------------------------------------------- funds events

@pytest.mark.asyncio
async def test_funds_exhausted_reaches_the_hook_with_the_run():
    seen = []
    fake, meter = _meter(on_funds_exhausted=lambda e, run: seen.append((e.trigger, run)))
    fake.attach(meter)
    run = await meter.start(**_args(), started_at=T0)
    assert await fake.trigger_funds_exhausted(run.reservation_id) == [DispatchResult.HANDLED]
    assert seen == [("heartbeat", run)] and run.funds_state == "exhausted"
    assert run.last_funds_event.is_running_resource
    assert await fake.trigger_funds_exhausted(run.reservation_id) == [DispatchResult.DUPLICATE]
    await run.stop()


@pytest.mark.asyncio
async def test_funds_event_for_a_run_not_in_this_process_gets_none():
    seen = []
    fake, meter = _meter(on_funds_low=lambda e, run: seen.append((e.reservation_id, run)))
    fake.attach(meter)
    other_fake, other_meter = _meter(fake)
    run = await other_meter.start(**_args(), started_at=T0)   # another replica owns it
    await fake.trigger_funds_low(run.reservation_id)
    assert seen == [(run.reservation_id, None)]
    await run.stop()


@pytest.mark.asyncio
async def test_without_a_hook_the_state_is_recorded_and_the_log_is_loud(caplog):
    fake, meter = _meter()
    fake.attach(meter)
    run = await meter.start(**_args(), started_at=T0)
    with caplog.at_level(logging.WARNING, logger="ab0t_quota.billing.meter"):
        await fake.trigger_funds_exhausted(run.reservation_id)
    assert run.funds_state == "exhausted"
    assert any(r.levelno >= logging.ERROR and "no on_funds_exhausted hook" in r.getMessage()
               for r in caplog.records)
    await run.stop()


@pytest.mark.asyncio
async def test_after_stop_debt_event_routes_with_none_run():
    seen = []
    fake, meter = _meter(on_funds_exhausted=lambda e, run: seen.append((e.trigger, e.is_running_resource, run)))
    fake.attach(meter)
    run = await meter.start(**_args(), started_at=T0)
    await run.stop()
    await fake.trigger_funds_exhausted(run.reservation_id, trigger="commit_overrun", unfunded_overrun=Decimal("0.08"))
    assert seen == [("commit_overrun", False, None)]


@pytest.mark.asyncio
async def test_meter_ignores_other_events_on_a_shared_queue():
    _, meter = _meter()
    assert await meter.handle_billing_event({"event_type": "tier.changed", "org_id": "o"}) is DispatchResult.IGNORED


# ---------------------------------------------------------------- the fake catches the classic mistake

@pytest.mark.asyncio
async def test_fake_flags_heartbeats_a_hand_wired_client_forgot_to_price():
    fake = FakeBilling({"org-1": "5"})
    rid = await fake.reserve_funds("org-1", "u", "1")
    await fake.resource_heartbeat(org_id="org-1", user_id="u", resource_id="b", resource_type="vm",
                                  reservation_id=rid)                       # no rate, no start
    await fake.resource_heartbeat(org_id="org-1", user_id="u", resource_id="b", resource_type="vm",
                                  reservation_id=rid, hourly_rate=Decimal("0"), started_at=T0)  # 0 → null
    assert len(fake.unpriced_heartbeats()) == 2


@pytest.mark.asyncio
async def test_fake_refund_classification_mirrors_billing():
    fake = FakeBilling({"org-1": "5"})
    rid = await fake.reserve_funds("org-1", "u", "1")
    assert await fake.refund_reservation_outcome("org-2", rid) is RefundOutcome.NOT_FOUND
    assert await fake.refund_reservation_outcome("org-1", rid) is RefundOutcome.REFUNDED
    assert await fake.refund_reservation_outcome("org-1", rid) is RefundOutcome.ALREADY_TERMINAL
    bal = await fake.get_balance("org-1")
    assert bal.available_balance == "5"
