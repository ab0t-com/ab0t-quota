"""Config document schema (T-19) — makes the config's SHAPE checkable before
any I/O, and publishes the artifact the example config already points at
(`"$schema": "quota-config-schema.json"`).

Scope, deliberately narrow (design §3 + T-19's recorded verification):
  * the `storage` block is STRICT — unknown keys and wrong types are config
    errors ("a typo must never silently change enforcement", D-14/D-48;
    a mistyped `redis_ur` was silently ignored before this module);
  * comment keys (`$…` / `_…`) are always allowed;
  * every OTHER top-level block stays permissive (forward-compat — Go's
    `Extra` map behaves the same), validated by its own loader as today —
    except two money options checked here when present (0.7.0):
    `tiers[].default_limits` and `pricing.products.<product>.funding_sources`.

`null ≠ absent ≠ invalid` is the RESOLVER's job on the parsed dict
(ab0t_quota/resolve.py); this module only rejects *invalid*.
"""
from __future__ import annotations

import json
from typing import Any, Mapping, Optional

from .errors import QuotaConfigError

# storage.<key> -> accepted python types (None allowed for every Optional).
_STORAGE_KEYS: dict[str, tuple] = {
    "redis_url": (str,),
    "redis_password": (str,),
    "redis_key_prefix": (str,),
    "dynamodb_table": (str,),
    "dynamodb_region": (str,),
    "dynamodb_endpoint": (str,),
    "persistence_enabled": (bool,),
    "persistence_sync_interval_seconds": (int, float),
    "redis_cluster_confirmed_disabled": (bool,),
    "redis_durability_confirmed": (bool,),
    "redis_scripting_confirmed": (bool,),   # T-9: D-73 hatch (unverifiable probe only)
    "ddb_pitr_confirmed": (bool,),
    "auto_create_tables": (bool,),          # T-6: opt-in table creation (default false)
    "connect_retry_seconds": (int, float),  # D-2 lever
    "keyspace_version": (int,),             # K-1: 1|2 — READ-authoritative key shape
    "keyspace_dual_write": (bool,),         # K-1: maintain BOTH shapes during migration
}

_ENGINE_MODES = ("local", "byo_redis", "bridge")


def _is_comment(key: str) -> bool:
    return key.startswith("$") or key.startswith("_")


