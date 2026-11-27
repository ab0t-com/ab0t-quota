"""Python ↔ Go parity (0.7.0 / Go 0.2.0) — the gaps this file closes on the Python side.

G1 — billing may send ``billing.funds_low`` with ``trigger="balance_threshold"`` and NO
     ``reservation_id`` (an ORG crossed its low-balance threshold). The Go library reads it as
     ``FundsEvent.Threshold`` + ``IsOrgLevel()``; Python now has ``FundsEvent.threshold`` (exact
     Decimal) + ``is_org_level`` and ``TRIGGER_BALANCE_THRESHOLD``; ``FakeBilling`` can send it.
G2 — the Go runtime's opt-out ``enforcement.allow_unknown_tier``: by default a tier provider that
     FAILS at an admission gate fails closed (check()/acquire() raise → 503); with the opt-out it
     is admitted WITHOUT a limit (decision UNLIMITED, reason ``tier_unresolved``), loudly.
VOID — an event the transport refused is settled/voided with reason ``publish_refused`` (the Go
     string), so one ops alert keys on both SDKs.

Every assertion has a control that fails on the old behaviour.
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal

import fakeredis.aioredis
import pytest

from ab0t_quota.activations import InMemoryActivationStore
from ab0t_quota.billing.funds_events import (
    DispatchResult,
    FundsEvent,
    FundsEventDispatcher,
    FundsEventKind,
    TRIGGER_BALANCE_THRESHOLD,
    TRIGGER_HEARTBEAT,
    parse_funds_event,
)
from ab0t_quota.config import load_enforcement
from ab0t_quota.engine import QuotaEngine
from ab0t_quota.models.core import CounterType, EnforcementConfig, ResourceDef, TierConfig, TierLimits
from ab0t_quota.models.requests import QuotaCheckRequest
from ab0t_quota.models.responses import QuotaDecision
from ab0t_quota.providers import StaticTierProvider, TierProvider
from ab0t_quota.registry import ResourceRegistry

# billing's alert-worker payload shape (no reservation_id key at all) — same bytes as the Go test.
ORG_LOW = ('{"event_type":"billing.funds_low","trigger":"balance_threshold","org_id":"org-1",'
           '"timestamp":"2026-11-23T10:00:00+00:00","state":"low","available":"4.50","threshold":"5.00",'
           '"balance":"4.50","credit_balance":"0","subscription_credit":"0","reserved":"0","balance_source":"redis"}')
HB_LOW = ('{"event_type":"billing.funds_low","trigger":"heartbeat","org_id":"org-1","reservation_id":"res-1",'
          '"state":"low","accrued":"0","hold_amount":"1","available":"0","runway_seconds":900}')


def _sns(body: str) -> str:
    return json.dumps({"Type": "Notification", "Message": body})


def _sqs(body: str) -> dict:
    return {"MessageId": "m-1", "Body": _sns(body)}


# ----------------------------------------------------------------------------- G1
@pytest.mark.parametrize("wrap", [lambda b: b, _sns, _sqs], ids=["raw", "sns", "sqs"])
def test_org_level_funds_low_parses_with_threshold(wrap):
    ev = parse_funds_event(wrap(ORG_LOW))
    assert ev is not None and ev.kind is FundsEventKind.LOW
    assert ev.trigger == TRIGGER_BALANCE_THRESHOLD == "balance_threshold"
    assert ev.org_id == "org-1" and ev.reservation_id is None
    assert ev.is_org_level and not ev.is_running_resource and not ev.is_debt
    assert ev.available == Decimal("4.50") and ev.threshold == Decimal("5.00")
    assert ev.dedup_key == "org:org-1|billing.funds_low|balance_threshold"


def test_threshold_from_a_json_number_is_exact():
    msg = ORG_LOW.replace('"threshold":"5.00"', '"threshold":5.000001')
    assert parse_funds_event(msg).threshold == Decimal("5.000001")


def test_control_a_resource_funds_low_is_not_org_level():
    ev = parse_funds_event(HB_LOW)
    assert ev.trigger == TRIGGER_HEARTBEAT and ev.reservation_id == "res-1"
    assert not ev.is_org_level and ev.threshold is None


def test_funds_event_positional_construction_is_unchanged():
    """threshold was appended LAST: a positional 0.6.10-style construction still means the same."""
    ev = FundsEvent(FundsEventKind.LOW, "billing.funds_low", TRIGGER_HEARTBEAT, "o", "res-9")
    assert ev.reservation_id == "res-9" and ev.threshold is None and not ev.is_org_level


@pytest.mark.asyncio
async def test_org_level_funds_low_reaches_on_low_and_dedups_per_org():
    got = []
    d = FundsEventDispatcher(on_low=lambda e: got.append(e))
    assert await d.handle(_sns(ORG_LOW)) is DispatchResult.HANDLED
    assert await d.handle(_sns(ORG_LOW)) is DispatchResult.DUPLICATE        # at-least-once redelivery
    other = '{"event_type":"billing.funds_low","trigger":"balance_threshold","org_id":"org-2","available":"1","threshold":"2"}'
    assert await d.handle(other) is DispatchResult.HANDLED                  # another org's crossing
    assert [e.org_id for e in got] == ["org-1", "org-2"] and all(e.is_org_level for e in got)
    assert await FundsEventDispatcher().handle(ORG_LOW) is DispatchResult.NO_HOOK


@pytest.mark.asyncio
async def test_fake_billing_sends_the_org_level_funds_low_to_a_meter_hook_with_no_run():
    from ab0t_quota.billing.meter import ResourceMeter
    from ab0t_quota.billing.testing import FakeBilling
    seen = []
    fake = FakeBilling({"org-1": "3"})
    meter = ResourceMeter(billing=fake, emitter=fake, heartbeat_interval_seconds=0.01,
                          on_funds_low=lambda e, run: seen.append((e, run)))
    fake.attach(meter)
    payload = fake.org_funds_low_payload("org-1", threshold=Decimal("5"))
    assert "reservation_id" not in payload and payload["available"] == "3" and payload["threshold"] == "5"
    results = await fake.trigger_org_funds_low("org-1", threshold="5")
    assert results == [DispatchResult.HANDLED]
    (event, run), = seen
    assert run is None and event.is_org_level and event.threshold == Decimal("5")
    assert event.available == Decimal("3")


# ----------------------------------------------------------------------------- G2
RK = "rk.c"
CONC = ResourceDef(service="t", resource_key=RK, display_name="C", counter_type=CounterType.GAUGE, unit="u")


class _FailingProvider(TierProvider):
    async def get_tier(self, org_id: str, **kwargs) -> str:
        raise RuntimeError("tier source unreachable")


class _BlankProvider(TierProvider):
    async def get_tier(self, org_id: str, **kwargs) -> str:
        return ""


def _engine(provider, **enf):
    reg = ResourceRegistry()
    reg.register(CONC)
    tiers = {"free": TierConfig(tier_id="free", display_name="F", limits={RK: TierLimits(limit=1)})}
    return QuotaEngine(redis=fakeredis.aioredis.FakeRedis(), tier_provider=provider, registry=reg,
                       tiers=tiers, resource_bundles={"b": [RK]},
                       activation_store=InMemoryActivationStore(), enforcement=EnforcementConfig(**enf))


def _req():
    return QuotaCheckRequest(org_id="o", resource_key=RK, increment=1.0)


@pytest.mark.asyncio
async def test_unresolved_tier_fails_closed_by_default():
    with pytest.raises(RuntimeError):
        await _engine(_FailingProvider()).check(_req())
    with pytest.raises(RuntimeError):
        await _engine(_FailingProvider()).acquire("o", "b")


@pytest.mark.asyncio
async def test_allow_unknown_tier_admits_an_unresolved_tier_loudly(caplog):
    e = _engine(_FailingProvider(), allow_unknown_tier=True)
    with caplog.at_level(logging.WARNING, logger="ab0t_quota"):
        r = await e.check(_req())
        a = await e.acquire("o", "b")
    assert r.decision is QuotaDecision.UNLIMITED and r.reason == "tier_unresolved" and r.allowed
    assert r.limit is None
    assert a.admitted and a.activation_id
    assert caplog.text.count("tier_unresolved_admitted") == 2      # check + acquire, never silent


@pytest.mark.asyncio
async def test_blank_tier_is_unresolved_only_under_the_opt_out():
    off = await _engine(_BlankProvider()).check(_req())
    assert off.decision is QuotaDecision.UNKNOWN_TIER and off.reason == "tier_not_in_config" and off.denied
    on = await _engine(_BlankProvider(), allow_unknown_tier=True).check(_req())
    assert on.decision is QuotaDecision.UNLIMITED and on.reason == "tier_unresolved" and on.allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [False, True])
async def test_control_resolved_tiers_are_unaffected_by_the_opt_out(allow):
    ok = await _engine(StaticTierProvider({"o": "free"}), allow_unknown_tier=allow).check(_req())
    assert ok.allowed and ok.reason is None and ok.limit == 1
    unmapped = _engine(StaticTierProvider({"o": "gold-not-declared"}), allow_unknown_tier=allow)
    r = await unmapped.check(_req())
    assert r.decision is QuotaDecision.UNKNOWN_TIER and r.reason == "tier_not_in_config" and r.denied
    a = await unmapped.acquire("o", "b")
    assert not a.admitted and a.reason == "tier_not_in_config"


def test_load_enforcement_reads_allow_unknown_tier():
    assert load_enforcement({"enforcement": {"allow_unknown_tier": True}}).allow_unknown_tier is True
    assert load_enforcement({"enforcement": {}}).allow_unknown_tier is False
    assert load_enforcement({}).allow_unknown_tier is False
    # control: an unrelated key is still ignored (the block stays permissive)
    assert load_enforcement({"enforcement": {"allow_unknown_tierr": True}}).allow_unknown_tier is False


# ----------------------------------------------------------------------------- VOID reason
def test_refused_event_void_reason_is_the_go_string():
    """Static: the HTTPS-refused path settles/voids with reason "publish_refused" (Go's
    outbox.ErrPublishRefused path uses the same string)."""
    import inspect
    from ab0t_quota.billing import lifecycle
    src = inspect.getsource(lifecycle.LifecycleEmitter)
    assert 'reason="publish_refused"' in src
    assert 'reason="https_refused"' not in src
