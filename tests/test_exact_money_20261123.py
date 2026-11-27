"""Money is never a binary float (0.7.0).

THE GAP. Money parameters were typed ``float`` (top-up, promotional credit, credit grant, the
signup grant body, the subscription-invoice grant), the lifecycle cost recorder computed
``float(hours * rate + alloc)`` from float seconds, and request bodies sent amounts as JSON
numbers — so a client-side ``0.1 + 0.2`` reached billing as ``0.30000000000000004``.

THE CONTRACT pinned here:
  * ``tests/money_golden_20261123.json`` — the SAME file the Go library tests (E7): parse (exact,
    <= 6 decimal places, range), add / sub, micro-units, cost = rate x time / 3600 ROUND_UP (away
    from zero — the billing service's rule), heartbeat accumulation (derive, don't accumulate);
  * a float still works but emits ONE DeprecationWarning per process and is converted via str();
  * no request body the library builds carries a JSON number for money (asserted on the bytes);
  * pricing with more than 6 decimal places is refused at load (config, meter, BudgetChecker);
  * the meter's hold estimate rounds ROUND_UP; the lifecycle cost recorder is exact;
  * controls show HALF_EVEN and HALF_UP give a different answer on golden rows, so a wrong mode fails;
  * every assertion has a control that would fail on the old behaviour.
"""

from __future__ import annotations

import json
import warnings
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_UP, Decimal, localcontext
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from ab0t_quota import money
from ab0t_quota.money import (
    MoneyError,
    cost_for,
    format_money,
    money_from_micros,
    money_text,
    money_to_micros,
    parse_money,
    round_money,
    to_money,
)

GOLDEN = json.loads((Path(__file__).parent / "money_golden_20261123.json").read_text())


# ----------------------------------------------------------------------------- helpers
def _float_tokens(raw: bytes) -> list:
    """Every JSON number token with a fraction/exponent in a request body (a float on the wire)."""
    seen: list = []
    json.loads(raw, parse_float=lambda s: seen.append(s) or 0)
    return seen


def _money_fields_are_strings(body: dict, keys) -> None:
    for k in keys:
        assert isinstance(body[k], str), f"{k} went on the wire as {type(body[k]).__name__}: {body[k]!r}"


def _decimal_cost(rate: str, seconds: str, rounding) -> Decimal:
    """A ``decimal`` reference for rate x seconds / 3600 (multiply THEN divide) quantized with
    ``rounding`` — independent of the library's integer implementation. ROUND_UP is billing's
    rule; HALF_EVEN / HALF_UP are NOT-chosen modes, used only as controls."""
    with localcontext() as ctx:
        ctx.prec = 80
        raw = Decimal(rate) * Decimal(seconds) / Decimal(3600)
        return raw.quantize(Decimal("0.000001"), rounding=rounding)


def _half_up_cost(rate: str, seconds: str) -> Decimal:
    """A HALF_UP reference (a NOT-chosen mode) — used only as a control."""
    return _decimal_cost(rate, seconds, ROUND_HALF_UP)


# ----------------------------------------------------------------------------- golden (E7)
@pytest.mark.parametrize("case", GOLDEN["parse"], ids=lambda c: repr(c["in"]))
def test_golden_parse(case):
    if "error" in case:
        with pytest.raises(MoneyError) as ei:
            parse_money(case["in"])
        assert ei.value.kind == case["error"]
        return
    d = parse_money(case["in"])
    assert format_money(d) == case["out"]
    assert money_to_micros(case["in"]) == case["micros"]
    assert money_from_micros(case["micros"]) == d


@pytest.mark.parametrize("op", ["add", "sub"])
def test_golden_add_sub(op):
    for case in GOLDEN[op]:
        a, b = parse_money(case["a"]), parse_money(case["b"])
        raw = a + b if op == "add" else a - b
        if "error" in case:
            with pytest.raises(MoneyError) as ei:
                parse_money(raw)
            assert ei.value.kind == case["error"], case
        else:
            assert format_money(parse_money(raw)) == case["out"], case


