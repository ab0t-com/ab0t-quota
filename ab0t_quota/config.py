"""
Quota configuration — loads tier definitions and resource registry from a
config file or environment, with hardcoded defaults as fallback.

Config file location (checked in order):
  1. QUOTA_CONFIG_PATH env var
  2. ./quota-config.json (cwd)
  3. /etc/ab0t/quota-config.json
  4. Built-in defaults from tiers.py

The config file is the operator-facing interface. Changing tiers, limits,
features, and resource definitions should NOT require a code deploy.
"""

from __future__ import annotations

import json
import os
import re
import logging
from pathlib import Path
from typing import Optional

from .errors import QuotaConfigError
from .models.core import (
    TierConfig, TierLimits, ResourceDef, CounterType, ResetPeriod, EnforcementConfig,
)

logger = logging.getLogger("ab0t_quota.config")

CONFIG_SEARCH_PATHS = [
    "quota-config.json",
    "/etc/ab0t/quota-config.json",
]

# ---------------------------------------------------------------------------
# Env-var interpolation in config strings
# ---------------------------------------------------------------------------
# The lib supports ${VAR} and ${VAR:-default} substitution in config string
# values so per-environment values (table name, redis URL, mesh URL, etc.)
# can live in env vars without forking the config JSON per environment.
#
# IMPORTANT — namespaced. This is a shared, public client library: consumers
# drop it into their own services with their own env. Generic ${VAR}
# expansion against the entire OS environment would be a dark pattern —
# a typo like ${USER} or ${PATH} could leak unrelated OS values into the
# resolved config, and a malicious or buggy config string could try to
# read consumer secrets (${DATABASE_URL}, ${API_KEY}). Both are bad.
#
# Therefore: ONLY env vars whose names start with the QUOTA_ prefix are
# eligible for substitution. References to any other env var fall through
# to the inline default (or empty string) and emit a one-line warning so
# the consumer sees clearly that their reference was rejected.
#
# If a consumer needs to thread a non-QUOTA_ env var (e.g. AWS_REGION)
# into the config, they should re-export it under the QUOTA_ namespace
# in their .env file (e.g. `QUOTA_REGION=$AWS_REGION`) and reference
# ${QUOTA_REGION:-us-east-1} in quota-config.json.
_QUOTA_ENV_NAMESPACE = "QUOTA_"
_ENV_PATTERN = re.compile(r'\$\{([A-Z_][A-Z0-9_]*)(?::-([^}]*))?\}')


def _interpolate_env(value):
    """Replace ${QUOTA_VAR} / ${QUOTA_VAR:-default} in strings; recurse
    into dicts/lists. Non-string leaves pass through unchanged.

    Namespaced — only env vars whose names start with `QUOTA_` are read.
    Any reference outside that namespace is logged as a warning and
    resolved to the inline default (or empty string if no default given).
    See module docstring for rationale.

    Empty env values are treated as 'unset' (matches shell ${VAR:-default}
    semantics) so the default kicks in.
    """
    if isinstance(value, str):
        def sub(m):
            var, default = m.group(1), m.group(2) or ""
            if not var.startswith(_QUOTA_ENV_NAMESPACE):
                logger.warning(
                    "quota-config references env var ${%s} outside the %s* "
                    "namespace; ignoring and using default=%r. To inject a "
                    "non-QUOTA_ value, re-export it as QUOTA_%s in your env.",
                    var, _QUOTA_ENV_NAMESPACE, default, var,
                )
                return default
            return os.environ.get(var) or default
        return _ENV_PATTERN.sub(sub, value)
    if isinstance(value, dict):
        return {k: _interpolate_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_interpolate_env(v) for v in value]
    return value


def _parse_config_file(p: Path) -> dict:
    logger.info("Loading quota config from %s", p)
    try:
        parsed = _interpolate_env(json.loads(p.read_text()))
        # T-19: the document's SHAPE is validated before any I/O — an unknown
        # or mistyped storage key is a config error, never a silent no-op.
        from .config_schema import validate_config
        validate_config(parsed)
        return parsed
    except json.JSONDecodeError as e:
        # Malformed was already fatal (uncaught JSONDecodeError); it keeps the
        # §5 error shape now instead of a bare parser traceback.
        raise QuotaConfigError(
            name="quota config file", config_key="(document)", code="QUOTA-CFG-003",
            state=f"{p}: malformed JSON ({e})", env_names=("QUOTA_CONFIG_PATH",),
            remedy=f"fix the JSON syntax in {p} (line {e.lineno}, column {e.colno}).",
            docs_anchor="config",
        ) from e


