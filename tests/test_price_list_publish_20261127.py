"""0.7.1 — the library publishes the service's price list (pricing.products) to billing at startup.

Pinned (each with a CONTROL showing the assertion can fail):
  * the canonical table + version match the shared vectors (tests/price_list_golden_20261127.json, the
    same file the Go library reads) — the same prices written differently give the same version;
  * a price list that breaks the price rules is never published (every invalid vector refused);
  * one PUT /billing/price-list/{service} with the billing key, canonical bytes on the wire;
  * a billing outage never blocks startup and is retried with capped backoff until acknowledged;
    404 (no route yet) and other refusals are NOT retried; the outcome is in the capability snapshot;
  * setup_quota starts it only in paid mode, online, with a service name, a billing key, declared
    products and no `billing_integration.price_list: false`.

RED before 0.7.1: the module ab0t_quota.price_list does not exist (every test errors at import).
Run: .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_price_list_publish_20261127.py
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from ab0t_quota import price_list as pl
from ab0t_quota import setup as setup_mod

GOLDEN = json.loads((Path(__file__).parent / "price_list_golden_20261127.json").read_text())


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- shared vectors
@pytest.mark.parametrize("case", GOLDEN["valid"], ids=[c["name"] for c in GOLDEN["valid"]])
def test_canonical_table_and_version_match_the_shared_vectors(case):
    canonical = pl.canonical_products(case["pricing"]["products"])
    assert pl.canonical_json(canonical) == case["canonical"]
    assert pl.price_list_version(canonical) == case["version"]
    body = pl.build_price_list(case["service_name"], case["pricing"]["products"], published_by="ab0t-quota/test")
    assert body["schema"] == GOLDEN["schema"] == pl.PRICE_LIST_SCHEMA
    assert body["service_name"] == case["service_name"] and body["version"] == case["version"]
    assert body["products"] == canonical


def test_CONTROL_a_changed_price_changes_the_version():
    case = GOLDEN["valid"][0]
    products = json.loads(json.dumps(case["pricing"]["products"]))
    products["render_job"]["variants"]["gpu"]["price_per_hour"] = "3.000001"
    assert pl.price_list_version(pl.canonical_products(products)) != case["version"]


@pytest.mark.parametrize("case", GOLDEN["invalid"], ids=[c["name"] for c in GOLDEN["invalid"]])
def test_a_price_list_that_breaks_the_rules_is_never_built(case):
    with pytest.raises(pl.PriceListError):
        pl.build_price_list("acme-render", case["pricing"]["products"], published_by="x")


def _variants(n):
    return {"render_job": {"variants": {f"v{i}": {"price_per_hour": "1", "allocation_price": "0"} for i in range(n)}}}


def test_more_variants_than_billing_accepts_is_never_built():
    assert GOLDEN["max_variants"] == pl.MAX_VARIANTS
    pl.build_price_list("acme-render", _variants(pl.MAX_VARIANTS), published_by="x")  # CONTROL: the limit itself builds
    with pytest.raises(pl.PriceListError, match="at most"):
        pl.build_price_list("acme-render", _variants(pl.MAX_VARIANTS + 1), published_by="x")


@pytest.mark.parametrize("row", GOLDEN["http_outcomes"], ids=[str(r["status"]) for r in GOLDEN["http_outcomes"]])
def test_http_outcomes_match_the_shared_vectors(row):
    assert pl.classify_status(row["status"]) == row["outcome"]


def test_money_travels_as_strings_never_numbers():
    body = pl.build_price_list("acme-render", GOLDEN["valid"][2]["pricing"]["products"], published_by="x")
    for product in body["products"].values():
        for v in product["variants"].values():
            assert isinstance(v["price_per_hour"], str) and isinstance(v["allocation_price"], str)


# ---------------------------------------------------------------- the PUT
class FakeBilling:
    """An httpx client double: answers from a script; an Exception item is raised (billing down)."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.requests = []

    async def put(self, url, content=None, headers=None):
        self.requests.append({"url": url, "content": content, "headers": dict(headers or {})})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer, json={"status": "stored"})


