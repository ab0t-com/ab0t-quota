"""OPTIONAL INTEGRATION TEST: the library's typed commit against a REAL billing service's `/commit`.

It needs a checkout of the billing service's source (pointed to by `AB0T_BILLING_ROOT`) and skips
otherwise — a normal `pytest` run of this library skips it. Same method as
tests/test_d12_cross_house_settlement_20260712.py, on the principle that a test double can prove what
YOUR code does with a contract, but only the real system can prove the CONTRACT holds:

  * billing's REAL router + REAL error handler (stable `code` on the wire) + REAL ReservationManager
    (real commit Lua, real DynamoDB conditional write);
  * this library's REAL BillingServiceClient over real HTTP (ASGI transport);
  * REAL DynamoDB Local (throwaway table) and fakeredis[lua] AND a real Redis (localhost:6382).
  Only billing's auth dependency is stood in (the test user from billing's own test harness).

THE STORY ("Priya's GPU box"): $1.00 funded, a $0.50 hold, 3 h at $1.00/h = $3.00.
  * default (refuse)       -> INSUFFICIENT_FUNDS; nothing moved; the hold is live;
  * record_debt (her policy) -> RECORDED_DEBT, unfunded_overrun $2.00, balance -$2.00, charged once;
  * the same commit again  -> the cached original answer, still charged once; with the HTTP cache gone
                              -> ALREADY_SETTLED (billing's durable marker).
Plus: an affordable commit is COMMITTED with no debt fields, and a CHARACTERIZATION of a known limit
(the old bool `commit_reservation` without actual_usage cannot succeed against real billing).

HOW TO RUN (the library's and billing's dependencies in one interpreter — billing's venv has them):
    cd <billing-service checkout>
    AB0T_BILLING_ROOT=$PWD PYTHONPATH=<path-to>/ab0t-quota \\
      venv/bin/python -m pytest -q -p no:cacheprovider <path-to>/ab0t-quota/tests/test_commit_result_cross_house_20261123.py
SKIPS LOUDLY without AB0T_BILLING_ROOT / DynamoDB Local; the real-Redis leg skips without localhost:6382.
"""
import os
import sys
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

BILLING_ROOT = Path(os.environ["AB0T_BILLING_ROOT"]) if os.environ.get("AB0T_BILLING_ROOT") else None

_IMPORT_ERROR = None
try:
    if BILLING_ROOT is None:
        raise RuntimeError("AB0T_BILLING_ROOT is not set")
    if str(BILLING_ROOT) not in sys.path:
        sys.path.insert(0, str(BILLING_ROOT))
    import httpx
    from fastapi import FastAPI

    from app.api import billing as billing_api
    from app.api.billing import get_reservation_manager, router as billing_router
    from app.auth import BillingTransactionWriter
    from app.core.errors import register_billing_error_handlers
    from app.dependencies import get_billing_database

    import importlib.util as _ilu

    _spec = _ilu.spec_from_file_location(
        "billing_money_harness_20260712", BILLING_ROOT / "tests" / "money_harness_20260712.py",
    )
    _mh = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_mh)
except Exception as e:  # pragma: no cover - environment guard
    _IMPORT_ERROR = e

from ab0t_quota.billing.clients import BillingServiceClient, CommitOutcome

pytestmark = pytest.mark.asyncio

T_START = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)
T_STOP = datetime(2026, 11, 20, 13, 0, tzinfo=timezone.utc)


def _require_cross_house():
    if _IMPORT_ERROR is not None:
        pytest.skip(
            "CANNOT IMPORT BILLING'S REAL /commit ROUTE "
            f"({type(_IMPORT_ERROR).__name__}: {_IMPORT_ERROR}). The typed commit's contract with "
            "billing is NOT VERIFIED — this suite refuses to certify it against a double."
        )


@pytest_asyncio.fixture
async def table():
    _require_cross_house()
    if not await _mh.ddb_local_available():
        pytest.skip("DynamoDB Local (localhost:8000) not reachable — typed commit against real billing NOT VERIFIED.")
    name = await _mh.create_throwaway_table()
    try:
        yield name
    finally:
        await _mh.delete_throwaway_table(name)


@pytest_asyncio.fixture(params=["fakeredis", "real"])
async def stack(request, table):
    engine = request.param
    if engine == "real" and not await _mh.real_redis_available():
        pytest.skip("real Redis (localhost:6382) not reachable")
    redis_client = await _mh.make_redis(engine)
    st = _mh.make_stack(table, redis_client)
    st._orgs, st._reservations = [], []
    try:
        yield st
    finally:
        for org in st._orgs:
            await _mh.cleanup_redis_org(redis_client, org, st._reservations)
            for rid in st._reservations:
                try:
                    await redis_client.delete(f"idempotency:commit:{org}:{rid}")
                except Exception:
                    pass
        if engine == "real":
            await redis_client.aclose()


