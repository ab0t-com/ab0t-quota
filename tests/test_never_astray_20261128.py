"""0.7.3 — "never lead a company astray": the library tells a company, on day one, when its setup cannot
move money the way its config says. Shared with the Go library (byte-identical goldens):
tests/billing_models_golden_20261128.json and tests/money_safety_golden_20261128.json.

Pinned (each with a CONTROL where the assertion could pass by accident):
  1. one billing_model name set: the Go library's names load here as aliases (same meaning), with the
     shared warning; experimental names stay refused without the opt-in; a scheduled grant that never
     fires is named at startup;
  2. the sign-up gift's events are the ones auth delivers: auto-subscribe drops types auth never
     delivers, `subscribe-events` subscribes to auth.user.registered (+ org.member.added when opted
     in), and fails when an existing subscription lacks them;
  3. honest capabilities: `paid` and `credit_grant` say OFF with the cause; paid mode switching itself
     off while the config declares money is an ERROR;
  4. one default JWT claim (org_tier) in both libraries, the Go library's old `tier` read only when it
     names a configured tier; a startup warning that ab0t tokens carry no tier claim;
  5. a price-list 403 means "billing has not bound this service name" and is retried every 6 h, 28
     times at most, with the shared capability strings;
  6. `doctor --money`: the eight checks grade the shared cases exactly; unknown is never "good".

RED before 0.7.3: the new names (BILLING_MODEL_ALIASES, billing_model_warnings, DELIVERED_EVENT_TYPES,
resolve_jwt_tier, REFUSED_403_*, money_doctor, subscribe_event_types) do not exist, and free_tier is
refused at load. Run: .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_never_astray_20261128.py
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from ab0t_quota import auth_events as ae
from ab0t_quota import config_schema as cs
from ab0t_quota import price_list as pl
from ab0t_quota.config import load_tiers
from ab0t_quota.models.core import BillingModel

HERE = Path(__file__).parent
MODELS = json.loads((HERE / "billing_models_golden_20261128.json").read_text())
SAFETY = json.loads((HERE / "money_safety_golden_20261128.json").read_text())
EXP_ENV = MODELS["experimental_env"]


def run(coro):
    return asyncio.run(coro)


def _short(canonical):
    return next(c["short_meaning"] for c in MODELS["canonical"] if c["name"] == canonical)


def _expected_warnings(case, tokens):
    tier = case["tier"]
    out = []
    for tok in tokens:
        if tok == "alias":
            canon = next(a["canonical"] for a in MODELS["aliases"] if a["name"] == tier["billing_model"])
            out.append(MODELS["alias_warning_template"].replace("{tier_id}", tier["tier_id"])
                       .replace("{name}", tier["billing_model"]).replace("{canonical}", canon)
                       .replace("{short_meaning}", _short(canon)))
        elif tok == "never_fires":
            out.append(MODELS["never_fires_warning_template"].replace("{tier_id}", tier["tier_id"]))
        else:  # go_grace is never printed by this library (it refuses instead)
            raise AssertionError(f"unexpected token for python: {tok}")
    return out


# ---------------------------------------------------------------- 1. billing models
def test_the_canonical_set_is_this_librarys_enum():
    assert {c["name"] for c in MODELS["canonical"]} == {m.value for m in BillingModel}
    assert MODELS["default"] == BillingModel.CAPACITY_ONLY.value


@pytest.mark.parametrize("case", MODELS["cases"], ids=[c["name"] for c in MODELS["cases"]])
def test_billing_model_cases_match_the_shared_vectors(case, monkeypatch):
    if case["opt_in"]:
        monkeypatch.setenv(EXP_ENV, "true")
    else:
        monkeypatch.delenv(EXP_ENV, raising=False)
    cfg = {"tiers": [case["tier"]]}
    if case["python"] == "refused":
        with pytest.raises(Exception):
            load_tiers(cfg)
        return
    tiers = load_tiers(cfg)
    assert tiers[case["tier"]["tier_id"]].billing_model.value == case["canonical"]
    assert cs.billing_model_warnings(cfg) == _expected_warnings(case, case["warnings_python"])


def test_CONTROL_a_name_that_means_nothing_is_still_refused():
    with pytest.raises(Exception, match="not a billing model"):
        load_tiers({"tiers": [{"tier_id": "x", "display_name": "X", "billing_model": "free"}]})


def test_setup_logs_the_new_startup_warnings():
    src = (Path(cs.__file__).parent / "setup.py").read_text()
    assert "from .config_schema import billing_model_warnings, tier_provider_warnings" in src
    i = src.index("from .config_schema import billing_model_warnings, tier_provider_warnings")
    assert "for _msg in billing_model_warnings(config) + tier_provider_warnings(" in src[i:i + 400]


# ---------------------------------------------------------------- 2. gift events auth delivers
def test_delivered_set_and_gift_events_are_the_shared_ones():
    assert list(ae.DELIVERED_EVENT_TYPES) == SAFETY["auth_delivered_event_types"]
    legacy = SAFETY["never_delivered_legacy_gift_events"]
    assert legacy and ae.undelivered_event_types(legacy) == sorted(legacy)  # each is reported undelivered
    assert ae.signup_gift_event_types({}) == SAFETY["signup_gift_events"]["default"]
    assert ae.signup_gift_event_types({"auth_events": {"grant_on_member_joined": True}}) == \
        SAFETY["signup_gift_events"]["grant_on_member_joined"]
    assert ae.undelivered_subscription_warning(["user.org_assigned", "org.created"]) == \
        SAFETY["undelivered_subscription_warning_template"].replace("{event_types}", "org.created, user.org_assigned")


def test_auto_subscribe_drops_types_auth_never_delivers(monkeypatch):
    posted = []

    def handler(request: httpx.Request):
        if request.method == "GET":
            return httpx.Response(200, json={"items": []})
        posted.append(json.loads(request.content))
        return httpx.Response(201, json={"subscription_id": "sub_1"})

    real = httpx.AsyncClient
    monkeypatch.setattr(ae.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler)))
    ae.clear_handlers()
    try:
        async def h(event):
            return None
        ae.register_handler("org.created", h)          # a handler on a type auth never delivers
        ae.register_handler("auth.user.registered", h)
        sid = run(ae.subscribe_on_startup(auth_url="http://auth.test", admin_token="t",
                                          public_url="https://svc.test", secret="s"))
    finally:
        ae.clear_handlers()
    assert sid == "sub_1"
    assert posted[0]["event_types"] == ["auth.user.registered"]


def test_CONTROL_an_explicit_event_list_is_sent_as_given(monkeypatch):
    posted = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"items": []})
        posted.append(json.loads(request.content))
        return httpx.Response(201, json={"subscription_id": "sub_2"})

    real = httpx.AsyncClient
    monkeypatch.setattr(ae.httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(handler)))
    run(ae.subscribe_on_startup(auth_url="http://auth.test", admin_token="t", public_url="https://svc.test",
                                secret="s", event_types=["org.created"]))
    assert posted[0]["event_types"] == ["org.created"]


def test_subscribe_events_cli_defaults_to_the_gift_events(tmp_path, monkeypatch):
    from ab0t_quota.__main__ import subscribe_event_types
    monkeypatch.delenv("QUOTA_CONFIG_PATH", raising=False)
    plain = tmp_path / "plain.json"
    plain.write_text(json.dumps({"tiers": [{"tier_id": "free", "display_name": "Free"}]}))
    joined = tmp_path / "joined.json"
    joined.write_text(json.dumps({"tiers": [{"tier_id": "free", "display_name": "Free"}],
                                  "auth_events": {"grant_on_member_joined": True}}))
    assert subscribe_event_types(None, str(plain)) == ["auth.user.registered"]
    assert subscribe_event_types(None, str(joined)) == ["auth.user.registered", "org.member.added"]
    assert subscribe_event_types("auth.user.login, org.member.removed", str(joined)) == \
        ["auth.user.login", "org.member.removed"]


def test_subscribe_events_cli_fails_when_the_existing_subscription_lacks_the_gift_events(monkeypatch, capsys):
    from ab0t_quota import __main__ as cli

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, headers=None):
            return httpx.Response(200, json={"items": [{"subscription_id": "sub_old",
                                                        "endpoint": "https://svc.test/api/quotas/_webhooks/auth",
                                                        "event_types": ["org.created", "user.org_assigned"]}]})

        def post(self, *a, **k):  # pragma: no cover - must not be reached
            raise AssertionError("must not create while a broken subscription exists")

    monkeypatch.setattr(cli.httpx, "Client", FakeClient)
    monkeypatch.setenv("AB0T_AUTH_WEBHOOK_SECRET", "s")
    monkeypatch.setenv("AB0T_AUTH_ADMIN_TOKEN", "t")
    monkeypatch.delenv("QUOTA_CONFIG_PATH", raising=False)
    code = cli.main(["subscribe-events", "--auth-url", "http://auth.test",
                     "--endpoint", "https://svc.test/api/quotas/_webhooks/auth"])
    assert code == 1
    assert "lacks auth.user.registered" in capsys.readouterr().err


# ---------------------------------------------------------------- 3. honest capabilities
@pytest.fixture
def no_keys(monkeypatch):
    for k in ("BILLING_SERVICE_API_KEY", "PAYMENT_SERVICE_API_KEY", "AB0T_MESH_API_KEY",
              "AB0T_MESH_BILLING_API_KEY", "AB0T_MESH_PAYMENT_API_KEY", "AB0T_CONSUMER_ORG_ID",
              "AB0T_AUTH_WEBHOOK_SECRET"):
        monkeypatch.delenv(k, raising=False)


MONEY_CONFIG = {"tiers": [{"tier_id": "free", "display_name": "Free",
                           "credit_grant": {"trigger": "signup", "amount_per_period": "5", "lifecycle": "persistent",
                                            "destination": "credit_balance", "reset_on_downgrade": False}}]}


def test_paid_mode_off_without_a_key_is_a_capability_and_an_error(no_keys, caplog):
    from ab0t_quota.setup import _wire_paid_tier_sync
    app = FastAPI()
    with caplog.at_level(logging.WARNING):
        _wire_paid_tier_sync(app, None, None, dict(MONEY_CONFIG), tiers={})
    caps = app.state.quota_capabilities
    assert caps["paid"].startswith("OFF — enable_paid=True but no billing/payment API key")
    assert caps["credit_grant"].startswith("off(no billing key")
    assert any(r.levelno == logging.ERROR and "PAID MODE OFF" in r.getMessage() for r in caplog.records)


def test_CONTROL_a_config_without_money_only_warns(no_keys, caplog):
    from ab0t_quota.setup import _wire_paid_tier_sync
    app = FastAPI()
    with caplog.at_level(logging.WARNING):
        _wire_paid_tier_sync(app, None, None, {"tiers": [{"tier_id": "free", "display_name": "Free"}]}, tiers={})
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)
    assert app.state.quota_capabilities["paid"].startswith("OFF")


def test_no_consumer_org_says_the_gift_is_off(no_keys, monkeypatch):
    from ab0t_quota.setup import _wire_paid_tier_sync
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "ab0t_sk_test")
    app = FastAPI()
    cfg = dict(MONEY_CONFIG, billing_integration={"lifecycle": False})
    _wire_paid_tier_sync(app, None, None, cfg, tiers={})
    caps = app.state.quota_capabilities
    assert caps["paid"] == "ON (billing key set)"
    assert caps["credit_grant"].startswith("off(AB0T_CONSUMER_ORG_ID not set")


def test_no_webhook_secret_says_the_gift_is_off(no_keys, monkeypatch):
    from ab0t_quota.setup import _wire_paid_tier_sync
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "ab0t_sk_test")
    monkeypatch.setenv("AB0T_CONSUMER_ORG_ID", "org_service")
    app = FastAPI()
    _wire_paid_tier_sync(app, None, None, dict(MONEY_CONFIG, billing_integration={"lifecycle": False}), tiers={})
    assert app.state.quota_capabilities["credit_grant"].startswith("off(AB0T_AUTH_WEBHOOK_SECRET not set")


def test_a_wired_gift_names_its_delivered_events(no_keys, monkeypatch):
    from ab0t_quota.setup import _wire_paid_tier_sync
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "ab0t_sk_test")
    monkeypatch.setenv("AB0T_CONSUMER_ORG_ID", "org_service")
    monkeypatch.setenv("AB0T_AUTH_WEBHOOK_SECRET", "s")
    app = FastAPI()
    ae.clear_handlers()
    try:
        cfg = dict(MONEY_CONFIG, billing_integration={"lifecycle": False},
                   auth_events={"grant_on_member_joined": True})
        _wire_paid_tier_sync(app, None, None, cfg, tiers=load_tiers(cfg))
        registered = sorted(ae.registered_event_types())
    finally:
        ae.clear_handlers()
    # Before 0.7.3 a NameError (`provider`) inside the wiring was caught as "webhook setup failed":
    # the default sign-up handler was never registered, so no gift was ever granted.
    assert registered == ["auth.user.registered", "org.member.added"]
    assert app.state.quota_capabilities["credit_grant"] == \
        "on(auth.user.registered, org.member.added; subscription: not yet checked)"


# ---------------------------------------------------------------- 4. one JWT claim
@pytest.mark.parametrize("case", SAFETY["jwt_claim"]["cases"], ids=[c["name"] for c in SAFETY["jwt_claim"]["cases"]])
def test_jwt_claim_cases_match_the_shared_vectors(case):
    from ab0t_quota.providers import resolve_jwt_tier
    key = case["claim_key"] or SAFETY["jwt_claim"]["default"]
    legacy = () if case["claim_key"] else (SAFETY["jwt_claim"]["legacy_alias"],)
    tier, _ = resolve_jwt_tier(case["claims"], claim_key=key, default_tier=case["default_tier"],
                               legacy_claim_keys=legacy, known_tiers=case["tiers"])
    assert tier == case["tier"]


def test_the_built_jwt_provider_reads_the_old_go_claim_only_when_no_key_is_set():
    from ab0t_quota.setup import _build_tier_provider
    tiers = [{"tier_id": "free", "display_name": "Free"}, {"tier_id": "pro", "display_name": "Pro"}]
    p = _build_tier_provider({"tiers": tiers, "tier_provider": {"type": "jwt"}}, None)
    assert run(p.get_tier("o1", token_claims={"tier": "pro"})) == "pro"
    explicit = _build_tier_provider({"tiers": tiers, "tier_provider": {"type": "jwt", "jwt_claim_key": "org_tier"}}, None)
    assert run(explicit.get_tier("o1", token_claims={"tier": "pro"})) == "free"   # CONTROL


def test_jwt_and_mesh_startup_texts():
    assert cs.JWT_DEFAULT_CLAIM == SAFETY["jwt_claim"]["default"]
    assert cs.jwt_startup_warning("org_tier", "free") == \
        SAFETY["jwt_startup_warning_template"].replace("{claim}", "org_tier").replace("{default_tier}", "free")
    assert cs.jwt_missing_claim_warning("org_tier", "free") == \
        SAFETY["jwt_missing_claim_warning_template"].replace("{claim}", "org_tier").replace("{default_tier}", "free")
    assert cs.tier_provider_warnings({"tier_provider": {"type": "jwt"}}, billing_key_present=True) == \
        [cs.jwt_startup_warning("org_tier", "free")]
    mesh = cs.tier_provider_warnings({}, billing_key_present=False)
    assert len(mesh) == 1 and "every customer resolves to default_tier \"free\"" in mesh[0]
    assert cs.tier_provider_warnings({}, billing_key_present=True) == []           # CONTROL


# ---------------------------------------------------------------- 5. price-list 403
class FakeBilling:
    def __init__(self, answers):
        self.answers, self.requests = list(answers), []

    async def put(self, url, content=None, headers=None):
        self.requests.append(url)
        return httpx.Response(self.answers.pop(0), json={})


class Sleeps:
    def __init__(self):
        self.calls = []

    async def __call__(self, seconds):
        self.calls.append(seconds)


def _body():
    golden = json.loads((HERE / "price_list_golden_20261127.json").read_text())
    return pl.build_price_list("acme-render", golden["valid"][0]["pricing"]["products"], published_by="t")


def test_403_policy_is_the_shared_one():
    g = SAFETY["price_list_403"]
    assert (pl.REFUSED_403_RETRY_SECONDS, pl.REFUSED_403_MAX_RETRIES) == (g["interval_seconds"], g["max_retries"])
    assert pl.REFUSED_403_RETRYING_STATE == g["retrying_state"]
    assert pl.REFUSED_403_GAVE_UP_STATE == g["gave_up_state"]


def test_a_403_is_retried_rarely_and_lands_once_bound():
    billing, caps, sleeps = FakeBilling([403, 403, 200]), {}, Sleeps()
    out = run(pl.run_price_list_publisher(_body(), billing_url="http://b", api_key="k", caps=caps,
                                          client=billing, sleep=sleeps))
    assert out == pl.OUTCOME_PUBLISHED and len(billing.requests) == 3
    assert sleeps.calls == [21600, 21600]
    assert caps["price_list"].startswith("published(")


def test_a_403_gives_up_after_the_cap_and_says_so():
    billing, caps, sleeps = FakeBilling([403] * 29 + [200]), {}, Sleeps()
    out = run(pl.run_price_list_publisher(_body(), billing_url="http://b", api_key="k", caps=caps,
                                          client=billing, sleep=sleeps))
    assert out == pl.OUTCOME_REFUSED and len(billing.requests) == 29 and len(sleeps.calls) == 28
    assert caps["price_list"] == SAFETY["price_list_403"]["gave_up_state"]


def test_CONTROL_a_401_is_still_not_retried():
    billing, caps, sleeps = FakeBilling([401, 200]), {}, Sleeps()
    assert run(pl.run_price_list_publisher(_body(), billing_url="http://b", api_key="k", caps=caps,
                                           client=billing, sleep=sleeps)) == pl.OUTCOME_REFUSED
    assert caps["price_list"] == "refused(401)" and sleeps.calls == []


# ---------------------------------------------------------------- 6. doctor --money
def test_doctor_money_checks_are_the_shared_ones():
    from ab0t_quota import money_doctor as md
    assert [{"id": i, "name": n} for i, n in md.CHECKS] == SAFETY["money_doctor"]["checks"]
    assert set(md.GRADES) == set(SAFETY["money_doctor"]["grades"])


@pytest.mark.parametrize("case", SAFETY["money_doctor"]["cases"], ids=[c["name"] for c in SAFETY["money_doctor"]["cases"]])
def test_doctor_money_grades_the_shared_cases(case):
    from ab0t_quota import money_doctor as md
    got = {f["id"]: f["grade"] for f in md.money_checklist(case["config"], case["facts"])}
    assert got == case["grades"]


def test_CONTROL_nothing_known_is_never_good():
    from ab0t_quota import money_doctor as md
    case = SAFETY["money_doctor"]["cases"][0]
    grades = [f["grade"] for f in md.money_checklist(case["config"], {})]
    assert "good" not in [g for g, (cid, _) in zip(grades, md.CHECKS) if cid != "M5"]


def test_doctor_money_cli_exit_codes(tmp_path, monkeypatch, capsys):
    from ab0t_quota.__main__ import main
    for k in ("BILLING_SERVICE_API_KEY", "AB0T_MESH_API_KEY", "AB0T_AUTH_WEBHOOK_SECRET"):
        monkeypatch.delenv(k, raising=False)
    cfg = tmp_path / "quota-config.json"
    cfg.write_text(json.dumps(dict(MONEY_CONFIG, outbox={"allow_ephemeral": True})))
    assert main(["doctor", "--money", "--config", str(cfg), "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert [f["id"] for f in doc["findings"]] == [i for i, _ in SAFETY_CHECK_IDS()]
    assert main(["doctor", "--money", "--config", str(cfg), "--environment", "prod", "--fail-on-risk"]) == 1
    assert main(["doctor", "--money", "--config", str(tmp_path / "missing.json")]) == 2


def SAFETY_CHECK_IDS():
    return [(c["id"], c["name"]) for c in SAFETY["money_doctor"]["checks"]]