def _body():
    return pl.build_price_list("acme-render", GOLDEN["valid"][0]["pricing"]["products"], published_by="ab0t-quota/t")


class Sleeps:
    def __init__(self):
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)


def test_one_put_with_the_billing_key_and_canonical_bytes():
    billing, caps = FakeBilling([200]), {}
    out = run(pl.run_price_list_publisher(_body(), billing_url="http://billing.test/", api_key="ab0t_sk_k",
                                          caps=caps, client=billing, sleep=Sleeps()))
    assert out == pl.OUTCOME_PUBLISHED
    (req,) = billing.requests
    assert req["url"] == "http://billing.test/billing/price-list/acme-render"
    assert req["headers"]["X-API-Key"] == "ab0t_sk_k" and req["headers"]["X-Service-Name"] == "acme-render"
    sent = json.loads(req["content"])
    assert sent["version"] == GOLDEN["valid"][0]["version"] and sent["published_by"] == "ab0t-quota/t"
    assert req["content"] == pl.canonical_json(_body()).encode("utf-8")
    assert caps["price_list"] == f"published({GOLDEN['valid'][0]['version']})"
    assert caps["price_list_publish_attempts"] == 1


def test_billing_down_is_retried_with_backoff_until_acknowledged():
    billing, caps, sleeps = FakeBilling([503, httpx.ConnectError("refused"), 502, 200]), {}, Sleeps()
    out = run(pl.run_price_list_publisher(_body(), billing_url="http://b", api_key="k", caps=caps,
                                          client=billing, sleep=sleeps))
    assert out == pl.OUTCOME_PUBLISHED and len(billing.requests) == 4
    assert sleeps.calls == [30, 60, 120]
    assert caps["price_list"].endswith("after 3 retries)") and caps["price_list_publish_failures"] == 3


def test_backoff_is_capped():
    answers = [500] * 7 + [200]
    sleeps = Sleeps()
    run(pl.run_price_list_publisher(_body(), billing_url="http://b", api_key="k", caps={},
                                    client=FakeBilling(answers), sleep=sleeps))
    assert sleeps.calls == [30, 60, 120, 300, 300, 300, 300]
    assert max(sleeps.calls) <= pl.RETRY_MAX_INTERVAL_SECONDS


# 0.7.3: a 403 is no longer "never retried" — it is retried rarely (every 6 h, capped) with a state
# that says what it means; its contract lives in tests/test_never_astray_20261128.py. 401 keeps the
# old "refused, not retried" rule in its place here.
@pytest.mark.parametrize("status,outcome,cap", [(404, pl.OUTCOME_UNSUPPORTED, "unsupported"),
                                                (401, pl.OUTCOME_REFUSED, "refused(401)"),
                                                (422, pl.OUTCOME_REFUSED, "refused(422)")])
def test_404_and_refusals_are_not_retried(status, outcome, cap):
    billing, caps, sleeps = FakeBilling([status, 200]), {}, Sleeps()
    assert run(pl.run_price_list_publisher(_body(), billing_url="http://b", api_key="k", caps=caps,
                                           client=billing, sleep=sleeps)) == outcome
    assert len(billing.requests) == 1 and sleeps.calls == []
    assert caps["price_list"].startswith(cap)


def test_CONTROL_a_retryable_answer_does_retry():
    billing = FakeBilling([503, 200])
    run(pl.run_price_list_publisher(_body(), billing_url="http://b", api_key="k", caps={}, client=billing,
                                    sleep=Sleeps()))
    assert len(billing.requests) == 2


# ---------------------------------------------------------------- setup_quota wiring
CONFIG = {"service_name": "acme-render", "pricing": GOLDEN["valid"][0]["pricing"]}