@pytest_asyncio.fixture
async def billing(stack, monkeypatch):
    """The library client wired to billing's real app."""
    import app.core.reservation as res_mod

    monkeypatch.setattr(res_mod, "enqueue_money_alert", AsyncMock())        # no SNS in tests
    monkeypatch.setattr(res_mod, "emit_funds_event", AsyncMock(return_value=True))

    async def _stack_redis():
        return stack.redis

    monkeypatch.setattr(billing_api, "get_redis_client", _stack_redis)
    app = FastAPI()
    app.include_router(billing_router, prefix="/billing")
    register_billing_error_handlers(app)
    app.dependency_overrides[BillingTransactionWriter.__metadata__[0].dependency] = lambda: _mh.CrossTenantUser()
    app.dependency_overrides[get_reservation_manager] = lambda: stack.reservations
    app.dependency_overrides[get_billing_database] = lambda: stack.db
    client = BillingServiceClient(base_url="http://billing", api_key="test-key", service_name="xhouse-tests")
    client.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://billing")
    try:
        yield client
    finally:
        await client.client.aclose()


async def _org_with_hold(stack, balance, hold):
    org = f"xh-r10-{uuid.uuid4().hex[:10]}"
    stack._orgs.append(org)
    await _mh.seed_account(stack, org, balance=balance)
    res = await stack.reservations.create_reservation(
        org_id=org, user_id="priya", tool_id="sandbox", estimated_cost=Decimal(hold),
        session_id="s-priya", operation_type="sandbox",
    )
    stack._reservations.append(res.id)
    return org, res.id


async def _commit(billing, org, rid, **kw):
    return await billing.commit_reservation_result(
        org, rid, started_at=T_START, stopped_at=T_STOP, hourly_rate=Decimal("1.00"),
        allocation_fee=Decimal("0"), **kw)


async def test_XHOUSE_priyas_box_refused_then_recorded_then_settled(stack, billing):
    org, rid = await _org_with_hold(stack, "1.00", "0.50")

    refused = await _commit(billing, org, rid)
    assert refused.outcome is CommitOutcome.INSUFFICIENT_FUNDS, refused
    assert refused.code == "INSUFFICIENT_BALANCE" and refused.hold_may_remain
    b = await _mh.ddb_buckets(stack, org)
    assert b["balance"] == Decimal("1.00") and b["reserved"] == Decimal("0.50")

    recorded = await _commit(billing, org, rid, on_insufficient_funds="record_debt")
    assert recorded.outcome is CommitOutcome.RECORDED_DEBT, recorded
    assert recorded.commit_mode == "record_debt"
    assert recorded.actual_cost == Decimal("3.00")
    assert recorded.unfunded_overrun == Decimal("2.00")
    assert recorded.new_balance == Decimal("-2.00")
    assert (await _mh.ddb_buckets(stack, org))["balance"] == Decimal("-2.00")

    replay = await _commit(billing, org, rid)
    assert replay.outcome is CommitOutcome.RECORDED_DEBT, "the cached original answer"

    await stack.redis.delete(f"idempotency:commit:{org}:{rid}")
    after_cache = await _commit(billing, org, rid)
    assert after_cache.outcome is CommitOutcome.ALREADY_SETTLED, after_cache
    assert after_cache.accounted and not after_cache.hold_may_remain
    b = await _mh.ddb_buckets(stack, org)
    assert b["balance"] == Decimal("-2.00") and b["reserved"] == Decimal("0"), "charged exactly once"
    usage = _mh.txns_of_type(await _mh.transactions_for_org(stack, org), "usage")
    assert len(usage) == 1


async def test_XHOUSE_affordable_commit_is_committed_without_debt_fields(stack, billing):
    org, rid = await _org_with_hold(stack, "10.00", "5.00")
    r = await _commit(billing, org, rid)
    assert r.outcome is CommitOutcome.COMMITTED
    assert r.commit_mode is None and r.unfunded_overrun is None and "commit_mode" not in r.raw
    assert (await _mh.ddb_buckets(stack, org))["balance"] == Decimal("7.00")


async def test_XHOUSE_unknown_reservation_is_not_found(stack, billing):
    org, _ = await _org_with_hold(stack, "10.00", "1.00")
    r = await _commit(billing, org, "reservation_does_not_exist")
    assert r.outcome is CommitOutcome.NOT_FOUND and not r.accounted


async def test_XHOUSE_CHARACTERIZATION_old_bool_commit_without_usage_cannot_succeed(stack, billing):
    """A known limit, pinned against the REAL route: billing validates `actual_usage` as a usage
    record, so the old method's default `{}` body is answered 500 and the bool is False. If this goes
    red, billing or the old method changed — revisit `commit_reservation()`'s documented behaviour,
    do not just flip the assert."""
    org, rid = await _org_with_hold(stack, "10.00", "1.00")
    assert await billing.commit_reservation(org, rid) is False
    assert (await _mh.ddb_buckets(stack, org))["reserved"] == Decimal("1.00"), "nothing committed"
    # Control: the typed method commits the same reservation (it sends the shape billing needs).
    r = await _commit(billing, org, rid)
    assert r.outcome is CommitOutcome.COMMITTED
