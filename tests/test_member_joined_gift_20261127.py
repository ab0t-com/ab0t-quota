"""0.7.1 — the sign-up gift for a person who JOINS a company with an account they already have.

Auth sends `org.member.added` for every new membership (`auth.user.registered` only for a new account),
so someone joining a second company never got that company's gift. A company can now opt in
(`"auth_events": {"grant_on_member_joined": true}`); the gift is once per person per company and lands
on the person's own workspace when the event names it (`data.workspace_org_id`).

Pinned (each with a CONTROL):
  * the plan for one event matches the shared vectors (tests/member_joined_golden_20261127.json, also
    read by the Go library);
  * the member-joined handler grants on the person's workspace, once: a redelivery, a re-join after
    removal, or a re-join on another tier gives nothing more; a sign-up and a join of the same person
    give one gift; an unreadable ledger fails closed (no grant, the delivery is retried);
  * opt-in: off by default (the sign-up handler is byte-for-byte 0.7.0: no new ledger row);
  * the sign-up handler lands on `data.workspace_org_id` when auth names it, else as before;
  * a typo in the new config block is refused at load.

RED before 0.7.1: plan_member_joined_grant / EVENT_MEMBER_JOINED / member_joined_grants_enabled do not exist.
Run: .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_member_joined_gift_20261127.py
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from ab0t_quota import auth_events as ae
from ab0t_quota.config_schema import validate_config
from ab0t_quota.errors import QuotaConfigError
from ab0t_quota.handler_ledger import InMemoryLedgerStore

GOLDEN = json.loads((Path(__file__).parent / "member_joined_golden_20261127.json").read_text())


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- shared vectors
@pytest.mark.parametrize("case", GOLDEN["cases"], ids=[c["name"] for c in GOLDEN["cases"]])
def test_plan_matches_the_shared_vectors(case):
    assert ae.plan_member_joined_grant(case["event"], enabled=case["enabled"]) == case["plan"]


def test_the_event_type_is_auths_existing_member_added_webhook():
    assert ae.EVENT_MEMBER_JOINED == GOLDEN["event_type"] == "org.member.added"
    assert ae.compose_member_joined_grant_key("org_x", "u_1") == "member_joined_grant:org_x:u_1"


# ---------------------------------------------------------------- the handlers, end to end on fakes
class Billing:
    """Captures what the handler POSTs to billing (httpx MockTransport)."""

    def __init__(self, monkeypatch):
        self.posts = []
        billing = self

        def handler(request: httpx.Request) -> httpx.Response:
            billing.posts.append({"url": str(request.url), "body": json.loads(request.content or b"{}")})
            return httpx.Response(200, json={"ok": True})

        transport = httpx.MockTransport(handler)

        class _Client(httpx.AsyncClient):
            def __init__(self, *a, **kw):
                kw["transport"] = transport
                super().__init__(*a, **kw)

        monkeypatch.setattr(httpx, "AsyncClient", _Client)

    def orgs(self):
        return [p["url"].split("/billing/")[1].split("/")[0] for p in self.posts]


class Flags:
    """The Redis fast-path flag store (nothing set → the durable ledger decides)."""

    def __init__(self):
        self.values = {}

    async def get(self, key):
        return self.values.get(key)

    async def set(self, key, value, ex=None):
        self.values[key] = value


class Tiers:
    def __init__(self, tier="free"):
        self.tier = tier

    async def get_tier(self, org_id):
        return self.tier


def _handlers(ledger, tiers=None, *, enabled=True, flags=None):
    common = dict(initial_credits={"free": "5.00", "pro": "7.00"}, tier_provider=tiers or Tiers(),
                  redis=flags or Flags(), billing_url="http://billing.test", billing_api_key="ab0t_sk_acme",
                  ledger_store=ledger)
    signup = ae._build_default_credit_grant_handler(**common, member_joined_enabled=enabled)
    joined = ae._build_default_credit_grant_handler(**common, trigger=ae.EVENT_MEMBER_JOINED,
                                                    member_joined_enabled=True)
    return signup, joined


def _joined(event_id, user="u_maya", company="org_brightline_customers", workspace="org_ws_maya_brightline"):
    data = {"user_id": user, "org_id": company, "role": "member", "join_method": "primitive_insert"}
    if workspace:
        data["workspace_org_id"] = workspace
    return {"event_id": event_id, "event_type": "org.member.added", "tenant_id": company, "data": data}


def _registered(event_id, user="u_maya", company="org_brightline_customers", workspace=None):
    data = {"user_id": user, "org_id": company, "email": "maya@example.com"}
    if workspace:
        data["workspace_org_id"] = workspace
    return {"event_id": event_id, "event_type": "auth.user.registered", "data": data}


def test_joining_with_an_existing_account_gets_the_gift_on_her_own_workspace(monkeypatch):
    billing = Billing(monkeypatch)
    _, joined = _handlers(InMemoryLedgerStore())
    run(joined(_joined("evt_1")))
    assert billing.orgs() == ["org_ws_maya_brightline"]
    assert billing.posts[0]["body"]["amount"] == "5.00"


def test_redelivery_and_a_rejoin_on_another_tier_give_nothing_more(monkeypatch):
    billing, ledger = Billing(monkeypatch), InMemoryLedgerStore()
    tiers = Tiers("free")
    _, joined = _handlers(ledger, tiers)
    run(joined(_joined("evt_1")))
    run(joined(_joined("evt_1")))                     # auth redelivers
    tiers.tier = "pro"                                # removed, upgraded, joins again: a NEW event
    run(joined(_joined("evt_2")))
    assert len(billing.posts) == 1, "once per person per company"


def test_CONTROL_without_the_once_key_a_rejoin_on_another_tier_would_grant_again(monkeypatch):
    """The 0.7.0 sign-up handler (option off) keyed on the tier: the same scenario granted twice.
    0.7.2: the sign-up handler always carries the once-per-person key (opted in or not), so it gives
    ONE gift — see tests/test_signup_gift_once_per_person_20261127.py."""
    billing, ledger = Billing(monkeypatch), InMemoryLedgerStore()
    tiers = Tiers("free")
    signup, _ = _handlers(ledger, tiers, enabled=False)
    run(signup(_registered("evt_a", workspace="org_ws_maya_brightline")))
    tiers.tier = "pro"
    run(signup(_registered("evt_b", workspace="org_ws_maya_brightline")))
    assert len(billing.posts) == 1


def test_a_sign_up_then_a_join_of_the_same_person_give_one_gift(monkeypatch):
    billing, ledger = Billing(monkeypatch), InMemoryLedgerStore()
    signup, joined = _handlers(ledger)
    run(signup(_registered("evt_reg", workspace="org_ws_maya_brightline")))
    run(joined(_joined("evt_join")))                  # auth also sends org.member.added for a new account
    assert billing.orgs() == ["org_ws_maya_brightline"]


def test_a_join_then_the_sign_up_event_give_one_gift(monkeypatch):
    billing, ledger = Billing(monkeypatch), InMemoryLedgerStore()
    tiers = Tiers("free")
    signup, joined = _handlers(ledger, tiers)
    run(joined(_joined("evt_join")))
    tiers.tier = "pro"                                # even under another tier
    run(signup(_registered("evt_reg", workspace="org_ws_maya_brightline")))
    assert len(billing.posts) == 1


def test_another_company_is_another_gift(monkeypatch):
    """Each company runs its own service and ledger; the once-key is per company."""
    billing = Billing(monkeypatch)
    _, acme = _handlers(InMemoryLedgerStore())
    _, brightline = _handlers(InMemoryLedgerStore())
    run(acme(_joined("evt_a1", company="org_acme_customers", workspace="org_ws_maya_acme")))
    run(brightline(_joined("evt_b1")))
    assert billing.orgs() == ["org_ws_maya_acme", "org_ws_maya_brightline"]


def test_an_unreadable_ledger_fails_closed(monkeypatch):
    billing = Billing(monkeypatch)

    class Broken(InMemoryLedgerStore):
        async def already_done(self, *, dedup_key):
            if dedup_key.startswith("member_joined_grant:"):
                raise RuntimeError("ledger unavailable (simulated)")
            return await super().already_done(dedup_key=dedup_key)

    _, joined = _handlers(Broken())
    with pytest.raises(RuntimeError):
        run(joined(_joined("evt_1")))
    assert billing.posts == [], "no gift when the once-only check cannot be read"


def test_option_off_keeps_the_0_7_0_sign_up_handler(monkeypatch):
    billing, ledger = Billing(monkeypatch), InMemoryLedgerStore()
    signup, _ = _handlers(ledger, enabled=False)
    run(signup(_registered("evt_reg")))
    assert billing.orgs() == ["org_brightline_customers"]
    # 0.7.2: the sign-up gift always writes the once-per-person key (opted in or not).
    assert run(ledger.already_done(dedup_key=ae.compose_member_joined_grant_key("org_brightline_customers", "u_maya"))), \
        "0.7.2: the once-per-person row is written with the option off too"


def test_CONTROL_option_on_the_sign_up_handler_writes_the_once_key(monkeypatch):
    Billing(monkeypatch)
    ledger = InMemoryLedgerStore()
    signup, _ = _handlers(ledger, enabled=True)
    run(signup(_registered("evt_reg")))
    assert run(ledger.already_done(dedup_key=ae.compose_member_joined_grant_key("org_brightline_customers", "u_maya")))


def test_sign_up_gift_lands_on_the_workspace_auth_names(monkeypatch):
    billing = Billing(monkeypatch)
    signup, _ = _handlers(InMemoryLedgerStore(), enabled=False)
    run(signup(_registered("evt_1", workspace="org_ws_maya_brightline")))
    run(signup(_registered("evt_2", user="u_ken")))   # CONTROL: no field → the event org, as before
    assert billing.orgs() == ["org_ws_maya_brightline", "org_brightline_customers"]


# ---------------------------------------------------------------- the company's switch
def test_opt_in_is_off_by_default_and_only_true_turns_it_on():
    assert ae.member_joined_grants_enabled({}) is False
    assert ae.member_joined_grants_enabled({"auth_events": {}}) is False
    assert ae.member_joined_grants_enabled({"auth_events": {"grant_on_member_joined": "yes"}}) is False
    assert ae.member_joined_grants_enabled({"auth_events": {"grant_on_member_joined": True}}) is True


@pytest.mark.parametrize("block", [{"grant_on_member_join": True}, {"grant_on_member_joined": "true"}, "on"])
def test_a_typo_in_the_new_block_is_refused_at_load(block):
    with pytest.raises(QuotaConfigError):
        validate_config({"auth_events": block})


def test_CONTROL_the_documented_block_loads():
    validate_config({"auth_events": {"grant_on_member_joined": True, "$comment": "gift on join"}})
    validate_config({"billing_integration": {"price_list": False}})
    with pytest.raises(QuotaConfigError):
        validate_config({"billing_integration": {"price_list": "no"}})


def test_setup_registers_the_member_handler_only_when_opted_in():
    src = (Path(ae.__file__).parent / "setup.py").read_text()
    i = src.index("member_joined = _ae.member_joined_grants_enabled(config)")
    block = src[i:i + 2400]  # 0.7.3: the provider NameError fix added 5 lines above this block
    assert "if member_joined:" in block
    j = block.index("if member_joined:")
    assert "_ae.register_handler(_ae.EVENT_MEMBER_JOINED, member_handler)" in block[j:]
    assert "member_joined_enabled=member_joined" in block
