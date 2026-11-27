"""0.7.2 — the sign-up gift is once per person, per company, whatever the company's rule (MONEY).

THE GAP: the gift's "already given" markers (the Redis flag, the durable ledger row, and the key sent to
billing) were all derived from the company's rule (`credit_grant.dedup`) and the person's plan. A company
that changed its rule — or a person whose plan changed under a per-plan rule — got keys that matched none
of the old markers, so an existing customer whose sign-up was handled again got the gift a SECOND time.

THE CONTRACT pinned here (shared vectors with the Go library: tests/signup_gift_key_golden_20261127.json):
  * `signup_gift_keys` — the once-key is `member_joined_grant:{company}:{user}` under every rule (the key
    the member-joined gift already shares), and a marker under the current rule's keys OR a per-person
    rule's keys also counts (a person gifted by an earlier release is not gifted again);
  * the key sent to billing is UNCHANGED (the current rule's key) — billing's records for people gifted by
    an earlier release still match it;
  * end to end through the library's own handlers: a rule change, a plan change, an earlier release's
    marker, a join after a sign-up → no second gift; CONTROLS: a genuinely new person still gets the gift,
    another company gives its own gift;
  * fail CLOSED: an unreadable ledger raises (the delivery is retried) and nothing is granted.

RED before 0.7.2: `signup_gift_keys` / `compose_signup_billing_key` do not exist, and the scenarios marked
RED below grant twice.
Run: .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_signup_gift_once_per_person_20261127.py
"""
from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from ab0t_quota import auth_events as ae
from ab0t_quota.handler_ledger import InMemoryLedgerStore
from ab0t_quota.models.core import CreditGrant, TierConfig

GOLDEN = json.loads((Path(__file__).parent / "signup_gift_key_golden_20261127.json").read_text())
RULES = ("per_user_per_tier", "per_org_per_tier", "per_user_global", "per_org_global")


def run(coro):
    return asyncio.run(coro)


class _Billing:
    """httpx.MockTransport-backed billing: records (org, body) of every POST."""

    def __init__(self, monkeypatch):
        self.posts: list = []
        real = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            org = str(request.url).split("/billing/")[1].split("/")[0]
            self.posts.append((org, json.loads(request.content or b"{}")))
            return httpx.Response(200, json={})

        monkeypatch.setattr(ae.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))


class _Flags:
    """The company's Redis (fast-path flags): records the expiry each key was written with."""

    def __init__(self):
        self.values: dict = {}
        self.expiry: dict = {}

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ex=None):
        self.values[key] = value
        self.expiry[key] = ex


class _Tier:
    def __init__(self, tier):
        self.tier = tier

    async def get_tier(self, org_id, **kw):
        return self.tier


def _tiers(policy: str) -> dict:
    def grant():
        return CreditGrant(trigger="signup", amount_per_period=Decimal("5"), lifecycle="persistent",
                           destination="credit_balance", dedup=policy)
    return {t: TierConfig(tier_id=t, display_name=t, credit_grant=grant()) for t in ("free", "pro")}


# ---------------------------------------------------------------- shared vectors: the keys
@pytest.mark.parametrize("case", GOLDEN["keys"], ids=[c["name"] for c in GOLDEN["keys"]])
def test_keys_match_the_shared_vectors(case):
    got = ae.signup_gift_keys(case["policy"], user_id=case["user_id"], org_id=case["org_id"],
                              tier_id=case["tier_id"], company_org_id=case["company_org_id"])
    assert got == case["want"]


def test_the_once_key_does_not_change_with_the_rule_or_the_plan():
    keys = {ae.signup_gift_keys(rule, user_id="u_leo", org_id="org_ws_leo_acme", tier_id=tier,
                                company_org_id="org_acme")["once_key"]
            for rule in RULES for tier in ("free", "pro")}
    assert keys == {ae.compose_member_joined_grant_key("org_acme", "u_leo")}


def test_the_billing_key_is_the_rules_key_as_before():
    """Billing receives exactly what 0.7.1 sent (billing dedups per org on it)."""
    want = {"per_user_per_tier": "user:u:initial_credit:t", "per_org_per_tier": "org:o:initial_credit:t",
            "per_user_global": "user:u:initial_credit", "per_org_global": "org:o:initial_credit",
            "something_else": "user:u:initial_credit:t"}
    for rule, key in want.items():
        assert ae.compose_signup_billing_key(rule, user_id="u", org_id="o", tier_id="t") == key
        assert ae.signup_gift_keys(rule, user_id="u", org_id="o", tier_id="t")["billing_idempotency_key"] == key


# ---------------------------------------------------------------- shared vectors: end to end
def _event(step: dict) -> dict:
    data = {"user_id": step["user_id"], "org_id": step["org_id"]}
    if step.get("workspace_org_id"):
        data["workspace_org_id"] = step["workspace_org_id"]
    event_type = ae.EVENT_MEMBER_JOINED if step["handler"] == "joined" else ae.EVENT_USER_REGISTERED
    return {"event_id": step["event_id"], "event_type": event_type, "tenant_id": step["org_id"], "data": data}


