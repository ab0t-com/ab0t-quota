"""Sign-up gift keyed on the source event (0.7.0, MONEY): one auth event → at most one sign-up gift, under ANY dedup rule.

THE GAP (FOUND): the gift's identity was built only from the RULE (`credit_grant.dedup` →
`compose_credit_dedup_key` + the billing idempotency key). A company that changes its rule
(per_user_per_tier → per_org_global, …) and then re-handles an already-granted event got a NEW key —
a second gift (billing's idempotency key differs too). The library's default handler is not
`@idempotent` (no delivery dedup), and it used the in-process fallback ledger (lost on restart).

THE CONTRACT pinned here:
  * the grant is ALSO keyed on the source event (`compose_source_event_grant_key`, a durable ledger
    row written on success only) — re-handling the event after a rule change does not POST again;
  * a NEW event follows the new rule (it is granted under the new key);
  * a failed grant (400 / 5xx) does not mark the event — a corrected redelivery still grants;
  * omitted source_event_id = the previous behaviour; the billing request body is byte-identical;
  * the default handler passes the event id and the receiver's ledger store.
Real objects: TierConfig / CreditGrant models, httpx.MockTransport, InMemoryLedgerStore. Each gate has a control.
"""

from __future__ import annotations

import json
from decimal import Decimal

import fakeredis.aioredis
import httpx
import pytest

from ab0t_quota import auth_events as ae
from ab0t_quota.handler_ledger import InMemoryLedgerStore
from ab0t_quota.models.core import CreditGrant, TierConfig


class _Billing:
    """httpx.MockTransport-backed billing: records every POST body, answers `status`."""

    def __init__(self, monkeypatch, status=200):
        self.bodies: list = []
        self.status = status
        real = httpx.AsyncClient

        async def handler(request: httpx.Request) -> httpx.Response:
            self.bodies.append(json.loads(request.content))
            return httpx.Response(self.status, json={})

        monkeypatch.setattr(ae.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))


class _Provider:
    async def get_tier(self, org_id, **kw):
        return "pro"


def _tiers(dedup: str) -> dict:
    grant = CreditGrant(trigger="signup", amount_per_period=Decimal("5"), lifecycle="persistent",
                        destination="credit_balance", dedup=dedup)
    return {"pro": TierConfig(tier_id="pro", display_name="Pro", credit_grant=grant)}


async def _grant(store, redis, dedup, *, event_id=None, user="u-1", org="org-1"):
    await ae.grant_initial_credit_for_user(
        user, org, initial_credits={}, tier_provider=_Provider(), redis=redis,
        billing_url="http://billing.test", billing_api_key="k", tier_registry=_tiers(dedup),
        ledger_store=store, source_event_id=event_id)


@pytest.fixture
def redis():
    return fakeredis.aioredis.FakeRedis()


@pytest.mark.asyncio
async def test_a_rule_change_does_not_regrant_an_already_granted_event(monkeypatch, redis):
    billing = _Billing(monkeypatch)
    store = InMemoryLedgerStore()
    await _grant(store, redis, "per_user_per_tier", event_id="evt-signup-1")
    assert len(billing.bodies) == 1
    # the company changes its rule, then the same event is handled again (replay / re-run)
    await _grant(store, redis, "per_org_global", event_id="evt-signup-1")
    assert len(billing.bodies) == 1, "RED before: the new rule's key let the same event grant twice"
    assert await store.already_done(dedup_key=ae.compose_source_event_grant_key("evt-signup-1"))


@pytest.mark.asyncio
async def test_control_a_new_event_follows_the_new_rule(monkeypatch, redis):
    billing = _Billing(monkeypatch)
    store = InMemoryLedgerStore()
    await _grant(store, redis, "per_user_per_tier", event_id="evt-1")
    # 0.7.2 (once per person per company, whatever the rule): a new event for the SAME person gives
    # nothing more; a new event for a new person follows the new rule.
    await _grant(store, redis, "per_org_global", event_id="evt-2")          # a different (new) event
    assert len(billing.bodies) == 1
    await _grant(store, redis, "per_org_global", event_id="evt-3", user="u-2")
    assert len(billing.bodies) == 2
    assert billing.bodies[1]["idempotency_key"] == "org:org-1:initial_credit"