@pytest.fixture
def billing_key(monkeypatch):
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "ab0t_sk_test_billing")


@pytest.mark.parametrize("config,kw,reason", [
    ({"service_name": "acme-render"}, {}, "off(no pricing.products declared)"),
    ({**CONFIG, "billing_integration": {"price_list": False}}, {}, "off(config billing_integration.price_list=false)"),
    (CONFIG, {"enable_paid": False}, "off(paid mode disabled)"),
    (CONFIG, {"offline": True}, "off(offline)"),
])
def test_setup_does_not_publish_when_it_should_not(billing_key, config, kw, reason):
    caps = {}
    args = dict(enable_paid=True, offline=False)
    args.update(kw)
    assert setup_mod._start_price_list_publish(config, "acme-render", caps, **args) is None
    assert caps["price_list"] == reason


def test_setup_without_a_billing_key_does_not_publish(monkeypatch):
    for name in ("BILLING_SERVICE_API_KEY", "AB0T_MESH_BILLING_API_KEY", "AB0T_MESH_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    caps = {}
    assert setup_mod._start_price_list_publish(CONFIG, "acme-render", caps, enable_paid=True, offline=False) is None
    assert caps["price_list"] == "off(no billing key)"


def test_setup_refuses_to_publish_invalid_prices_and_says_so(billing_key):
    bad = {"pricing": GOLDEN["invalid"][1]["pricing"]}
    caps = {}
    assert setup_mod._start_price_list_publish(bad, "acme-render", caps, enable_paid=True, offline=False) is None
    assert caps["price_list"].startswith("not_published")


def test_startup_never_waits_for_billing(billing_key, monkeypatch):
    """The publisher runs in a background task: a billing that never answers cannot hold startup."""
    calls = []

    async def hangs_forever(body, **kw):
        calls.append(body["version"])
        await asyncio.Event().wait()

    monkeypatch.setattr(pl, "publish_price_list", hangs_forever)

    async def scenario():
        caps = {}
        task = setup_mod._start_price_list_publish(CONFIG, "acme-render", caps, enable_paid=True, offline=False)
        assert isinstance(task, asyncio.Task), "returned at once with a background task"
        assert caps["price_list"].startswith("publishing(sha256:")
        await asyncio.sleep(0)  # let it reach billing
        assert calls == [GOLDEN["valid"][0]["version"]]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())


def test_lifespan_cancels_the_publisher_on_shutdown():
    src = Path(setup_mod.__file__).read_text()
    assert "price_list_task = _start_price_list_publish(" in src
    i = src.index("if price_list_task is not None:")
    assert "price_list_task.cancel()" in src[i:i + 200]


# ---------------------------------------------------------------- the event → price key billing reads
def test_meter_puts_the_service_into_every_events_price_key():
    """Billing reads (metadata.service, product, variant) from the reserve and from every lifecycle
    event (the SNS path has no service header). Same key as the Go meter."""
    from datetime import datetime, timezone
    from ab0t_quota.billing.meter import ResourceMeter
    from ab0t_quota.billing.testing import FakeBilling

    async def scenario(service_name):
        fake = FakeBilling({"org-1": "5"}, service_name=service_name)
        meter = ResourceMeter(billing=fake, emitter=fake, heartbeat_interval_seconds=0.01,
                              pricing=GOLDEN["valid"][0]["pricing"])
        run = await meter.reserve(org_id="org-1", user_id="u", resource_id="job-1", product="render_job", variant="gpu")
        await run.started(started_at=datetime(2026, 11, 27, 6, 0, tzinfo=timezone.utc))
        meta, ev = dict(run.metadata), fake.events("started")[0]["metadata"]
        await run.stop()
        return meta, ev

    meta, ev = run(scenario("acme-render"))
    assert meta == {"product": "render_job", "variant": "gpu", "service": "acme-render"} == ev
    meta, _ = run(scenario(None))   # CONTROL: the "default" tool id claims no service
    assert "service" not in meta