@pytest.mark.parametrize("scenario", GOLDEN["scenarios"], ids=[s["name"] for s in GOLDEN["scenarios"]])
def test_scenario_through_the_librarys_handlers(monkeypatch, scenario):
    """RED before 0.7.2: the_rule_changes…, the_plan_changes…, gifted_by_an_earlier_release_then_the_rule_changes,
    signed_up_before_the_company_opted_in…, two_companies… (a second gift). CONTROLS (green before and after):
    gifted_by_an_earlier_release_under_the_same_rule, a_join_then_the_sign_up…, and every new person's step."""
    billing = _Billing(monkeypatch)
    ledgers: dict = defaultdict(InMemoryLedgerStore)   # one per company, kept across its steps
    flags: dict = defaultdict(_Flags)
    for seed in scenario.get("gifted_by_an_earlier_release", []):
        # What 0.7.1 left after a successful gift: the durable ledger row under the rule's billing key
        # (its Redis flag may have expired — 30 days under a per-plan rule).
        run(ledgers[seed["company"]].mark_done(
            dedup_key=ae.compose_signup_billing_key(seed["policy"], user_id=seed["user_id"],
                                                    org_id=seed["billing_org"], tier_id=seed["tier"]),
            source_handler="grant_initial_credit", source_event_id="earlier-release"))
    for i, step in enumerate(scenario["steps"]):
        c = step["company"]
        handler = ae._build_default_credit_grant_handler(
            initial_credits={}, tier_provider=_Tier(step["tier"]), redis=flags[c],
            billing_url="http://billing.test", billing_api_key="k", tier_registry=_tiers(step["policy"]),
            ledger_store=ledgers[c],
            trigger=ae.EVENT_MEMBER_JOINED if step["handler"] == "joined" else ae.EVENT_USER_REGISTERED,
            member_joined_enabled=step.get("opted_in", False))
        before = len(billing.posts)
        run(handler(_event(step)))
        if step["gift"]:
            assert len(billing.posts) == before + 1, f"step {i} ({step['event_id']}): no gift for a new person"
            org, body = billing.posts[-1]
            assert (org, body["idempotency_key"]) == (step["billing_org"], step["billing_key"]), f"step {i}"
        else:
            assert len(billing.posts) == before, (
                f"step {i} ({step['event_id']}): a SECOND gift for {step['user_id']} at {c} "
                f"under rule {step['policy']} / plan {step['tier']}")


# ---------------------------------------------------------------- direct callers (a company's own sign-up flow)
def _grant(flags, ledger, policy, *, user="u_leo", org="org_ws_leo_acme", tier="free"):
    return ae.grant_initial_credit_for_user(
        user, org, initial_credits={}, tier_provider=_Tier(tier), redis=flags,
        billing_url="http://billing.test", billing_api_key="k", tier_registry=_tiers(policy), ledger_store=ledger)


def test_a_fresh_process_after_a_rule_change_does_not_regift(monkeypatch):
    """A company's own sign-up flow (no event id), a new process each time (an empty in-process ledger),
    the company's Redis kept: the rule changes, the person's sign-up is handled again → no second gift.
    RED before 0.7.2 (the new rule's keys matched nothing)."""
    billing = _Billing(monkeypatch)
    flags = _Flags()
    run(_grant(flags, InMemoryLedgerStore(), "per_user_global"))
    run(_grant(flags, InMemoryLedgerStore(), "per_org_per_tier"))
    assert len(billing.posts) == 1
    once = ae.compose_member_joined_grant_key("org_ws_leo_acme", "u_leo")
    assert flags.values.get(once) and flags.expiry[once] is None, "the once-key flag is written with no expiry"
    # CONTROL: a new person under the new rule is gifted, with the new rule's billing key
    run(_grant(flags, InMemoryLedgerStore(), "per_org_per_tier", user="u_ola", org="org_ws_ola_acme"))
    assert billing.posts[-1][0] == "org_ws_ola_acme"
    assert billing.posts[-1][1]["idempotency_key"] == "org:org_ws_ola_acme:initial_credit:free"
    assert len(billing.posts) == 2


def test_a_redis_flag_from_an_earlier_release_still_counts(monkeypatch):
    """Only the 0.7.1 Redis flag survives (`credit_granted:user:{u}`, written with no expiry under
    per_user_global); the rule is now per_org_per_tier → no second gift. RED before 0.7.2."""
    billing = _Billing(monkeypatch)
    flags = _Flags()
    flags.values["credit_granted:user:u_leo"] = b"1"
    run(_grant(flags, InMemoryLedgerStore(), "per_org_per_tier"))
    assert billing.posts == []


def test_CONTROL_an_earlier_per_org_marker_does_not_block_a_new_person_after_a_switch_to_per_person():
    """A per-ORG rule's marker names an org, not a person: after a switch to a per-person rule, a new person
    in that org is NOT treated as already gifted (only the current rule's and per-person keys count)."""
    keys = ae.signup_gift_keys("per_user_global", user_id="u_new", org_id="org_shared", tier_id="free")
    assert "credit_granted:org:org_shared" not in keys["already_gifted_keys"]
    assert "org:org_shared:initial_credit" not in keys["already_gifted_keys"]


def test_an_unreadable_ledger_fails_closed(monkeypatch):
    billing = _Billing(monkeypatch)

    class Broken(InMemoryLedgerStore):
        async def already_done(self, *, dedup_key):
            raise RuntimeError("ledger unavailable (simulated)")

    with pytest.raises(RuntimeError):
        run(_grant(_Flags(), Broken(), "per_user_per_tier"))
    assert billing.posts == [], "no gift when the once-only check cannot be read"


def test_CONTROL_a_readable_ledger_grants(monkeypatch):
    billing = _Billing(monkeypatch)
    run(_grant(_Flags(), InMemoryLedgerStore(), "per_user_per_tier"))
    assert [b["idempotency_key"] for _, b in billing.posts] == ["user:u_leo:initial_credit:free"]