def validate_config(config: Mapping[str, Any]) -> None:
    """Raise QuotaConfigError [QUOTA-CFG-006] on an invalid document shape.
    Collects ALL violations so the operator fixes the file once."""
    problems: list[str] = []

    storage = config.get("storage")
    if storage is not None and not isinstance(storage, Mapping):
        problems.append("storage: must be an object")
    elif isinstance(storage, Mapping):
        for key, value in storage.items():
            if _is_comment(key):
                continue
            if key not in _STORAGE_KEYS:
                problems.append(
                    f"storage.{key}: unknown key (a typo here would silently change "
                    f"behaviour). Allowed: {', '.join(sorted(_STORAGE_KEYS))}")
            elif value is not None:
                expected = _STORAGE_KEYS[key]
                # bool is an int subclass — a bool never satisfies a number slot
                ok = isinstance(value, expected) and not (
                    isinstance(value, bool) and bool not in expected)
                if not ok:
                    problems.append(
                        f"storage.{key}: expected "
                        f"{'/'.join(t.__name__ for t in expected)}, "
                        f"got {type(value).__name__}")
        # Announced in the 0.6.x CHANGELOG, enforced by Go at boot, and the
        # Python keyspace is hard-fixed to `quota:` — a custom prefix was
        # silently IGNORED here (Gate E cross-lane finding).
        # K-1 (keyspace spec §3.1): only defined versions — an unknown version
        # must never silently fall back to a shape (it would orphan counters).
        ksv = storage.get("keyspace_version")
        if ksv is not None and not (isinstance(ksv, int)
                                    and not isinstance(ksv, bool) and ksv in (1, 2)):
            problems.append(
                f"storage.keyspace_version: must be 1 or 2 (got {ksv!r}) — an "
                f"unknown keyspace version would orphan every live counter")
        # K-9: setup_quota now consumes keyspace_version/keyspace_dual_write
        # (local/byo_redis). Bridge mode still refuses a declared state in
        # setup_quota itself (D-KS-8 — never a silent no-op).
        prefix = storage.get("redis_key_prefix")
        if prefix is not None and prefix != "quota":
            problems.append(
                f"storage.redis_key_prefix: custom prefixes are not allowed "
                f"(got {prefix!r}; must be \"quota\" or omitted) — a custom "
                f"value forks the keyspace, breaks cross-runtime sharing, and "
                f"Python's keyspace is fixed to quota: (it was silently ignored)")

    mode = config.get("engine_mode")
    if mode is not None and mode not in _ENGINE_MODES:
        problems.append(f"engine_mode: {mode!r} is not one of {_ENGINE_MODES} "
                        f"(an unknown mode must never silently fall back)")

    tiers = config.get("tiers")
    if tiers is not None and not isinstance(tiers, list):
        problems.append("tiers: must be an array of tier objects")

    # 0.7.0 — the two client-declared billing options are checked here so a typo is a startup
    # error listed with everything else, never a silent widening of what may pay (funding_sources)
    # or a cap that silently means "unlimited" (default_limits: 0). Rules: billing_options.py.
    from .billing_options import validate_default_limits, validate_funding_sources
    from .money import MoneyError, config_money
    if isinstance(tiers, list):
        for i, tier in enumerate(tiers):
            if isinstance(tier, Mapping) and tier.get("default_limits") is not None:
                try:
                    validate_default_limits(tier["default_limits"],
                                            where=f"tiers[{i}].default_limits")
                except ValueError as e:
                    problems.append(str(e))
    pricing = config.get("pricing")
    products = pricing.get("products") if isinstance(pricing, Mapping) else None
    if isinstance(products, Mapping):
        for product_id, product in products.items():
            if isinstance(product, Mapping) and "funding_sources" in product:
                try:
                    validate_funding_sources(
                        product["funding_sources"],
                        where=f"pricing.products.{product_id}.funding_sources")
                except ValueError as e:
                    problems.append(str(e))
            # 0.7.0 — money is exact: a declared price with more than 6 decimal places (or a JSON
            # number a double cannot carry exactly) is a load error, never a silently rounded
            # price. Presence/positivity stay the meter's / BudgetChecker's checks.
            variants = product.get("variants") if isinstance(product, Mapping) else None
            if isinstance(variants, Mapping):
                for variant_id, variant in variants.items():
                    if not isinstance(variant, Mapping):
                        continue
                    for price_key in ("price_per_hour", "allocation_price"):
                        raw = variant.get(price_key)
                        if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
                            continue
                        try:
                            config_money(raw, where=(f"pricing.products.{product_id}.variants."
                                                     f"{variant_id}.{price_key}"))
                        except MoneyError as e:
                            if e.kind in ("precision", "range"):
                                problems.append(str(e))

    # 0.7.1 — two new switches, checked strictly (they are new, so no existing config breaks):
    # a typo must never silently leave a company's gift rule or its price publishing on/off.
    auth_events = config.get("auth_events")
    if auth_events is not None:
        if not isinstance(auth_events, Mapping):
            problems.append("auth_events: must be an object")
        else:
            for key, value in auth_events.items():
                if _is_comment(key):
                    continue
                if key != "grant_on_member_joined":
                    problems.append(f"auth_events.{key}: unknown key (a typo here would silently change "
                                    f"who gets a sign-up gift). Allowed: grant_on_member_joined")
                elif not isinstance(value, bool):
                    problems.append(f"auth_events.grant_on_member_joined: expected true/false, "
                                    f"got {type(value).__name__}")
    bi = config.get("billing_integration")
    if isinstance(bi, Mapping) and "price_list" in bi and not isinstance(bi["price_list"], bool):
        problems.append(f"billing_integration.price_list: expected true/false, got {type(bi['price_list']).__name__}")

    # `resources` stays permissive on shape (ResourceDef validates the rest at
    # load), but the customer-facing copy fields are checked here: a mistyped
    # `action_hints` would silently cost every 429 its remediation sentence,
    # which is the class of defect D-CK-1 exists to close.
    resources = config.get("resources")
    if resources is not None and not isinstance(resources, list):
        problems.append("resources: must be an array of resource objects")
    elif isinstance(resources, list):
        for i, res in enumerate(resources):
            if not isinstance(res, Mapping):
                problems.append(f"resources[{i}]: must be an object")
                continue
            for field in ("display_name", "action_hint", "description", "unit"):
                val = res.get(field)
                if val is not None and not isinstance(val, str):
                    problems.append(
                        f"resources[{i}].{field}: expected string, "
                        f"got {type(val).__name__}")

    if problems:
        raise QuotaConfigError(
            name="quota config document", config_key="(document)",
            code="QUOTA-CFG-006",
            state=f"{len(problems)} shape violation(s)",
            env_names=("QUOTA_CONFIG_PATH",),
            remedy="fix every violation listed below, then re-run:\n               - "
                   + "\n               - ".join(problems),
            docs_anchor="config",
        )


