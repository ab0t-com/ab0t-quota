"""0.7.0 — a client declares, once per product, which of billing's buckets may pay.

    pricing.products.<product>.funding_sources: ["balance" | "subscription_credit" | "credit_balance", ...]

Pinned:
  * validation (unknown value, duplicate, empty list, a bare string) refuses at config load
    (QUOTA-CFG-006), at ResourceMeter construction, in BudgetChecker and before any request;
  * ResourceMeter / BudgetChecker send it automatically for that product; explicit +
    declared is refused (declare once);
  * ABSENT = the exact 0.6.10 request (no key in the body, no extra kwarg to a billing double);
  * the real client puts it in the reserve body and reads billing's echo into ReserveResult.
"""

import json

import httpx
import pytest

from ab0t_quota.billing.budget import BudgetChecker
from ab0t_quota.billing.clients import BillingServiceClient, ReserveOutcome
from ab0t_quota.billing_options import FUNDING_SOURCES, validate_funding_sources
from ab0t_quota.billing.meter import MeterConfigError, ResourceMeter, strict_price_book
from ab0t_quota.billing.testing import FakeBilling
from ab0t_quota.errors import QuotaConfigError


def _pricing(funding=None):
    product = {"variants": {"std": {"price_per_hour": "0.50", "allocation_price": "0", "default": True}}}
    if funding is not None:
        product["funding_sources"] = funding
    return {"products": {"job": product,
                         "other": {"variants": {"std": {"price_per_hour": "1", "allocation_price": "0"}}}}}


# ------------------------------------------------------------------ validation

def test_bucket_names_are_billings_own():
    assert FUNDING_SOURCES == ("balance", "subscription_credit", "credit_balance")


@pytest.mark.parametrize("value", [["balance"], ["credit_balance", "balance"], list(FUNDING_SOURCES)])
def test_valid_lists(value):
    assert validate_funding_sources(value) == list(value)


@pytest.mark.parametrize("value,needle", [
    (["promo"], "promo"),
    (["balance", "balance"], "twice"),
    ([], "empty"),
    ("balance", "must be a list"),
    (None, "must be a list"),
])
def test_invalid_lists_are_refused(value, needle):
    with pytest.raises(ValueError, match=needle):
        validate_funding_sources(value, where="x")


def test_config_load_refuses_a_bad_declaration(tmp_path, monkeypatch):
    from ab0t_quota.config_schema import validate_config
    with pytest.raises(QuotaConfigError) as ei:
        validate_config({"pricing": _pricing(["balance", "promo"])})
    assert ei.value.code == "QUOTA-CFG-006"
    assert "pricing.products.job.funding_sources" in str(ei.value)
    validate_config({"pricing": _pricing(["balance"])})     # control: valid passes
    validate_config({"pricing": _pricing()})                # control: absent passes


def test_price_book_refuses_a_bad_declaration_at_construction():
    with pytest.raises(MeterConfigError, match="job.funding_sources"):
        strict_price_book(_pricing([]))
    book = strict_price_book(_pricing(["subscription_credit"]))
    assert book.funding_sources("job") == ["subscription_credit"]
    assert book.funding_sources("other") is None


# ------------------------------------------------------------------ the meter sends it

@pytest.mark.asyncio
async def test_meter_sends_the_declared_list_for_that_product_only():
    fake = FakeBilling({"org-1": "10"})
    meter = ResourceMeter(billing=fake, emitter=fake, pricing=_pricing(["balance", "subscription_credit"]))
    run = await meter.reserve(org_id="org-1", user_id="u", resource_id="r1", product="job")
    assert fake.reserve_calls[0]["funding_sources"] == ["balance", "subscription_credit"]
    assert fake.reservation(run.reservation_id).funding_sources == ["balance", "subscription_credit"]
    await meter.reserve(org_id="org-1", user_id="u", resource_id="r2", product="other")
    assert "funding_sources" not in fake.reserve_calls[1], "absent must be the 0.6.10 call"


