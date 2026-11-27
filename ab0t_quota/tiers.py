"""The library ships NO tier catalog (0.7.0).

Tiers are your policy: which tiers exist, what each allows, what each costs. Declare them once in
your own ``quota-config.json`` (``"tiers": [...]``, see ``quota-config.example.json``) and load them
with ``load_tiers(load_config())`` — ``setup_quota`` does this for you.

Up to 0.6.10 this module exported ``DEFAULT_TIERS``, a built-in four-tier catalog whose resource keys
and feature names belonged to one particular service. Nothing in the library used it (a missing
``tiers`` array is already a startup error, QUOTA-CFG-004), but any service that imported it
explicitly got another service's limits. In 0.7.0 the name still imports, so no service crashes at
import time, but USING it in any way (``QuotaEngine(tiers=DEFAULT_TIERS)``, ``DEFAULT_TIERS["free"]``,
iterating it, ``len()``, ``bool()``) raises ``QuotaConfigError`` naming the fix. It refuses rather
than shipping a smaller "generic" catalog, because a quiet substitute would change a service's
limits without anyone noticing.

If you relied on the 0.6.10 values, export them once into your own config:
see ``migrations/v0.6.10-to-v0.7.0/CLIENT_NOTICE.md``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NoReturn

from .errors import QuotaConfigError

__all__ = ["DEFAULT_TIERS", "is_retired_tier_catalog", "refuse_retired_tier_catalog"]

_REMEDY = (
    'declare your tiers in YOUR quota-config.json ("tiers": [ {"tier_id": ..., "limits": {...}} ]) '
    "and pass tiers=load_tiers(config) (setup_quota does this). ab0t_quota.tiers.DEFAULT_TIERS was "
    "retired in 0.7.0; if you relied on its 0.6.10 values, export them into your config once — see "
    "migrations/v0.6.10-to-v0.7.0/CLIENT_NOTICE.md in the ab0t-quota repository."
)


def _refusal() -> QuotaConfigError:
    return QuotaConfigError(
        name="tier catalog", config_key="tiers", code="QUOTA-CFG-004",
        state="ab0t_quota.tiers.DEFAULT_TIERS used — retired in 0.7.0 (the library ships no tiers)",
        env_names=(),
        previously=("0.6.10 and earlier: a built-in four-tier catalog written for one particular "
                    "service, which would have been enforced as YOUR limits."),
        remedy=_REMEDY,
        docs_anchor="tiers",
    )


class _RetiredTierCatalog(Mapping):
    """Placeholder bound to the old ``DEFAULT_TIERS`` name. Importing it works; any read raises
    ``QuotaConfigError`` (QUOTA-CFG-004) with the fix. ``repr()`` is safe (logs never crash)."""

    __slots__ = ()

    def _refuse(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        raise _refusal()

    # The three abstract Mapping methods: every mixin (get/keys/items/values/__contains__)
    # goes through them, so every read path refuses.
    __getitem__ = _refuse
    __iter__ = _refuse
    __len__ = _refuse
    # Explicit so the common reads refuse even if a caller bypasses the mixins.
    get = _refuse
    keys = _refuse
    items = _refuse
    values = _refuse
    __contains__ = _refuse
    __bool__ = _refuse

    def __eq__(self, other: object) -> bool:
        return other is self

    __hash__ = object.__hash__

    def __repr__(self) -> str:
        return ("<ab0t_quota.tiers.DEFAULT_TIERS: retired in 0.7.0 — declare tiers in your "
                "quota-config.json>")


#: Retired (0.7.0). Importable; any use raises QuotaConfigError (QUOTA-CFG-004) naming the fix.
DEFAULT_TIERS: Mapping = _RetiredTierCatalog()


def is_retired_tier_catalog(obj: Any) -> bool:
    """True for the retired ``DEFAULT_TIERS`` placeholder."""
    return isinstance(obj, _RetiredTierCatalog)


def refuse_retired_tier_catalog(obj: Any) -> None:
    """Raise QuotaConfigError (QUOTA-CFG-004) if ``obj`` is the retired placeholder. The engine
    calls this at construction, so the refusal happens at startup, not at the first quota check."""
    if is_retired_tier_catalog(obj):
        raise _refusal()