@pytest.mark.parametrize("case", GOLDEN["from_micros"], ids=lambda c: str(c["micros"]))
def test_golden_from_micros(case):
    if "error" in case:
        with pytest.raises(MoneyError) as ei:
            money_from_micros(case["micros"])
        assert ei.value.kind == case["error"]
    else:
        assert format_money(money_from_micros(case["micros"])) == case["out"]


@pytest.mark.parametrize("case", GOLDEN["cost"], ids=lambda c: f'{c["rate"]}x{c["seconds"]}')
def test_golden_cost_round_up(case):
    assert format_money(cost_for(case["rate"], case["seconds"])) == case["out"]
    # the same answer from a timedelta (exact microseconds)
    us = money_to_micros(case["seconds"])
    assert format_money(cost_for(case["rate"], timedelta(microseconds=us))) == case["out"]
    # and the golden value IS Decimal.quantize(ROUND_UP) of the exact product (billing's rule)
    assert format_money(_decimal_cost(case["rate"], case["seconds"], ROUND_UP)) == case["out"]


def test_golden_declares_round_up():
    assert GOLDEN["rounding"] == "ROUND_UP"
    assert money.MONEY_ROUNDING == ROUND_UP


def test_control_golden_rows_discriminate_the_rounding_mode():
    """Control: HALF_EVEN and HALF_UP each give a DIFFERENT answer on at least one golden row (ties
    AND a non-tie row) — so the golden file catches an implementation that used the wrong mode."""
    cases = GOLDEN["cost"]
    assert [c for c in cases if "tie" in c.get("note", "")], "the golden file lost its tie cases"
    for mode in (ROUND_HALF_EVEN, ROUND_HALF_UP):
        differ = [c for c in cases if format_money(_decimal_cost(c["rate"], c["seconds"], mode)) != c["out"]]
        assert differ, f"no golden row distinguishes ROUND_UP from {mode}"
    # the named control row: $0.000061/h for 60 s = 1.0166... micro-units
    row = next(c for c in cases if (c["rate"], c["seconds"]) == ("0.000061", "60"))
    assert row["out"] == "0.000002" == format_money(cost_for("0.000061", 60))
    assert format_money(_decimal_cost("0.000061", "60", ROUND_HALF_EVEN)) == "0.000001"
    assert format_money(_half_up_cost("0.000061", "60")) == "0.000001"


def test_cost_for_rounds_negative_rates_away_from_zero():
    """ROUND_UP is away from zero for a negative amount too (Decimal.quantize semantics)."""
    assert format_money(cost_for("-1", Decimal("0.0018"))) == "-0.000001"
    assert format_money(cost_for("-0.000061", 60)) == "-0.000002"
    # control: HALF_EVEN gives the smaller magnitude here
    assert format_money(_decimal_cost("-0.000061", "60", ROUND_HALF_EVEN)) == "-0.000001"


@pytest.mark.parametrize("case", GOLDEN["heartbeats"], ids=lambda c: f'{c["rate"]}/{c["interval_seconds"]}s')
def test_golden_heartbeats_sum_and_derive_exactly(case):
    """The running cost over many heartbeats is exact: the sum of N per-beat costs equals the
    golden value to the micro-unit, and the cost DERIVED from the whole elapsed time equals the
    lifetime cost (which a per-beat sum can miss by rounding)."""
    beat = cost_for(case["rate"], case["interval_seconds"])
    total = sum((beat for _ in range(case["beats"])), Decimal("0"))
    assert format_money(total) == case["summed_out"]
    elapsed_us = money_to_micros(case["interval_seconds"]) * case["beats"]
    assert format_money(cost_for(case["rate"], timedelta(microseconds=elapsed_us))) == case["derived_out"]


def test_control_float_accumulation_drifts():
    """Control: the float arithmetic the library no longer does is not exact."""
    total = 0.0
    for _ in range(10):  # a plain float loop; Python 3.12's sum() is compensated and hides the drift
        total += 0.1
    assert total != 1.0
    assert sum([Decimal("0.1")] * 10) == Decimal("1")
    assert 5 - 6.666667 != -1.666667            # -1.6666670000000003 in binary floating point
    assert format_money(parse_money("5") - parse_money("6.666667")) == "-1.666667"


