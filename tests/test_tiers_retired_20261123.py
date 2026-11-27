"""0.7.0 — the library ships no tier catalog; the old `DEFAULT_TIERS` name refuses every use.

Pinned here:
  * the name still IMPORTS (a service that imports it lazily does not crash at import time);
  * EVERY read path raises QuotaConfigError QUOTA-CFG-004 whose text names the fix (declare tiers
    in your own quota-config.json) and the client notice;
  * QuotaEngine refuses it at CONSTRUCTION (startup), not at the first check;
  * repr() is safe (a log line never crashes);
  * tiers.py carries no resource key / tier catalog of anyone's (the vocabulary census, run on
    the one file the library-wide census exempts);
  * controls: a real dict and an explicit {} are untouched — the refusal is for the placeholder only.
"""

from pathlib import Path

import fakeredis.aioredis
import pytest

from ab0t_quota.errors import QuotaConfigError

LIB_DIR = Path(__file__).resolve().parents[1] / "ab0t_quota"


def _assert_refusal(excinfo):
    err = excinfo.value
    assert isinstance(err, QuotaConfigError), type(err)
    assert err.code == "QUOTA-CFG-004"
    text = str(err)
    assert "quota-config.json" in text and "load_tiers" in text, text
    assert "migrations/v0.6.10-to-v0.7.0/CLIENT_NOTICE.md" in text, text


def test_name_still_imports_and_repr_is_safe():
    from ab0t_quota.tiers import DEFAULT_TIERS
    assert "retired in 0.7.0" in repr(DEFAULT_TIERS)


@pytest.mark.parametrize("use", [
    ("subscript", lambda t: t["free"]),
    ("get", lambda t: t.get("free")),
    ("values", lambda t: t.values()),
    ("keys", lambda t: t.keys()),
    ("items", lambda t: t.items()),
    ("iter", lambda t: list(t)),
    ("len", lambda t: len(t)),
    ("bool", lambda t: bool(t)),
    ("contains", lambda t: "free" in t),
    ("dict", lambda t: dict(t)),
    ("sorted values", lambda t: sorted(t.values(), key=lambda x: x.sort_order)),
    ("or-fallback", lambda t: {} or t or {"never": "reached"}),
], ids=lambda u: u[0] if isinstance(u, tuple) else None)
def test_every_read_refuses_with_the_fix(use):
    from ab0t_quota.tiers import DEFAULT_TIERS
    _, fn = use
    with pytest.raises(QuotaConfigError) as ei:
        fn(DEFAULT_TIERS)
    _assert_refusal(ei)


def test_engine_refuses_the_placeholder_at_construction():
    from ab0t_quota.engine import QuotaEngine
    from ab0t_quota.providers import StaticTierProvider
    from ab0t_quota.registry import ResourceRegistry
    from ab0t_quota.tiers import DEFAULT_TIERS

    r = fakeredis.aioredis.FakeRedis()
    with pytest.raises(QuotaConfigError) as ei:
        QuotaEngine(redis=r, tier_provider=StaticTierProvider({}), registry=ResourceRegistry(),
                    tiers=DEFAULT_TIERS)
    _assert_refusal(ei)


def test_control_real_catalogs_are_untouched():
    """The refusal must be for the placeholder ONLY — a declared catalog (even empty) constructs."""
    from ab0t_quota.engine import QuotaEngine
    from ab0t_quota.models.core import TierConfig, TierLimits
    from ab0t_quota.providers import StaticTierProvider
    from ab0t_quota.registry import ResourceRegistry
    from ab0t_quota.tiers import is_retired_tier_catalog, refuse_retired_tier_catalog

    r = fakeredis.aioredis.FakeRedis()
    declared = {"basic": TierConfig(tier_id="basic", display_name="Basic",
                                    limits={"widgets.concurrent": TierLimits(limit=2)})}
    for catalog in (declared, {}):
        assert is_retired_tier_catalog(catalog) is False
        refuse_retired_tier_catalog(catalog)  # no raise
        engine = QuotaEngine(redis=r, tier_provider=StaticTierProvider({}),
                             registry=ResourceRegistry(), tiers=catalog)
        assert engine._tiers is catalog


def test_control_the_detector_is_not_vacuous():
    from ab0t_quota.tiers import DEFAULT_TIERS, is_retired_tier_catalog, refuse_retired_tier_catalog
    assert is_retired_tier_catalog(DEFAULT_TIERS) is True
    with pytest.raises(QuotaConfigError):
        refuse_retired_tier_catalog(DEFAULT_TIERS)


def test_tiers_module_carries_no_consumer_vocabulary():
    """tiers.py is exempt from the library-wide identifier census (it used to hold the catalog).
    Run the census on it directly: no resource key, service name or tier-catalog index remains."""
    from tests.test_declared_not_discovered_20260721 import consumer_identifier_violations
    src = (LIB_DIR / "tiers.py").read_text()
    assert consumer_identifier_violations(src, "tiers.py") == []
    # Control: the same census on the archived 0.6.10 literal shape is red (it is not vacuous).
    planted = 'X = {"free": {"sandbox.concurrent": 1}}\n'
    assert consumer_identifier_violations(planted, "tiers.py") != []
