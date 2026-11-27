"""Edge cases (0.7.0): money inputs, lifecycle event-id stability, webhook signature verification.

The boundaries covered are value, ordering and time (see the changelog). Two of the three areas are
cross-runtime contracts read from golden files the Go library's suite reads too (byte-identical copies):
  * tests/event_id_golden_20261126.json        — the same input gives the same event_id in both runtimes;
  * tests/webhook_signature_golden_20261126.json — the auth service's Standard Webhooks vectors, rotated secret
    lists, the tolerance edge on both sides, timestamp / header syntax, legacy X-Event-Signature forms;
  * (money parse edges were added to tests/money_golden_20261123.json and run by test_exact_money_20261123.py).

Rows marked RED were refused/accepted the wrong way before this change (see the changelog); every gate has a CONTROL.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import uuid
import warnings
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ab0t_quota import auth_events as ae
from ab0t_quota import money
from ab0t_quota.billing.lifecycle import LifecycleEmitter
from ab0t_quota.billing.outbox import InMemoryOutboxStore, OutboxRecord
from ab0t_quota.money import (
    MoneyError,
    config_money,
    cost_for,
    exact_money,
    money_text,
    money_text_lenient,
    parse_money,
    round_money,
    to_money,
)

HERE = Path(__file__).parent
EVENT_IDS = json.loads((HERE / "event_id_golden_20261126.json").read_text())
WEBHOOKS = json.loads((HERE / "webhook_signature_golden_20261126.json").read_text())
EVT = re.compile(r"evt_[0-9a-f]{32}\Z")


@pytest.fixture(autouse=True)
def _quiet_float_warning():
    money._reset_float_warning_for_tests()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        yield


# ============================================================================= A. money
@pytest.mark.parametrize("value,text", [
    (Decimal("1E+3"), "1000"),              # RED: was "1E+3"
    ("1e3", "1000"),                        # RED
    (1e-07, "0.0000001"),                   # RED: was "1E-7"
    (1e16, "10000000000000000"),            # RED: was "1E+16"
    (Decimal("-0"), "0"),                   # RED: was "-0"
    ("-0", "0"),                            # RED
    (-0.0, "0.0"),                          # RED: was "-0.0"
    (Decimal("-0.00"), "0.00"),             # RED
    (Decimal("1.5E-7"), "0.00000015"),      # RED: was "1.5E-7"
    (Decimal("0.10"), "0.10"),              # control: scale kept
    (Decimal("-1.666667"), "-1.666667"),    # control: a real negative keeps its sign
    (5, "5"),                               # control
    (0.5, "0.5"),                           # control
])
def test_money_text_is_fixed_point_and_never_negative_zero(value, text):
    assert money_text(value) == text
    assert "E" not in money_text(value).upper()


@pytest.mark.parametrize("value,kind", [
    ("1e999999999", "range"),               # RED: accepted (and fixed-point text would allocate ~1 GB)
    (Decimal("1E+999999999"), "range"),     # RED
    (10 ** 40, "range"),                    # RED
    (1e300, "range"),                       # RED
    (Decimal("1E-999999999"), "precision"), # RED
    ("0." + "0" * 150 + "1", "precision"),  # RED
])
def test_to_money_refuses_absurd_magnitudes_at_once(value, kind):
    started = time.monotonic()
    with pytest.raises(MoneyError) as ei:
        to_money(value)
    assert ei.value.kind == kind
    with pytest.raises(MoneyError):
        money_text(value)
    assert time.monotonic() - started < 2.0


@pytest.mark.parametrize("value", [Decimal("0E+999999999"), Decimal("0E-999999999"), Decimal("-0E-999999999")])
def test_a_zero_with_an_absurd_exponent_is_zero(value):
    started = time.monotonic()
    assert to_money(value) == 0 and money_text(value) == "0"       # RED: fixed-point text would hang
    assert time.monotonic() - started < 2.0


def test_control_values_inside_the_window_pass_exactly():
    assert to_money(Decimal("1E+30")) == Decimal("1E+30")            # far beyond money, still not absurd
    assert to_money("0." + "0" * 90 + "1") == Decimal("1E-91")       # billing judges the precision
    assert to_money(Decimal("0.00")) == Decimal("0.00")


def test_parse_money_judges_huge_text_from_its_digit_count():
    started = time.monotonic()
    with pytest.raises(MoneyError) as ei:
        parse_money("0." + "0" * 1_000_000 + "1")                    # passes the text grammar
    assert ei.value.kind == "precision"
    with pytest.raises(MoneyError) as ei:
        parse_money("1" + "0" * 1_000_000)
    assert ei.value.kind == "range"
    assert time.monotonic() - started < 2.0
    assert parse_money("1." + "0" * 1000) == Decimal("1")             # control: trailing zeros are exact
    # RED: int() of a 5001-digit string raised ValueError (Python 3.11+ int-string limit), not MoneyError
    assert parse_money("1." + "0" * 5000) == Decimal("1")
    with pytest.raises(MoneyError):
        parse_money("1" + "0" * 5000 + ".5")


_NON_FINITE = [Decimal("NaN"), Decimal("sNaN"), Decimal("-NaN"), Decimal("Infinity"), Decimal("-Infinity"),
               "NaN", "Infinity", "-inf", float("nan"), float("inf"), float("-inf")]
_ENTRY_POINTS = {
    "to_money": to_money,
    "money_text": money_text,
    "parse_money": parse_money,
    "exact_money": exact_money,
    "round_money": round_money,
    "cost_for(rate)": lambda v: cost_for(v, 60),
    "cost_for(seconds)": lambda v: cost_for("1", v),
    "config_money": lambda v: config_money(v, where="pricing.x"),
}


@pytest.mark.parametrize("entry", list(_ENTRY_POINTS))
@pytest.mark.parametrize("value", _NON_FINITE, ids=repr)
def test_non_finite_money_is_refused_at_every_entry_point(entry, value):
    with pytest.raises(MoneyError):
        _ENTRY_POINTS[entry](value)


@pytest.mark.parametrize("entry", list(_ENTRY_POINTS))
def test_bool_is_never_money(entry):
    with pytest.raises(MoneyError):
        _ENTRY_POINTS[entry](True)


def test_float_deprecation_path_edges():
    money._reset_float_warning_for_tests()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert money_text(0.1 + 0.2) == "0.30000000000000004"            # kept visibly inexact
        assert to_money(1e-07) == Decimal("1E-7")
        assert to_money(-0.0) == 0
    assert len([w for w in caught if issubclass(w.category, DeprecationWarning)]) == 1
    with pytest.raises(MoneyError) as ei:
        parse_money(1e-07)
    assert ei.value.kind == "precision"
    with pytest.raises(MoneyError) as ei:
        parse_money(0.30000000000000004)
    assert ei.value.kind == "precision"


@pytest.mark.parametrize("value,text", [
    (Decimal("1E+3"), "1000"),                 # RED: str(Decimal) was "1E+3"
    (1e-07, "0.0000001"),                      # RED: was "1E-7"
    (Decimal("-0"), "0"),                      # RED
    (Decimal("0.25"), "0.25"),                 # control
    (Decimal("NaN"), "NaN"),                   # control: lifecycle events are never refused locally
    ("abc", "abc"),                            # control: str passes as given
    ("1e3", "1e3"),                            # control: str passes as given
    (Decimal("1E+999999999"), "1E+999999999"), # control: out of the window → str(value), never a hang
])
def test_money_text_lenient_is_fixed_point_for_numbers_and_never_refuses(value, text):
    assert money_text_lenient(value) == text


def test_recorded_leniency_of_the_boundary_converter():
    """Correct by contract (to_money is the lenient converter; billing judges): Python's Decimal grammar
    accepts these strings; the wire text is plain ASCII. The strict parser refuses them (golden rows)."""
    assert money_text("١٢") == "12" and money_text("1_000") == "1000"
    for text in ("١٢", "1_000", "1e3"):
        with pytest.raises(MoneyError):
            parse_money(text)


# ============================================================================= B. event ids
def test_event_id_namespace_is_the_shared_one():
    from ab0t_quota.billing import lifecycle
    assert str(lifecycle._EVENT_ID_NAMESPACE) == EVENT_IDS["namespace_uuid"]
    assert uuid.uuid5(uuid.NAMESPACE_URL, EVENT_IDS["namespace_url"]) == lifecycle._EVENT_ID_NAMESPACE


@pytest.mark.parametrize("row", EVENT_IDS["uuid5"], ids=lambda r: repr(r["name"][:20]))
def test_uuid5_names_match_the_golden(row):
    from ab0t_quota.billing import lifecycle
    assert uuid.uuid5(lifecycle._EVENT_ID_NAMESPACE, row["name"]).hex == row["hex"]


@pytest.mark.parametrize("row", EVENT_IDS["one_shot"], ids=lambda r: f'{r["event_type"]}/{r["reservation_id"]!r}')
def test_one_shot_event_ids_are_deterministic_and_shared(row):
    assert LifecycleEmitter._event_id(row["event_type"], row["reservation_id"]) == row["event_id"]
    assert LifecycleEmitter._event_id(row["event_type"], row["reservation_id"]) == row["event_id"]


@pytest.mark.parametrize("row", EVENT_IDS["fresh"], ids=lambda r: f'{r["event_type"]}/{r["reservation_id"]!r}')
def test_heartbeats_and_unreserved_events_get_fresh_ids(row):
    a = LifecycleEmitter._event_id(row["event_type"], row["reservation_id"])
    b = LifecycleEmitter._event_id(row["event_type"], row["reservation_id"])
    assert EVT.match(a) and EVT.match(b) and a != b


@pytest.mark.parametrize("row", EVENT_IDS["legacy"], ids=lambda r: f'{r["key"]}@{r["emitted_at"]!r}')
def test_legacy_intent_ids_match_the_go_rule(row):
    # RED before: one-shot types used _event_id (a different value than Go; RANDOM without a reservation
    # id) and an absent emitted_at was hashed as "None".
    assert LifecycleEmitter._legacy_event_id(row["key"], row["emitted_at"]) == row["event_id"]


class _Intake:
    def __init__(self, answers):
        self.answers = list(answers)
        self.posts = []

    async def post_lifecycle_event(self, org_id, event):
        from ab0t_quota.billing.clients import BillingServiceError
        self.posts.append(dict(event))
        answer = self.answers.pop(0) if self.answers else {"accepted": True, "outcome": "applied"}
        if isinstance(answer, int):
            raise BillingServiceError(answer, "static detail")
        return answer


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type,reservation_id,emitted_at", [
    ("resource.stopped", "res-7", "2026-11-20T00:00:00+00:00"),
    ("resource.stopped", "", "2026-11-20T00:00:00+00:00"),       # RED: a new random id per retry
    ("resource.heartbeat", "res-7", None),                       # RED: hashed "None"
])
async def test_a_legacy_intent_keeps_one_id_across_retries_and_restarts(monkeypatch, event_type,
                                                                     reservation_id, emitted_at):
    monkeypatch.delenv("AB0T_MESH_SNS_LIFECYCLE_TOPIC_ARN", raising=False)
    monkeypatch.delenv("SNS_LIFECYCLE_TOPIC_ARN", raising=False)
    store = InMemoryOutboxStore()
    key = f"{reservation_id}:{event_type}"
    event = {"event_type": event_type, "org_id": "org-1", "reservation_id": reservation_id or None,
             "resource_id": "box-7"}
    if emitted_at is not None:
        event["emitted_at"] = emitted_at
    await store.put_intent(OutboxRecord(key=key, event=dict(event), event_type=event_type, resource_type="vm",
                                        reservation_id=reservation_id, first_ts=time.time()))
    intake = _Intake([503, 503, 503])

    def emitter():
        em = LifecycleEmitter(outbox_store=store, settlement_client=intake, transport="https")

        async def _no_sleep(_):
            return None
        em._https_sleep = _no_sleep
        return em

    await emitter().drain()
    (await store.list_pending())[0].event.pop("event_id", None)   # a restart re-reads the id-less intent
    await emitter().drain()
    ids = {p["event_id"] for p in intake.posts}
    assert ids == {LifecycleEmitter._legacy_event_id(key, emitted_at)}, ids


# ============================================================================= C. webhooks
TOL = WEBHOOKS["tolerance_seconds"]


@pytest.mark.parametrize("vec", WEBHOOKS["standard_vectors"], ids=lambda v: v["note"][:40])
def test_standard_webhooks_vectors_verify(vec):
    assert ae.check_standard_webhook(vec["body"].encode(), vec["id"], vec["timestamp"], vec["signature"],
                                     [vec["secret"]], now=float(vec["timestamp"])) is None
    # control: a different secret does not verify the same vector
    assert ae.check_standard_webhook(vec["body"].encode(), vec["id"], vec["timestamp"], vec["signature"],
                                     ["not-the-secret"], now=float(vec["timestamp"])) == "signature_mismatch"


@pytest.mark.parametrize("case", WEBHOOKS["verify"], ids=lambda c: c["note"][:60])
def test_standard_webhooks_boundaries(case):
    got = ae.check_standard_webhook(case["body"].encode(), case["id"], case["timestamp"], case["header"],
                                    case["secrets"], now=float(case["now"]), tolerance_seconds=TOL)
    assert (got or "ok") == case["expect"]


@pytest.mark.parametrize("case", WEBHOOKS["legacy"]["cases"], ids=lambda c: c["note"] + ":" + c["signature"][:8])
def test_legacy_x_event_signature_forms(case):
    L = WEBHOOKS["legacy"]
    assert ae.verify_hmac(L["body"].encode(), case["signature"], L["secret"]) is case["valid"]
    assert ae.verify_hmac(L["body"].encode(), case["signature"], "") is False      # empty secret never verifies


def test_legacy_non_ascii_signature_is_refused_not_an_error():
    # RED: hmac.compare_digest raised TypeError on a non-ASCII str (a 500 from the receiver)
    assert ae.verify_hmac(b"{}", "é" * 64, "s3cr3t") is False


# --- the receiver ---------------------------------------------------------------------------------------
NEW = "whsec_bmV3LXNlY3JldC0wMDAwMDAwMDAwMDAwMDAw"
OLD = "whsec_b2xkLXNlY3JldC0wMDAwMDAwMDAwMDAwMDAw"
T = 1795140000
BODY = b'{"event_type":"eq1.edge.unhandled","event_id":"evt_eq1"}'


def _std(secret, ts=T, msg_id="evt_eq1", body=BODY):
    import base64
    mac = hmac.new(ae.standard_webhook_key(secret), f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    return {"webhook-id": msg_id, "webhook-timestamp": str(ts),
            "webhook-signature": "v1," + base64.b64encode(mac).decode()}


def _legacy(secret, body=BODY):
    return {"X-Event-Signature": "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}


def _client(*, previous=(), now=T):
    app = FastAPI()
    app.include_router(ae.make_router(webhook_secret=NEW, previous_secrets=list(previous), clock=lambda: now),
                       prefix="/api/quotas")
    return TestClient(app)


def _post(client, headers, body=BODY):
    return client.post("/api/quotas/_webhooks/auth", content=body, headers=headers).status_code


@pytest.mark.parametrize("name,headers,previous,now,status", [
    ("standard, current secret", _std(NEW), (), T, 200),
    ("standard, signed by the OLD secret, previous configured", _std(OLD), (OLD,), T, 200),           # RED
    ("standard, signed by the OLD secret, no previous", _std(OLD), (), T, 401),
    ("legacy X-Event-Signature by the OLD secret, previous configured", _legacy(OLD), (OLD,), T, 200), # RED
    ("legacy by the OLD secret, no previous", _legacy(OLD), (), T, 401),
    ("standard exactly at the tolerance edge (+300 s)", _std(NEW), (), T + 300, 200),
    ("standard exactly at the tolerance edge (-300 s)", _std(NEW), (), T - 300, 200),
    ("standard just past the edge (+300.5 s)", _std(NEW), (), T + 300.5, 401),                      # RED
    ("standard just past the edge (-300.5 s)", _std(NEW), (), T - 300.5, 401),                       # RED
    ("a REPLAY: stale standard headers + a valid X-Event-Signature", {**_std(NEW), **_legacy(NEW)},
     (), T + 86400, 401),                                                                             # RED
    ("only webhook-signature + a valid X-Event-Signature",
     {"webhook-signature": _std(NEW)["webhook-signature"], **_legacy(NEW)}, (), T, 401),              # RED
    ("standard with a malformed timestamp", {**_std(NEW), "webhook-timestamp": "+" + str(T)}, (), T, 401),
    ("control: no standard headers, valid X-Event-Signature", _legacy(NEW), (), T + 86400, 200),
    ("control: nothing at all", {}, (), T, 401),
])
def test_receiver_rotation_and_tolerance(name, headers, previous, now, status):
    assert _post(_client(previous=previous, now=now), headers) == status, name


def test_setup_quota_reads_the_previous_secret_env():
    """Static (setup_quota needs a full environment): the Go library's env name, passed to make_router."""
    import inspect
    from ab0t_quota import setup as setup_mod
    src = inspect.getsource(setup_mod)
    assert 'os.getenv("AB0T_AUTH_WEBHOOK_SECRET_PREVIOUS", "")' in src
    assert "previous_secrets=previous_secrets" in src