def test_control_decimal_of_a_float_is_not_the_amount():
    """Control: why a float is converted via str(), never Decimal(float)."""
    assert Decimal(0.1) != Decimal("0.1")
    assert to_money(0.1) == Decimal("0.1")


def test_round_money_keeps_scale_and_rounds_only_beyond_six_places():
    assert str(round_money(Decimal("0.16"))) == "0.16"
    assert str(round_money(Decimal("0.1600000"))) == "0.1600000"     # exact: never moved
    # ROUND_UP: any nonzero digit beyond the 6th place adds one micro-unit, away from zero
    assert round_money(Decimal("0.0000005")) == Decimal("0.000001")   # HALF_EVEN: 0
    assert round_money(Decimal("0.0000015")) == Decimal("0.000002")
    assert round_money(Decimal("0.0000025")) == Decimal("0.000003")   # HALF_EVEN: 0.000002
    assert round_money(Decimal("0.0000011")) == Decimal("0.000002")   # HALF_EVEN / HALF_UP: 0.000001
    assert round_money(Decimal("-0.0000011")) == Decimal("-0.000002")  # away from zero
    # control: the NOT-chosen modes give a different answer on the same inputs
    assert Decimal("0.0000011").quantize(Decimal("0.000001"), rounding=ROUND_HALF_EVEN) == Decimal("0.000001")
    assert Decimal("0.0000011").quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP) == Decimal("0.000001")


def test_cost_for_refuses_float_and_negative_durations():
    with pytest.raises(MoneyError):
        cost_for("1", 1.5)
    with pytest.raises(MoneyError):
        cost_for("1", timedelta(seconds=-1))


# ----------------------------------------------------------------------------- float deprecation
def test_float_money_warns_once_per_process_and_is_converted_via_str():
    money._reset_float_warning_for_tests()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert to_money(0.25) == Decimal("0.25")
        assert money_text(0.5) == "0.5"
        assert to_money(0.1) == Decimal("0.1")
    dep = [w for w in caught if issubclass(w.category, DeprecationWarning)]
    assert len(dep) == 1, [str(w.message) for w in dep]
    assert "Decimal" in str(dep[0].message)


def test_control_exact_types_never_warn():
    money._reset_float_warning_for_tests()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert to_money(Decimal("0.10")) == Decimal("0.10")
        assert money_text("0.10") == "0.10"          # scale is kept exactly as given
        assert to_money(5) == Decimal("5")
    assert not [w for w in caught if issubclass(w.category, DeprecationWarning)]
    # and after a warning-free run the float warning is still armed (control for the once-flag)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        to_money(1.5)
    assert len([w for w in caught if issubclass(w.category, DeprecationWarning)]) == 1


def test_to_money_refuses_non_amounts():
    for bad in (True, None, "abc", float("nan"), Decimal("NaN"), [1]):
        with pytest.raises(MoneyError):
            to_money(bad)


# ----------------------------------------------------------------------------- no float on the wire
def _billing(seen: list, response: dict):
    from ab0t_quota.billing.clients import BillingServiceClient

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200, json=response)
    c = BillingServiceClient("http://test:8002", "test_key", service_name="svc")
    c.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return c


@pytest.mark.asyncio
async def test_credit_bodies_send_money_as_strings_even_for_float_input():
    seen: list = []
    c = _billing(seen, {"org_id": "org-1", "old_balance": "0", "new_balance": "5.5",
                        "available_balance": "5.5"})
    await c.apply_promotional_credit("org-1", 5.5, idempotency_key="k1")          # deprecated float
    await c.apply_credit_grant("org-1", Decimal("10.00"), destination="subscription_credit",
                               lifecycle="rollover_capped", idempotency_key="k2",
                               rollover_max=Decimal("30.00"))
    await c.apply_credit_grant("org-1", "0.000001", destination="balance",
                               lifecycle="persistent", idempotency_key="k3")
    for raw in seen:
        assert _float_tokens(raw) == [], raw
    bodies = [json.loads(r) for r in seen]
    assert bodies[0]["amount"] == "5.5"
    assert bodies[1]["amount"] == "10.00" and bodies[1]["rollover_max"] == "30.00"
    assert bodies[2]["amount"] == "0.000001"


