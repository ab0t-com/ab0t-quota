"""`python -m ab0t_quota doctor --money` — the money-safety checklist (0.7.3).

Why: a company can follow the docs, start cleanly, and still lose money without noticing — a sign-up
gift subscribed to events nobody sends, paid mode switched off by a missing key, a price list billing
refuses, paying customers resolved to the free tier. This checklist asks the eight questions that
catch those, and answers each honestly: what was checked is graded, what could not be checked says
`not_checked` and why — never "OK" for something unseen.

Checks (same ids, names and grading rules in the Go library's `quotactl doctor --money`; shared cases
in tests/money_safety_golden_20261128.json):

  M1 paid_mode                  paid mode is on wherever the config declares money
  M2 price_list                 the declared price list reached billing (`published`)
  M3 gift_events                the gift's events are ones auth delivers, subscribed, and one arrived
  M4 tier_resolution            a given (paying) org resolves to the tier it pays for
  M5 billing_model_for_runtime  every tier's billing_model / credit_grant is valid for THIS runtime
  M6 no_dev_escapes             no outbox.allow_ephemeral / billing.enable_paid=false in production
  M7 negative_balance           how a prepaid balance below zero is prevented (billing-side: stated)
  M8 failed_permanent_alert     gifts that failed for good are seen by a person

`money_checklist(config, facts)` is pure: the config document plus the facts a run gathered (None =
not checked). `gather_facts(...)` gathers them from the environment, and — only when asked — from the
running service (`--service-url`: its /quota/capabilities) and from auth / billing / the handler
ledger (`--live`: read-only requests).
"""
from __future__ import annotations

import os
from typing import Any, Mapping, Optional

CHECKS = (
    ("M1", "paid_mode"),
    ("M2", "price_list"),
    ("M3", "gift_events"),
    ("M4", "tier_resolution"),
    ("M5", "billing_model_for_runtime"),
    ("M6", "no_dev_escapes"),
    ("M7", "negative_balance"),
    ("M8", "failed_permanent_alert"),
)
GRADES = ("good", "info", "attention", "risk", "not_checked")
_RANK = {"good": 0, "info": 1, "not_checked": 2, "attention": 3, "risk": 4}

_CANONICAL_MODELS = {"capacity_only", "consumption_only", "subscription_with_credits", "subscription_unlock_only",
                     "metered", "seat_based", "subscription_with_overage", "one_time_purchase"}
_EXPERIMENTAL_MODELS = {"metered", "seat_based", "subscription_with_overage", "one_time_purchase"}
_ALIASES = {"free_tier": "capacity_only", "enterprise": "capacity_only", "metered_billing": "metered"}
_PROD = ("prod", "production")
_DEV = ("dev", "development", "local", "test")


def _tiers(config: Mapping[str, Any]) -> list:
    tiers = config.get("tiers") if isinstance(config, Mapping) else None
    return [t for t in tiers if isinstance(t, Mapping)] if isinstance(tiers, list) else []