def load_config(path: Optional[str] = None) -> dict:
    """Load quota config from file. Returns raw dict with QUOTA_* env-var
    references expanded (see _interpolate_env for the namespace contract).

    DECLARED, NOT DISCOVERED (pack 20260721, T-3): a missing config file is a
    typed config error — never a silent `{}` that boots on invented defaults."""
    search = path or os.getenv("QUOTA_CONFIG_PATH")
    if search:
        p = Path(search)
        if p.exists():
            return _parse_config_file(p)
        raise QuotaConfigError(
            name="quota config file", config_key="(document)", code="QUOTA-CFG-002",
            state=f"file missing at {p}", env_names=("QUOTA_CONFIG_PATH",),
            previously=("versions before 0.7 booted with an empty config and a "
                        "built-in tier catalog. This version will not invent policy."),
            remedy=("create quota-config.json at that path, or point "
                    "QUOTA_CONFIG_PATH at the real file."),
            docs_anchor="config",
        )

    for candidate in CONFIG_SEARCH_PATHS:
        p = Path(candidate)
        if p.exists():
            return _parse_config_file(p)

    raise QuotaConfigError(
        name="quota config file", config_key="(document)", code="QUOTA-CFG-002",
        state=f"no file found (searched: {', '.join(CONFIG_SEARCH_PATHS)})",
        env_names=("QUOTA_CONFIG_PATH",),
        previously=("versions before 0.7 booted with an empty config and a "
                    "built-in tier catalog. This version will not invent policy."),
        remedy=("write a quota-config.json (see quota-config.example.json) in the "
                "working directory, or set QUOTA_CONFIG_PATH."),
        docs_anchor="config",
    )


def load_tiers(config: Optional[dict] = None) -> dict[str, TierConfig]:
    """Load tier definitions from config. The catalog is POLICY: it is never
    invented (T-3/ENV-03). An explicit empty list is honoured as declared."""
    if config is None or "tiers" not in config or config["tiers"] is None:
        raise QuotaConfigError(
            name="tier catalog", config_key="tiers", code="QUOTA-CFG-004",
            state="quota-config: declared null" if (config or {}).get("tiers", "x") is None
                  else "quota-config: key absent",
            env_names=(),
            remedy=('add a "tiers" array to quota-config.json (see '
                    'quota-config.example.json). The library ships no tier catalog.'),
            docs_anchor="tiers",
        )

    tiers = {}
    for tier_data in config["tiers"]:
        limits = {}
        for key, limit_data in tier_data.get("limits", {}).items():
            if isinstance(limit_data, (int, float)):
                limits[key] = TierLimits(limit=limit_data)
            elif limit_data is None:
                limits[key] = TierLimits(limit=None)
            elif isinstance(limit_data, dict):
                limits[key] = TierLimits(**limit_data)

        # Billing-relationship fields (billing_model, price, credit_grant,
        # initial_credit) are passed through to TierConfig. Pydantic validators
        # on the model handle:
        #   - default billing_model=capacity_only when unset
        #   - synthesizing a CreditGrant from legacy initial_credit (back-compat)
        #   - cross-field validation (e.g. subscription_with_credits requires price)
        # See models/core.py::TierConfig::_validate_billing_config.
        # Ticket: 20260516_auto_credit_invoice_paid_wiring (T0a)
        tier_kwargs = {
            "tier_id": tier_data["tier_id"],
            "display_name": tier_data.get("display_name", tier_data["tier_id"].title()),
            "description": tier_data.get("description"),
            "sort_order": tier_data.get("sort_order", 0),
            "limits": limits,
            "features": set(tier_data.get("features", [])),
            "upgrade_url": tier_data.get("upgrade_url"),
            "default_per_user_fraction": tier_data.get("default_per_user_fraction"),
        }
        # Pass billing fields through only if declared in the config; lets
        # Pydantic apply its own defaults (capacity_only / None) otherwise.
        # `default_limits` (0.7.0): the tier's money caps, sent to billing on tier changes.
        for billing_field in ("billing_model", "price", "credit_grant", "initial_credit",
                              "default_limits"):
            if billing_field in tier_data:
                tier_kwargs[billing_field] = tier_data[billing_field]

        tiers[tier_data["tier_id"]] = TierConfig(**tier_kwargs)

    logger.info("Loaded %d tiers from config", len(tiers))
    return tiers