@pytest.mark.asyncio
async def test_reserve_and_commit_bodies_send_money_as_strings():
    seen: list = []
    c = _billing(seen, {"reservation_id": "r1", "reserved_amount": "0.35", "available_balance": "1"})
    await c.reserve_funds_result("org-1", "u-1", 0.35)                               # deprecated float
    await c.commit_reservation_result("org-1", "r1", started_at="2026-11-23T10:00:00+00:00",
                                      stopped_at="2026-11-23T11:00:00+00:00",
                                      hourly_rate=0.25, allocation_fee=Decimal("0.01"))
    await c.record_resource_usage("org-1", "u-1", reservation_id="r1")
    for raw in seen[:2]:
        assert _float_tokens(raw) == [], raw
    # (the usage row's compute_time is a duration, not money — only its money keys are checked)
    reserve, commit, usage = (json.loads(r) for r in seen)
    assert reserve["estimated_cost"] == "0.35"
    _money_fields_are_strings(commit, ("hourly_rate", "allocation_fee"))
    assert commit["hourly_rate"] == "0.25" and commit["allocation_fee"] == "0.01"
    _money_fields_are_strings(usage, ("cost", "platform_fee"))
    assert usage["cost"] == "0" and usage["platform_fee"] == "0"


@pytest.mark.asyncio
async def test_topup_body_sends_amount_as_string():
    from ab0t_quota.billing.clients import PaymentServiceClient
    seen: list = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200, json={"id": "cs_1", "url": "https://pay", "status": "open"})
    p = PaymentServiceClient("http://test:8005", "k")
    p.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await p.create_topup_session("org-1", "25.50", success_url="https://s", cancel_url="https://c")
    assert _float_tokens(seen[0]) == []
    body = json.loads(seen[0])
    assert body["amount"] == "25.50" and body["description"] == "Balance top-up $25.50"


def test_control_the_wire_check_catches_a_float_body():
    """Control: the detector used above flags a body that carries a JSON number."""
    assert _float_tokens(json.dumps({"amount": 0.1 + 0.2}).encode()) == ["0.30000000000000004"]
    assert _float_tokens(json.dumps({"amount": "0.3"}).encode()) == []


@pytest.mark.asyncio
async def test_signup_grant_body_sends_amount_as_string(monkeypatch):
    from ab0t_quota import auth_events as ae
    from ab0t_quota.handler_ledger import InMemoryLedgerStore
    seen: list = []
    real_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200, json={})

    monkeypatch.setattr(ae.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler)))

    class _Tier:
        async def get_tier(self, org_id):
            return "free"
    redis = AsyncMock()
    redis.get.return_value = None
    await ae.grant_initial_credit_for_user(
        "u-1", "org-1", initial_credits={"free": 10.5}, tier_provider=_Tier(), redis=redis,
        billing_url="http://billing.test", billing_api_key="k", ledger_store=InMemoryLedgerStore())
    assert len(seen) == 1 and _float_tokens(seen[0]) == []
    assert json.loads(seen[0])["amount"] == "10.5"


# ----------------------------------------------------------------------------- pricing at load
@pytest.mark.parametrize("price", ["0.1234567", 0.1234567, 0.30000000000000004, "9007199254.740992"])
def test_pricing_with_more_than_six_places_is_refused_by_the_meter(price):
    from ab0t_quota.billing.meter import MeterConfigError, strict_price_book
    pricing = {"products": {"vm": {"variants": {"s": {"price_per_hour": price, "allocation_price": "0"}}}}}
    with pytest.raises(MeterConfigError, match="decimal places|significant digits|out of range"):
        strict_price_book(pricing)


@pytest.mark.parametrize("price", ["0.123456", 0.123456, "0.1234560", 2, "9007199254.740991"])
def test_control_exact_pricing_is_accepted(price):
    from ab0t_quota.billing.meter import strict_price_book
    book = strict_price_book({"products": {"vm": {"variants": {"s": {"price_per_hour": price,
                                                                      "allocation_price": "0"}}}}})
    assert book.costs("vm")[0] == Decimal(str(price))