def _grant(tier: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    g = tier.get("credit_grant")
    return g if isinstance(g, Mapping) else None


def _products(config: Mapping[str, Any]) -> bool:
    pricing = config.get("pricing") if isinstance(config, Mapping) else None
    return isinstance(pricing, Mapping) and isinstance(pricing.get("products"), Mapping) and bool(pricing["products"])


def _any_grant(config) -> bool:
    return any(_grant(t) is not None or t.get("initial_credit") for t in _tiers(config))


def _gift_tiers(config) -> list:
    out = []
    for t in _tiers(config):
        g = _grant(t)
        if (g is not None and g.get("trigger") in ("signup", None, "")) or (g is None and t.get("initial_credit")):
            out.append(t)
    return out


def _priced(config) -> bool:
    if _products(config) or _any_grant(config):
        return True
    for t in _tiers(config):
        if t.get("price") or t.get("billing_model") in ("consumption_only", "subscription_with_credits",
                                                         "subscription_unlock_only"):
            return True
    return False


def _member_joined(config) -> bool:
    block = config.get("auth_events") if isinstance(config, Mapping) else None
    return isinstance(block, Mapping) and block.get("grant_on_member_joined") is True


def required_gift_events(config) -> list:
    return ["auth.user.registered"] + (["org.member.added"] if _member_joined(config) else [])


def _f(facts: Mapping[str, Any], key: str):
    return facts.get(key) if isinstance(facts, Mapping) else None


def _row(cid: str, name: str, grade: str, detail: str, remedy: str = "") -> dict:
    return {"id": cid, "name": name, "grade": grade, "detail": detail, "remedy": remedy}


def money_checklist(config: Mapping[str, Any], facts: Mapping[str, Any]) -> list:
    """Pure: grade the eight money checks. ``facts`` keys (any may be None = not checked): runtime,
    environment, paid ("on"|"off"), paid_detail, paid_code_visible (bool), price_list (the capability
    string), webhook_secret_set (bool), subscribed_events (list), gift_events_seen (int), tier_lookup
    ({org, outcome: ok|forbidden|unreachable|error, tier, expect_tier}), failed_permanent_grants (int)."""
    config = config if isinstance(config, Mapping) else {}
    facts = facts if isinstance(facts, Mapping) else {}
    runtime = _f(facts, "runtime") or "python"
    env = (_f(facts, "environment") or "").lower()
    code_visible = _f(facts, "paid_code_visible") is True
    out = []

    # M1 — paid mode where money is declared.
    paid, paid_detail = _f(facts, "paid"), _f(facts, "paid_detail") or ""
    if not _priced(config):
        out.append(_row("M1", "paid_mode", "info", "nothing in this config is priced or gifted; paid mode is not needed"))
    elif paid == "off":
        out.append(_row("M1", "paid_mode", "risk",
                        "the config declares money but paid mode is OFF" + (f" ({paid_detail})" if paid_detail else "")
                        + ": priced usage is not sent to billing and no sign-up gift is granted",
                        "set BILLING_SERVICE_API_KEY (the key `authsetup connect billing` prints) and remove any "
                        "enable_paid=False / Options.EnablePaid=&false"))
    elif paid == "on":
        if code_visible:
            out.append(_row("M1", "paid_mode", "good", "paid mode is on" + (f" ({paid_detail})" if paid_detail else "")))
        else:
            out.append(_row("M1", "paid_mode", "attention",
                            "paid mode is on from this environment" + (f" ({paid_detail})" if paid_detail else "")
                            + "; your code can still switch it off (Python setup_quota(enable_paid=False), Go "
                            "Options.EnablePaid=&false) and doctor cannot see code",
                            "run with --service-url to read the running service's own answer"))
    else:
        out.append(_row("M1", "paid_mode", "not_checked", "paid mode was not determined"))

    # M2 — the price list reached billing.
    bi = config.get("billing_integration")
    pl = _f(facts, "price_list") or ""
    if not _products(config):
        out.append(_row("M2", "price_list", "info", "no pricing.products declared: there is no price list to publish"))
    elif isinstance(bi, Mapping) and bi.get("price_list") is False:
        out.append(_row("M2", "price_list", "attention",
                        "publishing is switched off (billing_integration.price_list=false): billing cannot check "
                        "the rates your usage events carry"))
    elif not pl:
        out.append(_row("M2", "price_list", "not_checked",
                        "the publish outcome is known only to the running service (capability price_list)",
                        "run with --service-url (Python) or read q.Capabilities().PriceList (Go)"))
    elif pl.startswith("published"):
        out.append(_row("M2", "price_list", "good", pl))
    elif pl.startswith("refused(403"):
        out.append(_row("M2", "price_list", "risk", pl,
                        "billing has not bound this service name to your account: run `authsetup status` and send its "
                        "price-list request (reference PL-…) to ab0t support; the library retries every 6h"))
    elif pl.startswith("refused(") or pl.startswith("not_published"):
        out.append(_row("M2", "price_list", "risk", pl, "see the service log line for the price list"))
    else:
        out.append(_row("M2", "price_list", "attention", pl))

    # M3 — the gift's events.
    required = required_gift_events(config)
    subscribed = _f(facts, "subscribed_events")
    seen = _f(facts, "gift_events_seen")
    if not _gift_tiers(config):
        out.append(_row("M3", "gift_events", "info", "no sign-up gift declared (no credit_grant with trigger signup)"))
    elif _f(facts, "webhook_secret_set") is False:
        out.append(_row("M3", "gift_events", "risk",
                        "AB0T_AUTH_WEBHOOK_SECRET is not set: the receiver rejects every auth event, so no gift "
                        "can arrive", "set AB0T_AUTH_WEBHOOK_SECRET to the subscription's secret"))
    elif subscribed is None:
        out.append(_row("M3", "gift_events", "not_checked",
                        f"the auth subscription was not checked (the gift needs {', '.join(required)})",
                        "run with --live and AB0T_AUTH_AUTH_URL, AB0T_AUTH_ADMIN_TOKEN, AB0T_AUTH_WEBHOOK_PUBLIC_URL"))
    else:
        missing = [e for e in required if e not in subscribed]
        if missing:
            out.append(_row("M3", "gift_events", "risk",
                            f"the subscription listens to {', '.join(subscribed) or 'nothing'}; the gift needs "
                            f"{', '.join(missing)} — auth delivers the gift on those events only",
                            "re-run `subscribe-events --rotate-secret` (Go) or delete and re-create the "
                            "subscription with the default events (Python)"))
        elif seen is None:
            out.append(_row("M3", "gift_events", "attention",
                            "subscribed to the right events; doctor could not see whether one has arrived",
                            "declare the ledger (AB0T_QUOTA_DDB_TABLE / QUOTA_REDIS_URL) and run with --live"))
        elif not seen:
            out.append(_row("M3", "gift_events", "attention",
                            "subscribed to the right events, but no gift event has been handled yet",
                            "sign up a test user in dev and run again (auth must have webhook delivery on in "
                            "that environment)"))
        else:
            out.append(_row("M3", "gift_events", "good", f"subscribed to {', '.join(required)}; {seen} gift "
                                                            f"event(s) handled"))

    # M4 — tier resolution.
    tp = config.get("tier_provider") if isinstance(config.get("tier_provider"), Mapping) else {}
    kind = tp.get("type") or ("mesh" if runtime == "python" else "")
    default_tier = str(tp.get("default_tier") or ("free" if runtime == "python" else ""))
    lookup = _f(facts, "tier_lookup")
    lookup = lookup if isinstance(lookup, Mapping) else None
    expect = (lookup or {}).get("expect_tier")
    if kind == "jwt" and not (lookup and lookup.get("outcome") == "ok" and expect):
        out.append(_row("M4", "tier_resolution", "attention",
                        "tier_provider jwt: tokens issued by the ab0t auth service (https://auth.service.ab0t.com) "
                        "carry no tier claim, so unless your own issuer adds one every customer resolves to "
                        f"default_tier \"{default_tier}\"",
                        "use \"tier_provider\": {\"type\": \"mesh\"}"))
    elif lookup is None:
        out.append(_row("M4", "tier_resolution", "not_checked", "no org was looked up",
                        "run with --live --org <an org that pays> --expect-tier <its tier>"))
    elif lookup.get("outcome") == "forbidden":
        out.append(_row("M4", "tier_resolution", "risk",
                        f"billing refused to read org {lookup.get('org')}'s tier with this service's key (403): "
                        f"every customer falls back to default_tier \"{default_tier}\", paying or not",
                        "ask your provider for the cross-customer tier read on your billing key"))
    elif lookup.get("outcome") != "ok":
        out.append(_row("M4", "tier_resolution", "not_checked",
                        f"the tier lookup failed ({lookup.get('outcome')}: {lookup.get('detail', '')})"))
    else:
        tier = lookup.get("tier")
        if expect and tier != expect:
            out.append(_row("M4", "tier_resolution", "risk",
                            f"org {lookup.get('org')} resolves to \"{tier}\", expected \"{expect}\"",
                            "check that the payment reached billing's tier (the price → tier map)"))
        elif expect:
            out.append(_row("M4", "tier_resolution", "good", f"org {lookup.get('org')} resolves to \"{tier}\""))
        elif tier == default_tier:
            out.append(_row("M4", "tier_resolution", "attention",
                            f"org {lookup.get('org')} resolves to the default tier \"{tier}\" — if it pays, its "
                            f"payment did not reach billing's tier", "re-run with --expect-tier <its paid tier>"))
        else:
            out.append(_row("M4", "tier_resolution", "good", f"org {lookup.get('org')} resolves to \"{tier}\""))

    # M5 — billing_model / credit_grant valid for this runtime.
    issues: list = []
    for t in _tiers(config):
        tid = t.get("tier_id", "?")
        bm = t.get("billing_model")
        if isinstance(bm, str) and bm:
            canon = _ALIASES.get(bm, bm)
            if bm in _ALIASES:
                issues.append(("attention", f"tier {tid}: billing_model \"{bm}\" is an alias of \"{canon}\""))
            if canon not in _CANONICAL_MODELS:
                issues.append(("risk", f"tier {tid}: billing_model \"{bm}\" is not a billing model"))
            elif canon in _EXPERIMENTAL_MODELS:
                issues.append(("risk", f"tier {tid}: billing_model \"{bm}\" is experimental: no runtime in either "
                                       f"library, the tier runs as limits only"))
        g = _grant(t)
        if g is not None:
            trig = g.get("trigger")
            if trig == "scheduled_period_start":
                issues.append(("risk", f"tier {tid}: credit_grant trigger scheduled_period_start is never fired: "
                                       f"this grant is never given"))
            if runtime == "go":
                if trig == "subscription_invoice_paid" or bm == "subscription_with_credits":
                    issues.append(("attention", f"tier {tid}: the Go library has no Stripe invoice path — plan "
                                                f"credit is not applied by this runtime"))
                if g.get("lifecycle") not in (None, "", "persistent", "use_it_or_lose_it", "rollover_capped"):
                    issues.append(("risk", f"tier {tid}: credit_grant.lifecycle \"{g.get('lifecycle')}\" is not "
                                           f"known to the Go library (billing refuses the grant)"))
                if g.get("destination") not in (None, "", "credit_balance", "subscription_credit"):
                    issues.append(("risk", f"tier {tid}: credit_grant.destination \"{g.get('destination')}\" is not "
                                           f"known to the Go library (billing refuses the grant)"))
    if issues:
        worst = max((g for g, _ in issues), key=lambda g: _RANK[g])
        out.append(_row("M5", "billing_model_for_runtime", worst, "; ".join(d for _, d in issues)))
    else:
        out.append(_row("M5", "billing_model_for_runtime", "good",
                        f"every tier's billing_model and credit_grant is valid for the {runtime} library"))

    # M6 — dev escapes.
    # The code-level switches (setup_quota(enable_paid=False), Go Options.EnablePaid=&false) are not in
    # the config: they show up as paid "off" from the running service (M1), and are named below when unseen.
    escapes = []
    outbox = config.get("outbox")
    if isinstance(outbox, Mapping) and outbox.get("allow_ephemeral") is True:
        escapes.append("outbox.allow_ephemeral=true (billing is disabled when the outbox is not durable)")
    if escapes:
        grade = "risk" if env in _PROD else ("info" if env in _DEV else "attention")
        out.append(_row("M6", "no_dev_escapes", grade, "; ".join(escapes)
                        + ("" if env else " — the environment was not named (pass --environment)"),
                        "remove them from the production config"))
    elif code_visible:
        out.append(_row("M6", "no_dev_escapes", "good", "no dev escape in the config or the running service"))
    else:
        out.append(_row("M6", "no_dev_escapes", "attention",
                        "the config has no dev escape; doctor cannot see code (setup_quota(enable_paid=False), "
                        "Options.EnablePaid=&false)", "grep your service for enable_paid / EnablePaid"))

    # M7 — negative balance (billing-side; never visible to the library).
    if _products(config):
        detail = ("billing lets a prepaid balance go below zero by default (a platform setting this library cannot "
                  "see); work metered through the meter reserves funds first, which bounds it — usage you record "
                  "without a reservation can still take a balance below zero")
    else:
        detail = ("billing lets a prepaid balance go below zero by default (a platform setting this library cannot "
                  "see): usage you record is charged even when the balance is empty")
    out.append(_row("M7", "negative_balance", "not_checked", detail,
                    "gate paid work on a reservation (the meter) or a balance check before it starts"))

    # M8 — failed_permanent grants.
    failed = _f(facts, "failed_permanent_grants")
    if not _any_grant(config):
        out.append(_row("M8", "failed_permanent_alert", "info", "no credit_grant declared"))
    elif isinstance(failed, int) and failed > 0:
        out.append(_row("M8", "failed_permanent_alert", "risk",
                        f"{failed} gift grant(s) failed for good and were never given",
                        "fix the cause, re-run them (backfill), and alert on ledger status failed_permanent"))
    else:
        out.append(_row("M8", "failed_permanent_alert", "attention",
                        "a gift that fails for good is recorded as failed_permanent in the ledger; the library "
                        "sends no alert for it" + (" (none found now)" if failed == 0 else ""),
                        "alert on ledger rows with status failed_permanent (e.g. `events --status failed_permanent` "
                        "on a schedule)"))
    return out


# ---------------------------------------------------------------- gathering facts (I/O)

def _environment(explicit: Optional[str]) -> Optional[str]:
    return explicit or os.getenv("AB0T_ENVIRONMENT") or os.getenv("ENVIRONMENT") or None


async def gather_facts(config: Mapping[str, Any], *, environment: Optional[str] = None, org: Optional[str] = None,
                       expect_tier: Optional[str] = None, service_url: Optional[str] = None, live: bool = False,
                       timeout: float = 5.0) -> dict:
    """Collect the facts ``money_checklist`` grades. Reads env; contacts NOTHING unless ``service_url``
    (GET its /quota/capabilities) or ``live`` (GET auth's subscriptions, GET billing's tier for ``org``,
    read the declared handler ledger). Every failure becomes None (not checked), never a pass."""
    import httpx

    from .auth_events import WEBHOOK_PATH, signup_gift_event_types
    from .mesh_env import service_api_key
    from .setup import _mesh_url

    facts: dict = {"runtime": "python", "environment": _environment(environment), "paid": None, "paid_detail": "",
                   "paid_code_visible": False, "price_list": None, "webhook_secret_set": None,
                   "subscribed_events": None, "gift_events_seen": None, "tier_lookup": None,
                   "failed_permanent_grants": None}
    billing_key = service_api_key("billing")
    facts["paid"] = "on" if billing_key else "off"
    facts["paid_detail"] = ("a billing key is set and setup_quota's default is enable_paid=True" if billing_key
                            else "no billing key: set BILLING_SERVICE_API_KEY")
    facts["webhook_secret_set"] = bool(os.getenv("AB0T_AUTH_WEBHOOK_SECRET"))

    if service_url:
        try:
            async with httpx.AsyncClient(timeout=timeout) as c:
                r = await c.get(service_url.rstrip("/") + "/quota/capabilities")
            caps = r.json() if r.status_code == 200 else None
            caps = caps.get("capabilities", caps) if isinstance(caps, dict) else None
        except Exception:
            caps = None
        if isinstance(caps, dict):
            paid = str(caps.get("paid", ""))
            if paid:
                facts["paid"] = "on" if paid.startswith("ON") else "off"
                facts["paid_detail"] = paid
                facts["paid_code_visible"] = True
            if caps.get("price_list"):
                facts["price_list"] = str(caps["price_list"])
            cg = str(caps.get("credit_grant", ""))
            if "AB0T_AUTH_WEBHOOK_SECRET not set" in cg:
                facts["webhook_secret_set"] = False

    if live:
        auth_url = os.getenv("AB0T_AUTH_AUTH_URL", "").rstrip("/")
        token = os.getenv("AB0T_AUTH_ADMIN_TOKEN", "")
        public_url = os.getenv("AB0T_AUTH_WEBHOOK_PUBLIC_URL", "").rstrip("/")
        if auth_url and token and public_url:
            endpoint = f"{public_url}/api/quotas{WEBHOOK_PATH}"
            try:
                async with httpx.AsyncClient(timeout=timeout) as c:
                    r = await c.get(f"{auth_url}/events/subscriptions?limit=100",
                                    headers={"Authorization": f"Bearer {token}"})
                if r.status_code == 200:
                    body = r.json()
                    items = body if isinstance(body, list) else (body or {}).get("items") or []
                    found = [s for s in items if isinstance(s, dict) and s.get("endpoint") == endpoint]
                    facts["subscribed_events"] = list(found[0].get("event_types") or []) if found else []
            except Exception:
                pass
        if org:
            tp = config.get("tier_provider") if isinstance(config.get("tier_provider"), dict) else {}
            kind = tp.get("type", "mesh")
            if kind in ("mesh", "billing"):
                try:
                    async with httpx.AsyncClient(timeout=timeout) as c:
                        r = await c.get(f"{_mesh_url('billing')}/billing/{org}/tier", headers={"X-API-Key": billing_key})
                    if r.status_code == 200:
                        facts["tier_lookup"] = {"org": org, "outcome": "ok", "tier": (r.json() or {}).get("tier_id"),
                                                "expect_tier": expect_tier}
                    elif r.status_code in (401, 403):
                        facts["tier_lookup"] = {"org": org, "outcome": "forbidden", "tier": None,
                                                "expect_tier": expect_tier}
                    else:
                        facts["tier_lookup"] = {"org": org, "outcome": "error", "tier": None,
                                                "expect_tier": expect_tier, "detail": f"HTTP {r.status_code}"}
                except Exception as e:
                    facts["tier_lookup"] = {"org": org, "outcome": "unreachable", "tier": None,
                                            "expect_tier": expect_tier, "detail": type(e).__name__}
            elif kind == "static":
                # What this library runs: the static provider serves default_tier (no mapping from config).
                facts["tier_lookup"] = {"org": org, "outcome": "ok", "tier": tp.get("default_tier", "free"),
                                        "expect_tier": expect_tier}
        if os.getenv("AB0T_QUOTA_DDB_TABLE") or os.getenv("QUOTA_REDIS_URL"):
            try:
                from .__main__ import _build_store_from_env
                from .handler_ledger import LedgerStatus
                store = _build_store_from_env()
                gift = set(signup_gift_event_types(config))
                seen = 0
                for status in (LedgerStatus.SUCCESS, LedgerStatus.SKIPPED):
                    seen += sum(1 for row in await store.query_by_status(status, limit=500) if row.event_type in gift)
                facts["gift_events_seen"] = seen
                facts["failed_permanent_grants"] = sum(
                    1 for row in await store.query_by_status(LedgerStatus.FAILED_PERMANENT, limit=500)
                    if row.event_type in gift)
            except (Exception, SystemExit):
                pass
    return facts


def render(findings: list) -> str:
    lines = ["DOCTOR --money — the money-safety checklist (not_checked = doctor could not see it; never a pass)"]
    for f in findings:
        lines.append(f"  {f['id']} {f['grade'].upper():<12} {f['name']:<26} {f['detail']}")
        if f.get("remedy") and f["grade"] in ("risk", "attention", "not_checked"):
            lines.append(f"     remedy: {f['remedy']}")
    return "\n".join(lines)


__all__ = ["CHECKS", "GRADES", "money_checklist", "gather_facts", "render", "required_gift_events"]