def load_resources(config: Optional[dict] = None) -> list[ResourceDef]:
    """Load resource definitions from config."""
    if not config or "resources" not in config:
        return []

    resources = []
    for r in config["resources"]:
        resources.append(ResourceDef(
            service=r["service"],
            resource_key=r["resource_key"],
            display_name=r["display_name"],
            description=r.get("description"),
            action_hint=r.get("action_hint"),  # D-CK-1: end-customer 429 copy
            counter_type=CounterType(r["counter_type"]),
            unit=r.get("unit", "units"),
            window_seconds=r.get("window_seconds"),
            reset_period=ResetPeriod(r["reset_period"]) if r.get("reset_period") else None,
            precision=r.get("precision", 0),
        ))

    logger.info("Loaded %d resource definitions from config", len(resources))
    return resources


def load_resource_bundles(config: Optional[dict] = None) -> dict[str, list[str]]:
    """Load resource-bundle definitions from config.

    Bundles are a generic, consumer-defined naming layer over resource_keys.
    Each entry maps a name (whatever the consumer chooses) to the list of
    resource_keys consumed when one of those things is created. The library
    has no opinion on what bundles represent — they're whatever the consumer
    wants to dispatch by:

      "resource_bundles": {
        "my_thing":            ["my.concurrent_things"],
        "my_premium_thing":    ["my.concurrent_things", "my.premium_slots"]
      }

    Returns {} when no bundles are declared.
    """
    if not config or "resource_bundles" not in config:
        return {}

    raw = config["resource_bundles"] or {}
    if not isinstance(raw, dict):
        logger.warning("resource_bundles must be an object, got %s — ignoring", type(raw).__name__)
        return {}

    bundles: dict[str, list[str]] = {}
    for name, keys in raw.items():
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            logger.warning("resource_bundles.%s must be a list of strings — skipping", name)
            continue
        # D-45 / D-41: a bundle naming the same resource twice would over-spend it in
        # one acquire (counter past its limit; ledger records one unit). A bundle is a
        # SET of resources; a duplicate is a config error the code cannot honour, so it
        # is REJECTED at load, not silently interpreted. (Runtime dedup in the engine's
        # _gauge_specs is the belt-and-braces for a hand-built bundle.)
        if len(set(keys)) != len(keys):
            raise ValueError(
                f"resource_bundles.{name} lists a duplicate resource_key; a bundle "
                f"must name each resource at most once (D-45)")
        bundles[name] = list(keys)

    logger.info("Loaded %d resource bundles from config", len(bundles))
    return bundles


def load_enforcement(config: Optional[dict] = None) -> EnforcementConfig:
    """Load the enforcement block from config into an EnforcementConfig.

    Mirrors the Go runtime's `Cfg.Enforcement`. Unknown keys are ignored;
    missing keys take their documented defaults (enabled=True, shadow_mode=False,
    global_kill_switch=False, unknown_bundle='deny', allow_unknown_tier=False). This
    is the seam that carries the documented knobs from `quota-config.json` into the
    engine (previously they were read and only logged — QP-01). 0.7.0 adds
    `allow_unknown_tier` (the Go runtime's opt-out of the same name).
    """
    raw = (config or {}).get("enforcement", {}) or {}
    if not isinstance(raw, dict):
        logger.warning("enforcement must be an object, got %s — using defaults", type(raw).__name__)
        raw = {}
    allowed = {"enabled", "shadow_mode", "global_kill_switch", "unknown_bundle", "allow_unknown_tier"}
    filtered = {k: v for k, v in raw.items() if k in allowed}
    try:
        return EnforcementConfig(**filtered)
    except Exception as e:  # pragma: no cover - defensive: bad config never crashes startup
        logger.warning("invalid enforcement config (%s) — using defaults", e)
        return EnforcementConfig()