def test_pricing_with_more_than_six_places_is_refused_by_config_validation():
    from ab0t_quota.config_schema import validate_config
    from ab0t_quota.errors import QuotaConfigError
    bad = {"pricing": {"products": {"vm": {"variants": {"s": {"price_per_hour": 0.1234567,
                                                               "allocation_price": "0.01"}}}}}}
    with pytest.raises(QuotaConfigError, match="decimal places"):
        validate_config(bad)
    good = {"pricing": {"products": {"vm": {"variants": {"s": {"price_per_hour": 0.123456,
                                                                "allocation_price": "0.01"}}}}}}
    validate_config(good)   # control: an exact price loads


def test_pricing_with_more_than_six_places_is_refused_by_budget_checker():
    from ab0t_quota.billing.budget import BudgetChecker
    with pytest.raises(ValueError, match="decimal places"):
        BudgetChecker(None, {"products": {"vm": {"variants": {"s": {"price_per_hour": "0.1234567",
                                                                     "allocation_price": "0"}}}}})
    ok = BudgetChecker(None, {"products": {"vm": {"variants": {"s": {"price_per_hour": "0.25",
                                                                      "allocation_price": "0.01"}}}}})
    assert ok.estimate_reservation("vm") == Decimal("0.26")


# ----------------------------------------------------------------------------- meter
def _meter(**kw):
    from ab0t_quota.billing.meter import ResourceMeter
    from ab0t_quota.billing.testing import FakeBilling
    fake = FakeBilling({"org-1": "5"})
    kw.setdefault("heartbeat_interval_seconds", 0.01)
    return fake, ResourceMeter(billing=fake, emitter=fake, **kw)


@pytest.mark.asyncio
@pytest.mark.parametrize("rate,hold,fee,expected,half_even", [
    ("0.000001", "1.5", "0", "0.000002", "0.000002"),     # 0.0000015 tie -> up (2); modes agree
    ("0.000001", "2.5", "0", "0.000003", "0.000002"),     # 0.0000025 tie -> up (3)
    ("0.000005", "0.5", "0", "0.000003", "0.000002"),     # 0.0000025 tie -> up (3)
    ("0.000001", "1.01", "0", "0.000002", "0.000001"),    # 0.00000101 -> up (2); HALF_UP: 0.000001 too
    ("0.000061", "0.0166", "0", "0.000002", "0.000001"),  # 0.0000010126 -> up (2); HALF_UP: 0.000001 too
    ("0.25", "1", "0.01", "0.26", "0.26"),                # control: nothing to round, scale kept
])
async def test_meter_hold_estimate_rounds_up(rate, hold, fee, expected, half_even):
    fake, meter = _meter(hold_hours=Decimal(hold))
    await meter.reserve(org_id="org-1", user_id="u", resource_id="b", resource_type="vm",
                        hourly_rate=rate, allocation_fee=fee)
    assert fake.reserve_calls[-1]["estimated_cost"] == expected
    # control: the reference values — what ROUND_UP and HALF_EVEN give for the same product
    raw = Decimal(fee) + Decimal(rate) * Decimal(hold)
    q = Decimal("0.000001")
    assert raw.quantize(q, rounding=ROUND_UP) == Decimal(expected)
    assert raw.quantize(q, rounding=ROUND_HALF_EVEN) == Decimal(half_even)


@pytest.mark.asyncio
async def test_meter_refuses_a_rate_with_more_than_six_places_before_money_moves():
    from ab0t_quota.billing.meter import MeterConfigError
    fake, meter = _meter()
    with pytest.raises(MeterConfigError, match="decimal places"):
        await meter.reserve(org_id="org-1", user_id="u", resource_id="b", resource_type="vm",
                            hourly_rate="0.1234567")
    assert fake.reserve_calls == []


@pytest.mark.asyncio
async def test_control_meter_keeps_the_scale_it_was_given():
    fake, meter = _meter()
    run = await meter.reserve(org_id="org-1", user_id="u", resource_id="b", resource_type="vm",
                              hourly_rate="0.10", allocation_fee="0.01")
    assert run.state()["hourly_rate"] == "0.10" and run.state()["allocation_fee"] == "0.01"
    assert fake.reserve_calls[-1]["estimated_cost"] == "0.11"


