"""0.7.3 (lead, pre-cut): auto-subscribe found an EXISTING subscription and reported it as done even when it does
not listen to the gift's events (e.g. made by hand or by an older tool for other types). Startup then said
`credit_grant=on(...; subscribed <id>)` while no gift could arrive. Same contract as ab0t-quota-go v0.3.2
(`authevents.SubscribeOnStartupReport`); the error text is the shared golden
`existing_subscription_missing_events_template`.
"""
import asyncio
import json
import logging
from pathlib import Path

import httpx

from ab0t_quota import auth_events as ae
from ab0t_quota import setup as qsetup

HERE = Path(__file__).parent
SAFETY = json.loads((HERE / "money_safety_golden_20261128.json").read_text())
ENDPOINT = "https://svc.test/api/quotas/_webhooks/auth"


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _fake_auth(monkeypatch, existing_types, posted):
    def handler(request: httpx.Request):
        if request.method == "GET":
            return httpx.Response(200, json={"items": [{"subscription_id": "sub_old", "endpoint": ENDPOINT,
                                                        "event_types": existing_types}]})
        posted.append(request)
        return httpx.Response(201, json={"subscription_id": "sub_new"})

    real = httpx.AsyncClient
    monkeypatch.setattr(ae.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler)))


KW = dict(auth_url="http://auth.test", admin_token="t", public_url="https://svc.test", secret="s",
          event_types=["auth.user.registered"])


def test_an_existing_subscription_without_the_gift_event_is_reported(monkeypatch, caplog):
    posted = []
    _fake_auth(monkeypatch, ["org.created", "user.org_assigned"], posted)
    with caplog.at_level(logging.ERROR):
        sid, missing = run(ae.subscribe_on_startup_report(**KW))
    assert (sid, missing) == ("sub_old", ["auth.user.registered"])
    assert posted == [], "must not create a second subscription for the same endpoint"
    fix = ae.existing_subscription_missing_fix("sub_old", ENDPOINT)
    want = (SAFETY["existing_subscription_missing_events_template"]
            .replace("{id}", "sub_old").replace("{missing}", "auth.user.registered").replace("{fix}", fix))
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert msgs, "no ERROR was logged at all — this assertion would be vacuous"
    assert want in msgs


def test_CONTROL_an_existing_subscription_with_the_gift_event_is_done(monkeypatch):
    posted = []
    _fake_auth(monkeypatch, ["auth.user.registered", "auth.user.login"], posted)
    assert run(ae.subscribe_on_startup_report(**KW)) == ("sub_old", [])
    assert posted == []


def test_subscribe_on_startup_keeps_its_contract(monkeypatch):
    _fake_auth(monkeypatch, ["org.created"], [])
    assert run(ae.subscribe_on_startup(**KW)) == "sub_old"


def test_the_capability_says_off_when_the_subscription_lacks_the_gift_event():
    on = "on(auth.user.registered; subscription: not yet checked)"
    got = qsetup._credit_grant_after_subscribe(on, "sub_old", ["auth.user.registered"])
    assert got.startswith("off(") and "does not listen to auth.user.registered" in got
    assert qsetup._credit_grant_after_subscribe(on, "sub_old", []) == "on(auth.user.registered; subscribed sub_old)"
    assert qsetup._credit_grant_after_subscribe("off(no key)", "sub_old", []) is None  # an OFF gift is left alone


def test_the_lifespan_uses_the_report():
    src = (Path(qsetup.__file__)).read_text()
    assert "await _ae.subscribe_on_startup_report()" in src
    assert "_credit_grant_after_subscribe(" in src