# 0.7.1 — two keys whose default the Go library used to differ on: since ab0t-quota-go v0.3.0 both
# libraries default them to TRUE (this library always did; its behaviour is unchanged). Both libraries
# print EXACTLY these texts when a config omits the key (shared vectors
# tests/config_default_warnings_golden_*.json), so a team running both sees one message.
ENFORCEMENT_ENABLED_UNSET_WARNING = (
    'enforcement.enabled is not set: the default is now true (limits enforced); it was false (EVERY '
    'request allowed) in the Go library before v0.3.0 — set it explicitly to keep the old Go behaviour '
    '("enforcement": {"enabled": false}) or to silence this warning ("enforcement": {"enabled": true})')


def reset_on_downgrade_unset_warning(tier_id: str) -> str:
    return (f'tier "{tier_id}": credit_grant.reset_on_downgrade is not set: the default is now true (the '
            "grant's balance is reset when the org moves to a lower tier); it was false in the Go library "
            'before v0.3.0 — set it explicitly to keep the old Go behaviour ("reset_on_downgrade": false) '
            "or to silence this warning")


def default_divergence_warnings(config: Mapping[str, Any]) -> list:
    """0.7.1 — warnings for the keys whose default the Go library changed in v0.3.0 (to this library's
    true): ``enforcement.enabled`` and each tier's ``credit_grant.reset_on_downgrade``, when absent.
    Pure; changes nothing. ``setup_quota`` logs each at WARNING."""
    out: list = []
    enforcement = config.get("enforcement") if isinstance(config, Mapping) else None
    if not (isinstance(enforcement, Mapping) and "enabled" in enforcement):
        out.append(ENFORCEMENT_ENABLED_UNSET_WARNING)
    tiers = config.get("tiers") if isinstance(config, Mapping) else None
    for tier in tiers if isinstance(tiers, list) else []:
        if not isinstance(tier, Mapping):
            continue
        grant = tier.get("credit_grant")
        if isinstance(grant, Mapping) and "reset_on_downgrade" not in grant:
            out.append(reset_on_downgrade_unset_warning(str(tier.get("tier_id", ""))))
    return out


def billing_model_warnings(config: Mapping[str, Any]) -> list:
    """0.7.3 — per tier, in order: a billing_model that is the Go library's name for one of ours (an
    alias, accepted), and a credit_grant whose trigger no runtime fires (``scheduled_period_start``:
    accepted, never given). The texts both libraries print (tests/billing_models_golden_20261128.json).
    Pure; ``setup_quota`` logs each at WARNING."""
    from .models.core import BILLING_MODEL_ALIASES, billing_model_alias_warning, scheduled_grant_never_fires_warning
    out: list = []
    tiers = config.get("tiers") if isinstance(config, Mapping) else None
    for tier in tiers if isinstance(tiers, list) else []:
        if not isinstance(tier, Mapping):
            continue
        tier_id = str(tier.get("tier_id", ""))
        bm = tier.get("billing_model")
        if isinstance(bm, str) and bm in BILLING_MODEL_ALIASES:
            out.append(billing_model_alias_warning(tier_id, bm))
        grant = tier.get("credit_grant")
        if isinstance(grant, Mapping) and grant.get("trigger") == "scheduled_period_start":
            out.append(scheduled_grant_never_fires_warning(tier_id))
    return out


#: 0.7.3 — the default token claim both libraries read the tier from (tier_provider "jwt"), and the
#: Go library's old default, read as a fallback (tests/money_safety_golden_20261128.json "jwt_claim").
JWT_DEFAULT_CLAIM = "org_tier"
JWT_LEGACY_CLAIM = "tier"


def jwt_startup_warning(claim: str, default_tier: str) -> str:
    """The text both libraries print at startup for tier_provider "jwt"."""
    return (f'tier_provider "jwt" reads the token claim "{claim}": tokens issued by the ab0t auth service '
            f'(https://auth.service.ab0t.com) carry no tier claim, so unless your own token issuer adds '
            f'"{claim}" every customer resolves to default_tier "{default_tier}" — for ab0t-issued tokens use '
            f'"tier_provider": {{"type": "mesh"}} (the tier billing holds for the org)')