@pytest.mark.asyncio
async def test_meter_explicit_list_without_a_product_and_never_both():
    fake = FakeBilling({"org-1": "10"})
    meter = ResourceMeter(billing=fake, emitter=fake, pricing=_pricing(["balance"]))
    await meter.reserve(org_id="org-1", user_id="u", resource_id="r1", resource_type="job",
                        hourly_rate="1", funding_sources=["credit_balance"])
    assert fake.reserve_calls[0]["funding_sources"] == ["credit_balance"]
    with pytest.raises(MeterConfigError, match="declare it once"):
        await meter.reserve(org_id="org-1", user_id="u", resource_id="r2", product="job",
                            funding_sources=["balance"])
    with pytest.raises(MeterConfigError, match="promo"):
        await meter.reserve(org_id="org-1", user_id="u", resource_id="r3", resource_type="job",
                            hourly_rate="1", funding_sources=["promo"])
    assert len(fake.reserve_calls) == 1, "a refused request reached billing"


@pytest.mark.asyncio
async def test_meter_without_a_declaration_calls_a_0_6_10_double_unchanged():
    """A client's own billing double written for 0.6.10 (no funding_sources parameter) keeps working."""
    class OldDouble(FakeBilling):
        async def reserve_funds_result(self, org_id, user_id, estimated_cost, *, tool_id="default",
                                       session_id="", operation_type="api_call", metadata=None,
                                       request_id=None):
            return await FakeBilling.reserve_funds_result(
                self, org_id, user_id, estimated_cost, tool_id=tool_id, session_id=session_id,
                operation_type=operation_type, metadata=metadata, request_id=request_id)
    fake = OldDouble({"org-1": "10"})
    meter = ResourceMeter(billing=fake, emitter=fake, pricing=_pricing())
    run = await meter.reserve(org_id="org-1", user_id="u", resource_id="r1", product="job")
    assert run.reservation_id


# ------------------------------------------------------------------ BudgetChecker sends it

class _RecordingBilling:
    def __init__(self):
        self.calls = []

    async def reserve_funds(self, **kw):
        self.calls.append(kw)
        return "res-1"


@pytest.mark.asyncio
async def test_budget_checker_sends_the_declared_list_per_product_key():
    billing = _RecordingBilling()
    checker = BudgetChecker(billing, _pricing(["balance"]))
    assert checker.funding_sources("job") == ["balance"]
    assert checker.funding_sources("job:std") == ["balance"]
    assert checker.funding_sources("other") is None
    await checker.pre_launch_check("org-1", "u", "job:std")
    assert billing.calls[0]["funding_sources"] == ["balance"]
    await checker.pre_launch_check("org-1", "u", "other")
    assert "funding_sources" not in billing.calls[1], "absent must be the 0.6.10 call"
    # costs are unchanged by the new option
    assert set(checker.get_costs("job")) == {"hourly_rate", "allocation_fee"}


def test_budget_checker_refuses_a_bad_declaration():
    with pytest.raises(ValueError, match="pricing.products.job.funding_sources"):
        BudgetChecker(_RecordingBilling(), _pricing(["cash"]))


# ------------------------------------------------------------------ the real client

def _client(handler):
    c = BillingServiceClient("http://billing.test", "k")
    c.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return c


@pytest.mark.asyncio
async def test_real_client_body_with_and_without_the_option():
    bodies = []

    async def handler(request):
        bodies.append(json.loads(request.content))
        echo = bodies[-1].get("funding_sources")
        out = {"reservation_id": f"res-{len(bodies)}", "reserved_amount": "1.00"}
        if echo:
            out["funding_sources"] = echo
        return httpx.Response(200, json=out)

    c = _client(handler)
    r0 = await c.reserve_funds_result("org-1", "u", "1.00", request_id="a")
    assert "funding_sources" not in bodies[0], "absent must be the 0.6.10 body"
    assert r0.funding_sources is None
    r1 = await c.reserve_funds_result("org-1", "u", "1.00", request_id="b",
                                      funding_sources=["balance"])
    assert bodies[1]["funding_sources"] == ["balance"]
    assert r1.outcome is ReserveOutcome.RESERVED and r1.funding_sources == ("balance",)
    assert await c.reserve_funds("org-1", "u", "1.00", funding_sources=["credit_balance"]) == "res-3"
    assert bodies[2]["funding_sources"] == ["credit_balance"]
    await c.close()


@pytest.mark.asyncio
async def test_real_client_refuses_before_any_network():
    calls = []

    async def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"reservation_id": "x"})

    c = _client(handler)
    with pytest.raises(ValueError):
        await c.reserve_funds_result("org-1", "u", "1.00", funding_sources=["promo"])
    with pytest.raises(ValueError):
        await c.reserve_funds("org-1", "u", "1.00", funding_sources=[])
    assert calls == []
    await c.close()