@pytest.mark.asyncio
async def test_control_without_the_source_event_the_old_behaviour_holds(monkeypatch, redis):
    """No source_event_id → before 0.7.2 keyed on the rule only (a rule change re-granted). Since 0.7.2
    the gift is once per person per company whatever the rule, with or without the event: no second
    gift; the request body is unchanged."""
    billing = _Billing(monkeypatch)
    store = InMemoryLedgerStore()
    await _grant(store, redis, "per_user_per_tier")
    await _grant(store, redis, "per_org_global")
    assert len(billing.bodies) == 1


@pytest.mark.asyncio
async def test_the_billing_request_is_byte_identical_with_and_without_the_event(monkeypatch):
    billing = _Billing(monkeypatch)
    await _grant(InMemoryLedgerStore(), fakeredis.aioredis.FakeRedis(), "per_user_per_tier")
    await _grant(InMemoryLedgerStore(), fakeredis.aioredis.FakeRedis(), "per_user_per_tier", event_id="evt-x")
    assert billing.bodies[0] == billing.bodies[1]
    assert billing.bodies[0]["idempotency_key"] == "user:u-1:initial_credit:pro"   # the default shape


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 503])
async def test_a_failed_grant_does_not_mark_the_event(monkeypatch, redis, status):
    billing = _Billing(monkeypatch, status=status)
    store = InMemoryLedgerStore()
    await _grant(store, redis, "per_user_per_tier", event_id="evt-fail")
    assert not await store.already_done(dedup_key=ae.compose_source_event_grant_key("evt-fail"))
    billing.status = 200
    await _grant(store, redis, "per_user_per_tier", event_id="evt-fail")     # the corrected redelivery
    assert len(billing.bodies) == 2
    assert await store.already_done(dedup_key=ae.compose_source_event_grant_key("evt-fail"))


@pytest.mark.asyncio
async def test_the_default_handler_passes_the_event_id_and_the_ledger(monkeypatch, redis):
    billing = _Billing(monkeypatch)
    store = InMemoryLedgerStore()
    event = {"event_type": "auth.user.registered", "event_id": "evt-dh-1",
             "data": {"user_id": "u-9", "org_id": "org-9"}}

    def handler(dedup):
        return ae._build_default_credit_grant_handler(
            initial_credits={}, tier_provider=_Provider(), redis=redis, billing_url="http://billing.test",
            billing_api_key="k", tier_registry=_tiers(dedup), ledger_store=store)

    await handler("per_user_per_tier")(event)
    await handler("per_user_global")(event)                                  # rule changed, same event
    assert len(billing.bodies) == 1                                          # RED before
    assert await store.already_done(dedup_key=ae.compose_source_event_grant_key("evt-dh-1"))
    # control: an event without an id is keyed on its content (same payload = same event)
    anonymous = {"event_type": "auth.user.registered", "data": {"user_id": "u-10", "org_id": "org-10"}}
    await handler("per_user_per_tier")(anonymous)
    await handler("per_org_global")(dict(anonymous))
    assert len(billing.bodies) == 2


def test_the_key_shape_is_the_go_librarys():
    assert ae.compose_source_event_grant_key("evt-1") == "credit_grant_event:evt-1"


def test_setup_passes_the_receivers_ledger_to_the_default_handler():
    import inspect
    from ab0t_quota import setup as setup_mod
    src = inspect.getsource(setup_mod)
    # 2026-11-27: setup now builds the handler kwargs once (`_handler_kwargs = dict(...)`) and passes them to both the
    # sign-up and the member-joined handler; the ledger must be in that dict, and the call must use the dict.
    kw = src.index("_handler_kwargs = dict(")
    assert "ledger_store=ledger_store" in src[kw:kw + 800]
    start = src.index("_ae._build_default_credit_grant_handler(")
    assert "**_handler_kwargs" in src[start:start + 200]