def jwt_missing_claim_warning(claim: str, default_tier: str) -> str:
    """The text both libraries print (once per process) the first time a token lacks the claim."""
    return (f'tier_provider "jwt": a token carried no "{claim}" claim — this customer resolved to '
            f'default_tier "{default_tier}" (logged once per process)')


def tier_provider_warnings(config: Mapping[str, Any], *, billing_key_present: bool,
                           billing_url: str = "https://billing.service.ab0t.com") -> list:
    """0.7.3 — what the tier source will actually do, said at startup: ``jwt`` (auth's tokens carry no
    tier claim) and ``mesh`` with no billing key (every customer gets default_tier). Pure."""
    tp = config.get("tier_provider") if isinstance(config, Mapping) else None
    tp = tp if isinstance(tp, Mapping) else {}
    kind = tp.get("type", "mesh")
    default_tier = str(tp.get("default_tier", "free"))
    if kind == "jwt":
        return [jwt_startup_warning(str(tp.get("jwt_claim_key") or JWT_DEFAULT_CLAIM), default_tier)]
    if kind in ("mesh", "billing") and not billing_key_present:
        return [f'tier_provider "mesh" has no billing key (BILLING_SERVICE_API_KEY — the key `authsetup connect '
                f'billing` prints — is not set): every tier lookup at {billing_url} fails and '
                f'every customer resolves to default_tier "{default_tier}", paying or not']
    return []


def generate_schema() -> dict:
    """The committed quota-config-schema.json content — generated from the
    same tables `validate_config` enforces, so the artifact cannot drift
    silently (the sync test regenerates and byte-compares)."""
    def _t(types: tuple) -> list:
        names = []
        for t in types:
            names.append({str: "string", bool: "boolean", int: "number",
                          float: "number"}[t])
        out = list(dict.fromkeys(names)) + ["null"]
        return out

    return {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "$id": "quota-config-schema.json",
        "title": "ab0t-quota configuration (quota-config.json)",
        "description": "DECLARED, NOT DISCOVERED: the library uses exactly what "
                       "this file (plus documented QUOTA_*/AB0T_* env vars) "
                       "declares. See docs/requirements.md.",
        "type": "object",
        "properties": {
            "service_name": {"type": ["string", "null"]},
            "engine_mode": {"enum": list(_ENGINE_MODES) + [None]},
            "offline": {"type": ["boolean", "null"]},
            "storage": {
                "type": "object",
                "properties": {k: {"type": _t(v)} for k, v in sorted(_STORAGE_KEYS.items())},
                "additionalProperties": False,
                "patternProperties": {"^[$_]": {}},
            },
            "tiers": {"type": ["array", "null"]},
            "resources": {
                "type": ["array", "null"],
                "items": {
                    "type": "object",
                    "required": ["service", "resource_key", "display_name",
                                 "counter_type"],
                    "properties": {
                        "service": {"type": "string"},
                        "resource_key": {"type": "string"},
                        "display_name": {
                            "type": "string",
                            "description": "Human-readable name shown in "
                                           "dashboards and 429 responses",
                        },
                        "description": {
                            "type": ["string", "null"],
                            "description": "Longer description for admin UIs "
                                           "and docs (never shown to end "
                                           "customers)",
                        },
                        "action_hint": {
                            "type": ["string", "null"],
                            "description": "End-customer remediation copy shown "
                                           "in 429 responses — what the user can "
                                           "do right now. Absent = the sentence "
                                           "is omitted, never invented (D-CK-1)",
                        },
                        "counter_type": {"enum": ["gauge", "rate", "accumulator"]},
                        "unit": {"type": ["string", "null"]},
                        "window_seconds": {"type": ["number", "null"]},
                        "reset_period": {
                            "enum": ["daily", "weekly", "monthly", None]},
                        "precision": {"type": ["number", "null"]},
                    },
                    "patternProperties": {"^[$_]": {}},
                },
            },
        },
        "additionalProperties": True,
    }


def write_schema(path: str) -> None:  # pragma: no cover - release tooling
    with open(path, "w") as f:
        json.dump(generate_schema(), f, indent=2, sort_keys=False)
        f.write("\n")