# ----------------------------------------------------------------------------- lifecycle cost recorder
class _Engine:
    def __init__(self):
        self.deltas: list = []

    async def increment(self, req):
        self.deltas.append(req.delta)


@pytest.mark.asyncio
@pytest.mark.parametrize("rate,fee,seconds,expected", [
    ("0.36", "0.01", 300_000, "30.01"),   # 1000 heartbeats' worth of runtime, exact
    ("0.10", "0", 1, "0.000028"),         # 0.0000277... -> ROUND_UP 6 places
    ("0.000061", "0", 60, "0.000002"),    # 1.0166... micro-units -> up (2); HALF_EVEN / HALF_UP: 0.000001
])
async def test_lifecycle_cost_record_is_exact(rate, fee, seconds, expected):
    from ab0t_quota.billing.lifecycle import LifecycleEmitter
    engine = _Engine()
    emitter = LifecycleEmitter(engine=engine, cost_resource_key="svc.monthly_cost")
    started = datetime(2026, 11, 23, 10, 0, 0, tzinfo=timezone.utc)
    await emitter.emit(event_type="resource.stopped", org_id="org-1", user_id="u", resource_id="r",
                       resource_type="vm", hourly_rate=Decimal(rate), allocation_fee=Decimal(fee),
                       started_at=started, stopped_at=started + timedelta(seconds=seconds))
    assert engine.deltas == [float(Decimal(expected))]


def test_control_the_old_cost_formula_was_not_exact():
    """Control: the pre-0.7.0 recorder (float seconds -> Decimal(str(s / 3600.0))) does not land on
    the 6-place amount the exact rule gives."""
    old = Decimal(str(1 / 3600.0)) * Decimal("0.10")
    assert old != Decimal("0.000028")
    assert cost_for("0.10", 1) == Decimal("0.000028")


# ----------------------------------------------------------------------------- server route + models + fake
def test_topup_route_amount_is_exact_or_422():
    from ab0t_quota.billing.router import _wire_amount
    assert _wire_amount(25.5) == Decimal("25.5")          # a JSON number from a browser
    assert _wire_amount("10.00") == Decimal("10")
    for bad in ("0.1234567", 0.30000000000000004, "1e3", True):
        with pytest.raises(ValueError):
            _wire_amount(bad)


def test_response_models_expose_exact_decimal_amounts():
    from ab0t_quota.billing.models import PlanPrice
    p = PlanPrice(price_id="p", amount=29.99)
    assert p.amount_decimal == Decimal("29.99")
    assert isinstance(p.amount, float)                      # the JSON shape is unchanged
    assert Decimal(p.amount) != p.amount_decimal            # control: why the accessor exists


@pytest.mark.asyncio
async def test_fake_billing_is_exact():
    from ab0t_quota.billing.testing import FakeBilling
    fake = FakeBilling({"org-1": "0.3"})
    await fake.reserve_funds_result("org-1", "u", "0.1")
    await fake.reserve_funds_result("org-1", "u", "0.2")
    assert fake.available("org-1") == Decimal("0")          # exactly, not 5.55e-17
    assert fake.reserve_calls[0]["estimated_cost"] == "0.1"
    assert 0.3 - 0.1 - 0.2 != 0                              # control: the float answer


# ----------------------------------------------------------------------------- funds events (E7 with Go)
_BEYOND_FLOAT = "1234567890123456789.123456789"   # through float: 1234567890123456800


def test_funds_event_numeric_money_is_read_exactly_and_raw_is_unchanged():
    from ab0t_quota.billing.funds_events import parse_funds_event
    msg = ('{"event_type":"billing.funds_low","trigger":"heartbeat","org_id":"o","reservation_id":"r",'
           f'"accrued":{_BEYOND_FLOAT},"runway_seconds":900}}')
    ev = parse_funds_event(msg)
    assert ev.accrued == Decimal(_BEYOND_FLOAT)
    assert isinstance(ev.raw["accrued"], float)              # .raw decodes exactly as before
    assert ev.runway_seconds == 900
    # Control: the old path (float, then str) loses the digits.
    assert Decimal(str(json.loads(msg)["accrued"])) != Decimal(_BEYOND_FLOAT)
