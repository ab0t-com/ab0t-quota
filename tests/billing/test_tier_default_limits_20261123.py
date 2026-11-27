"""0.7.0 — a tier's declared money caps ride every tier change the library makes.

    tiers[].default_limits: {"daily_limit": n, "monthly_limit": n}   (USD, > 0; null clears)

Pinned:
  * validation: 0 (billing would read it as "no cap" = UNLIMITED), negatives, booleans, text,
    unknown keys and an empty object are refused at config load (QUOTA-CFG-006) and by the model;
  * only DECLARED keys are sent (absent key = billing leaves that limit alone; null is sent);
  * a tier WITHOUT default_limits sends exactly the 0.6.10 PUT body;
  * the router's tier-change sites pass the tier's caps (helper), and set_tier puts them in the body.
"""

import json

import httpx
import pytest
from pydantic import ValidationError

from ab0t_quota.billing.clients import BillingServiceClient
from ab0t_quota.billing.router import _tier_default_limits_kwargs
from ab0t_quota.billing_options import validate_default_limits
from ab0t_quota.config import load_tiers
from ab0t_quota.config_schema import validate_config
from ab0t_quota.errors import QuotaConfigError
from ab0t_quota.models.core import TierConfig


# ------------------------------------------------------------------ validation

def test_valid_caps_keep_only_declared_keys():
    assert validate_default_limits({"daily_limit": 5}) == {"daily_limit": "5"}
    assert validate_default_limits({"daily_limit": "2.50", "monthly_limit": 40}) == \
        {"daily_limit": "2.50", "monthly_limit": "40"}
    assert validate_default_limits({"monthly_limit": None}) == {"monthly_limit": None}


@pytest.mark.parametrize("value,needle", [
    ({"daily_limit": 0}, "UNLIMITED"),
    ({"monthly_limit": -1}, "> 0"),
    ({"daily_limit": True}, "number"),
    ({"daily_limit": "lots"}, "number"),
    ({"weekly_limit": 5}, "unknown key"),
    ({}, "empty"),
    ([5, 50], "must be an object"),
])
def test_invalid_caps_are_refused(value, needle):
    with pytest.raises(ValueError, match=needle):
        validate_default_limits(value)


def test_config_load_refuses_a_zero_cap_listing_the_tier():
    cfg = {"tiers": [{"tier_id": "free", "display_name": "Free", "limits": {},
                      "default_limits": {"daily_limit": 0}}]}
    with pytest.raises(QuotaConfigError) as ei:
        validate_config(cfg)
    assert ei.value.code == "QUOTA-CFG-006" and "tiers[0].default_limits" in str(ei.value)
    cfg["tiers"][0]["default_limits"] = {"daily_limit": 3}
    validate_config(cfg)   # control


def test_model_and_loader_carry_the_caps():
    tiers = load_tiers({"tiers": [
        {"tier_id": "free", "display_name": "Free", "limits": {},
         "default_limits": {"daily_limit": 5, "monthly_limit": 50}},
        {"tier_id": "pro", "display_name": "Pro", "limits": {}},
    ]})
    assert tiers["free"].default_limits == {"daily_limit": "5", "monthly_limit": "50"}
    assert tiers["pro"].default_limits is None
    with pytest.raises(ValidationError):
        TierConfig(tier_id="x", display_name="X", default_limits={"daily_limit": 0})


# ------------------------------------------------------------------ sent on tier changes

def test_router_helper_sends_declared_caps_only():
    tiers = load_tiers({"tiers": [
        {"tier_id": "free", "display_name": "Free", "limits": {},
         "default_limits": {"monthly_limit": 50}},
        {"tier_id": "pro", "display_name": "Pro", "limits": {},
         "default_limits": {"monthly_limit": None}},
        {"tier_id": "team", "display_name": "Team", "limits": {}},
    ]})
    assert _tier_default_limits_kwargs(tiers, "free") == {"default_limits": {"monthly_limit": "50"}}
    assert _tier_default_limits_kwargs(tiers, "pro") == {"default_limits": {"monthly_limit": None}}
    assert _tier_default_limits_kwargs(tiers, "team") == {}
    assert _tier_default_limits_kwargs(tiers, "unknown") == {}
    assert _tier_default_limits_kwargs(None, "free") == {}


def test_router_tier_change_sites_use_the_helper():
    import inspect
    from ab0t_quota.billing import router
    src = inspect.getsource(router.create_billing_router)
    assert src.count("_tier_default_limits_kwargs(tier_registry") == 2, \
        "a tier-change site in the router does not pass the tier's declared caps"


@pytest.mark.asyncio
async def test_set_tier_body_with_and_without_caps():
    bodies = []

    async def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"tier_id": "pro", "previous_tier_id": "free", "org_id": "org-1"})

    c = BillingServiceClient("http://billing.test", "k")
    c.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await c.set_tier("org-1", "pro")
    assert bodies[0] == {"tier_id": "pro", "reason": "checkout_complete"}, "absent must be the 0.6.10 body"
    await c.set_tier("org-1", "free", reason="webhook_fallback",
                     default_limits={"daily_limit": 5, "monthly_limit": None})
    assert bodies[1] == {"tier_id": "free", "reason": "webhook_fallback",
                         "default_limits": {"daily_limit": "5", "monthly_limit": None}}
    with pytest.raises(ValueError):
        await c.set_tier("org-1", "free", default_limits={"daily_limit": 0})
    assert len(bodies) == 2, "a refused cap reached billing"
    await c.close()
