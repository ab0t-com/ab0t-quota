"""0.7.0 — lifecycle events reach billing over HTTPS when no SNS topic is set.

    POST {billing_url}/billing/{org_id}/lifecycle-events   (the client's API key, same as reserve)
    200 {"accepted": true, ...} = delivered · 503/502/504/408/429/transport error = retry · other 4xx = refused

Pinned:
  * transport selection: no topic + a billing client → https; a topic → sns (unchanged, intake
    untouched); transport="sns" → exactly 0.6.10 (settle-or-void, intake untouched); "https" → https;
  * delivered → the durable intent is retired; retryable → in-call backoff, then PENDING (never
    dropped, logged at ERROR), the drain delivers it later with the SAME event_id;
  * refused (4xx) → the pre-0.7 undeliverable path: a stop settles through /settle, a heartbeat is
    voided + alerted;
  * only an AFFIRMATIVE `accepted: true` retires an event (control: 200 without it does not);
  * the drain defers the rest of a pass after the first unanswered POST (no timeout pile-up);
  * event ids: deterministic per (reservation, event_type) for start/stop/delete, fresh per beat;
    a pre-0.7 intent without an id gets a stable one;
  * the real BillingServiceClient speaks the documented route, header and body;
  * ResourceMeter accepts an HTTPS emitter and still refuses an emitter with no transport.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from ab0t_quota.billing.clients import BillingServiceClient, BillingServiceError
from ab0t_quota.billing.lifecycle import LifecycleEmitter
from ab0t_quota.billing.meter import MeterConfigError, ResourceMeter
from ab0t_quota.billing.outbox import InMemoryOutboxStore, OutboxRecord
from ab0t_quota.billing.testing import FakeBilling

TOPIC = "arn:aws:sns:us-east-1:000000000000:lifecycle-test"
T0 = datetime(2026, 11, 23, 6, 0, tzinfo=timezone.utc)


class FakeIntake:
    """Billing's HTTPS intake + /settle, as a test double. `answers` is consumed in order; each is
    a dict (returned), an int status (raised as BillingServiceError), or an exception (raised)."""

    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.posts = []
        self.settles = []

    async def post_lifecycle_event(self, org_id, event):
        self.posts.append((org_id, json.loads(json.dumps(event, default=str))))
        answer = self.answers.pop(0) if self.answers else {"accepted": True, "outcome": "applied"}
        if isinstance(answer, int):
            raise BillingServiceError(answer, "static detail")
        if isinstance(answer, BaseException):
            raise answer
        return answer

    async def settle_activation(self, org_id, **kw):
        self.settles.append((org_id, kw))
        return {"replayed": False, "actual_cost": "1.00"}


class _SNS:
    def __init__(self):
        self.published = []

    def publish(self, **kw):
        self.published.append(kw)
        return {"MessageId": "m-1"}


def _emitter(intake=None, *, topic=None, transport="auto", store=None, **kw):
    em = LifecycleEmitter(sns_topic_arn=topic, outbox_store=store or InMemoryOutboxStore(),
                          settlement_client=intake, transport=transport, **kw)
    sleeps = []

    async def _no_sleep(seconds):
        sleeps.append(seconds)

    em._https_sleep = _no_sleep
    em._test_sleeps = sleeps
    return em


def _kw(**over):
    base = dict(org_id="org-1", user_id="u-1", resource_id="box-1", resource_type="vm",
                reservation_id="res-1", hourly_rate=Decimal("1.00"), allocation_fee=Decimal("0"),
                started_at=T0)
    base.update(over)
    return base


@pytest.fixture(autouse=True)
def _no_topic_env(monkeypatch):
    monkeypatch.delenv("AB0T_MESH_SNS_LIFECYCLE_TOPIC_ARN", raising=False)
    monkeypatch.delenv("SNS_LIFECYCLE_TOPIC_ARN", raising=False)


# ------------------------------------------------------------------ transport selection

def test_transport_selection():
    intake = FakeIntake()
    assert _emitter(intake).transport == "https"
    assert _emitter(intake).transport_configured is True
    assert _emitter(intake, topic=TOPIC).transport == "sns"
    assert _emitter(intake, transport="sns").transport == "none"
    assert _emitter(intake, topic=TOPIC, transport="https").transport == "https"
    assert _emitter(None).transport == "none"
    assert _emitter(None).transport_configured is False
    with pytest.raises(ValueError):
        _emitter(intake, transport="carrier-pigeon")


def test_a_client_without_the_method_is_not_an_https_transport():
    """Duck-typed on post_lifecycle_event: an older settlement-only client keeps the 0.6.10 path."""
    class SettleOnly:
        async def settle_activation(self, org_id, **kw):
            return {}
    assert _emitter(SettleOnly()).transport == "none"


# ------------------------------------------------------------------ delivered

@pytest.mark.asyncio
async def test_heartbeat_is_delivered_over_https_and_retired():
    intake = FakeIntake()
    em = _emitter(intake)
    assert await em.resource_heartbeat(**_kw()) is True
    assert len(intake.posts) == 1
    org, body = intake.posts[0]
    assert org == "org-1" and body["event_type"] == "resource.heartbeat"
    assert body["hourly_rate"] == "1.00" and body["started_at"] == T0.isoformat()
    assert body["event_id"].startswith("evt_")
    assert await em.pending_count() == 0
    assert intake.settles == []


@pytest.mark.asyncio
async def test_sns_topic_keeps_sns_and_never_touches_the_intake():
    intake, sns = FakeIntake(), _SNS()
    em = _emitter(intake, topic=TOPIC)
    em._client = sns
    assert await em.resource_stopped(**_kw(stopped_at=T0 + timedelta(hours=1))) is True
    assert len(sns.published) == 1 and intake.posts == []
    assert "event_id" in json.loads(sns.published[0]["Message"])


@pytest.mark.asyncio
async def test_transport_sns_restores_the_0_6_10_path_exactly():
    """No topic + transport='sns': the stop settles through /settle at emit (as in 0.6.10) and the
    intake is never called."""
    intake = FakeIntake()
    em = _emitter(intake, transport="sns")
    assert await em.resource_stopped(**_kw(stopped_at=T0 + timedelta(hours=1))) is False
    assert intake.posts == []
    assert len(intake.settles) == 1


@pytest.mark.asyncio
async def test_transport_https_wins_over_a_topic():
    intake, sns = FakeIntake(), _SNS()
    em = _emitter(intake, topic=TOPIC, transport="https")
    em._client = sns
    assert await em.resource_heartbeat(**_kw()) is True
    assert sns.published == [] and len(intake.posts) == 1


# ------------------------------------------------------------------ retry: never dropped

@pytest.mark.asyncio
async def test_503_is_retried_in_call_with_backoff_and_the_same_event_id():
    intake = FakeIntake([503, 503, {"accepted": True, "outcome": "applied"}])
    em = _emitter(intake)
    assert await em.resource_heartbeat(**_kw()) is True
    assert len(intake.posts) == 3
    assert len({body["event_id"] for _, body in intake.posts}) == 1, "a retry changed the event id"
    assert em._test_sleeps == [0.5, 1.0]
    assert await em.pending_count() == 0


@pytest.mark.asyncio
async def test_unanswered_stop_stays_pending_then_the_drain_delivers_it(caplog):
    intake = FakeIntake([503, httpx.ConnectError("down"), 504])
    em = _emitter(intake)
    with caplog.at_level(logging.ERROR, logger="ab0t_quota.billing.lifecycle"):
        assert await em.resource_stopped(**_kw(stopped_at=T0 + timedelta(hours=1))) is False
    assert await em.pending_count() == 1, "an unanswered money event was dropped"
    assert intake.settles == [], "a retryable answer must not take the settle/void path"
    assert "lifecycle_https_RETRY" in caplog.text
    first_id = intake.posts[0][1]["event_id"]
    # billing is back: the drain delivers the SAME event
    assert await em.drain() == 1
    assert await em.pending_count() == 0
    assert intake.posts[-1][1]["event_id"] == first_id


@pytest.mark.asyncio
async def test_drain_defers_the_rest_of_a_pass_after_one_unanswered_post():
    store = InMemoryOutboxStore()
    intake = FakeIntake([503] * 6)   # all three in-call attempts of BOTH emits go unanswered
    em = _emitter(intake, store=store)
    await em.resource_stopped(**_kw(reservation_id="res-a", stopped_at=T0 + timedelta(hours=1)))
    await em.resource_stopped(**_kw(reservation_id="res-b", stopped_at=T0 + timedelta(hours=1)))
    assert await em.pending_count() == 2
    posts_before = len(intake.posts)
    intake.answers = [503, 503]
    assert await em.drain() == 0
    assert len(intake.posts) - posts_before == 1, "the drain kept POSTing into an unanswered intake"
    assert await em.pending_count() == 2


# ------------------------------------------------------------------ refused

@pytest.mark.asyncio
async def test_refused_stop_takes_the_settle_path():
    intake = FakeIntake([400])
    em = _emitter(intake)
    assert await em.resource_stopped(**_kw(stopped_at=T0 + timedelta(hours=1))) is False
    assert len(intake.posts) == 1, "a 4xx refusal must not be retried"
    assert len(intake.settles) == 1, "a refused terminal event must still settle"
    assert await em.pending_count() == 0 and em.void_ledger == []


@pytest.mark.asyncio
async def test_refused_heartbeat_is_voided_and_alerted():
    intake = FakeIntake([403])
    em = _emitter(intake)
    assert await em.resource_heartbeat(**_kw()) is False
    assert len(em.void_ledger) == 1 and em.void_ledger[0]["reason"] == "publish_refused"  # 0.7.0: same reason as ab0t-quota-go
    assert intake.settles == []


@pytest.mark.asyncio
async def test_control_only_an_affirmative_accepted_retires_an_event():
    intake = FakeIntake([{"accepted": False, "outcome": "ignored"}])
    em = _emitter(intake)
    assert await em.resource_heartbeat(**_kw()) is False
    assert len(em.void_ledger) == 1, "a 200 without accepted:true was treated as delivered"


@pytest.mark.asyncio
async def test_non_money_event_goes_over_https_best_effort():
    intake = FakeIntake([503, 503, 503])
    em = _emitter(intake)
    assert await em.resource_started(**_kw(reservation_id=None)) is False
    assert len(intake.posts) == 3 and await em.pending_count() == 0


# ------------------------------------------------------------------ event ids

@pytest.mark.asyncio
async def test_event_ids_are_deterministic_for_one_shot_events_and_fresh_per_heartbeat():
    intake = FakeIntake()
    em = _emitter(intake)
    await em.resource_stopped(**_kw(stopped_at=T0 + timedelta(hours=1)))
    await em.resource_stopped(**_kw(stopped_at=T0 + timedelta(hours=2)))   # a caller's retry
    await em.resource_heartbeat(**_kw())
    await em.resource_heartbeat(**_kw())
    stop_ids = [b["event_id"] for _, b in intake.posts if b["event_type"] == "resource.stopped"]
    beat_ids = [b["event_id"] for _, b in intake.posts if b["event_type"] == "resource.heartbeat"]
    assert stop_ids[0] == stop_ids[1], "a re-emitted stop must be a replay to billing"
    assert beat_ids[0] != beat_ids[1], "two heartbeats are two facts"
    other = _emitter(FakeIntake())
    assert other._event_id("resource.stopped", "res-2") != stop_ids[0]


@pytest.mark.asyncio
async def test_a_pre_0_7_intent_without_an_id_gets_a_stable_one():
    import time
    store = InMemoryOutboxStore()
    legacy_event = {"event_type": "resource.heartbeat", "org_id": "org-1", "reservation_id": "res-9",
                    "resource_id": "box-9", "emitted_at": "2026-11-20T00:00:00+00:00"}
    await store.put_intent(OutboxRecord(key="res-9:resource.heartbeat", event=dict(legacy_event),
                                        event_type="resource.heartbeat", resource_type="vm",
                                        reservation_id="res-9", first_ts=time.time()))
    intake = FakeIntake([503, {"accepted": True}])
    em = _emitter(intake, store=store)
    assert await em.drain() == 0
    # simulate a restart: a fresh emitter re-reads the same stored (id-less) intent
    (await store.list_pending())[0].event.pop("event_id", None)
    em2 = _emitter(intake, store=store)
    assert await em2.drain() == 1
    ids = {b["event_id"] for _, b in intake.posts}
    assert len(ids) == 1 and next(iter(ids)).startswith("evt_")


# ------------------------------------------------------------------ the real client

@pytest.mark.asyncio
async def test_real_client_route_header_and_body():
    seen = []

    async def handler(request):
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(200, json={"accepted": True, "outcome": "applied"})
        return httpx.Response(503, json={"detail": "Service temporarily unavailable"})

    client = BillingServiceClient("http://billing.test", "the-key")
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    event = {"event_type": "resource.heartbeat", "org_id": "org-1", "event_id": "evt_x"}
    assert await client.post_lifecycle_event("org-1", event) == {"accepted": True, "outcome": "applied"}
    req = seen[0]
    assert req.method == "POST" and req.url.path == "/billing/org-1/lifecycle-events"
    assert req.headers["X-API-Key"] == "the-key"
    assert json.loads(req.content) == event
    with pytest.raises(BillingServiceError) as ei:
        await client.post_lifecycle_event("org-1", event)
    assert ei.value.status_code == 503
    with pytest.raises(ValueError):
        await client.post_lifecycle_event("", event)
    await client.close()


# ------------------------------------------------------------------ the meter

def test_meter_accepts_an_https_emitter_and_refuses_one_with_no_transport():
    fake = FakeBilling({"org-1": "5"})
    ResourceMeter(billing=fake, emitter=_emitter(FakeIntake()))          # no topic, HTTPS: fine
    with pytest.raises(MeterConfigError, match="no SNS topic"):
        ResourceMeter(billing=fake, emitter=_emitter(None))              # nothing reaches billing
    ResourceMeter(billing=fake, emitter=_emitter(None), allow_missing_topic=True)
