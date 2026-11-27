"""0.7.0 — setup_quota wires the lifecycle emitter whenever billing is configured.

Before: the emitter (and so ResourceMeter's emitter) existed only when
`billing_integration.cost_resource_key` was set — a client who just wanted to meter a resource had
to discover an unrelated cost-accumulator setting first.

Pinned (sync phase only — no lifespan, nothing contacted):
  * a billing key and no cost_resource_key → an emitter, transport https (no topic), marked
    auto-wired, no cost auto-record;
  * `billing_integration.lifecycle: false` → no emitter (the off switch);
  * no billing key → no emitter;
  * an explicit cost_resource_key → wired as before (not auto), cost auto-record on;
  * `outbox.sns_topic_arn` declared in config reaches the emitter (it used to be dropped);
  * impossible wiring (no topic AND no billing key) → ERROR at startup naming the fix;
  * lifespan durability: an AUTO-wired emitter with no durable outbox turns billing OFF loudly
    (the service starts); an explicitly configured one still refuses to start (control);
  * a ResourceMeter on a billing-OFF emitter refuses at construction.
"""

import json
import logging
from unittest.mock import patch

import fakeredis.aioredis
import pytest
from fastapi import FastAPI

from ab0t_quota import mesh_env

ENV = ("BILLING_SERVICE_URL", "BILLING_SERVICE_API_KEY", "PAYMENT_SERVICE_URL",
       "PAYMENT_SERVICE_API_KEY", "AB0T_MESH_BILLING_URL", "AB0T_MESH_BILLING_API_KEY",
       "AB0T_MESH_PAYMENT_URL", "AB0T_MESH_PAYMENT_API_KEY", "AB0T_MESH_API_KEY",
       "AB0T_CONSUMER_ORG_ID", "AB0T_AUTH_WEBHOOK_SECRET", "AB0T_MESH_SNS_LIFECYCLE_TOPIC_ARN",
       "SNS_LIFECYCLE_TOPIC_ARN", "AB0T_QUOTA_OFFLINE")
TOPIC = "arn:aws:sns:us-east-1:000000000000:lifecycle-cfg"


def _config(**billing_integration):
    cfg = {
        "storage": {"redis_url": "redis://test/0", "persistence_enabled": False},
        "tier_provider": {"type": "static", "default_tier": "basic"},
        "alerts": {"enabled": False},
        "outbox": {"store": "redis", "redis_durability_confirmed": True},
        "reconcile": {"enabled": False},
        "resources": [{"service": "test-svc", "resource_key": "thing.concurrent",
                       "display_name": "Things", "counter_type": "gauge", "unit": "things"}],
        "tiers": [{"tier_id": "basic", "display_name": "Basic", "limits": {"thing.concurrent": 5}}],
    }
    if billing_integration:
        cfg["billing_integration"] = dict(billing_integration)
    return cfg


@pytest.fixture
def boot(tmp_path, monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    mesh_env._reset_warnings_for_tests()
    r = fakeredis.aioredis.FakeRedis()

    def _boot(cfg):
        p = tmp_path / "quota-config.json"
        p.write_text(json.dumps(cfg))
        monkeypatch.setenv("QUOTA_CONFIG_PATH", str(p))
        from ab0t_quota import setup_quota
        app = FastAPI()
        with patch("redis.asyncio.Redis.from_url", side_effect=lambda *a, **kw: r):
            setup_quota(app, enable_paid=True)
        return app

    return _boot


def test_billing_key_alone_wires_an_https_emitter(boot, monkeypatch, caplog):
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "k-billing")
    with caplog.at_level(logging.INFO, logger="ab0t_quota.setup"):
        app = boot(_config())
    em = getattr(app.state, "quota_emitter", None)
    assert em is not None, "billing is configured but no lifecycle emitter was wired"
    assert em.transport == "https" and em.transport_configured
    assert app.state.quota_emitter_auto_wired is True
    assert em._cost_resource_key is None, "no cost_resource_key → no cost auto-record"
    assert "CANNOT REACH BILLING" not in caplog.text


def test_lifecycle_false_is_the_off_switch(boot, monkeypatch):
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "k-billing")
    app = boot(_config(lifecycle=False))
    assert getattr(app.state, "quota_emitter", None) is None


def test_no_billing_key_no_emitter(boot, monkeypatch):
    monkeypatch.setenv("PAYMENT_SERVICE_API_KEY", "k-payment")
    app = boot(_config())
    assert getattr(app.state, "quota_emitter", None) is None


def test_explicit_cost_resource_key_is_wired_as_before(boot, monkeypatch):
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "k-billing")
    app = boot(_config(cost_resource_key="thing.concurrent"))
    em = app.state.quota_emitter
    assert app.state.quota_emitter_auto_wired is False
    assert em._cost_resource_key == "thing.concurrent"


def test_config_declared_topic_reaches_the_emitter(boot, monkeypatch):
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "k-billing")
    cfg = _config()
    cfg["outbox"]["sns_topic_arn"] = TOPIC
    app = boot(cfg)
    em = app.state.quota_emitter
    assert em.topic_configured and em.transport == "sns"


def test_impossible_wiring_is_an_error_naming_the_fix(boot, monkeypatch, caplog):
    with caplog.at_level(logging.ERROR, logger="ab0t_quota.setup"):
        app = boot(_config(cost_resource_key="thing.concurrent"))   # no key at all, no topic
    assert getattr(app.state, "quota_emitter", None) is None
    assert "LIFECYCLE EVENTS CANNOT REACH BILLING" in caplog.text
    assert "BILLING_SERVICE_API_KEY" in caplog.text


def test_emitter_without_any_transport_is_an_error(boot, monkeypatch, caplog):
    monkeypatch.setenv("PAYMENT_SERVICE_API_KEY", "k-payment")   # payment only: no HTTPS intake
    with caplog.at_level(logging.ERROR, logger="ab0t_quota.setup"):
        app = boot(_config(cost_resource_key="thing.concurrent"))
    assert app.state.quota_emitter.transport == "none"
    assert "LIFECYCLE EVENTS CANNOT REACH BILLING" in caplog.text


# ------------------------------------------------------------------ lifespan durability gate

async def _resolve(monkeypatch, *, refuse):
    import ab0t_quota.billing.outbox as outbox_mod
    from ab0t_quota.billing.lifecycle import LifecycleEmitter
    from ab0t_quota.setup import _resolve_outbox_durability

    async def not_durable(redis, confirmed=False):
        return False, "test: not durable"

    monkeypatch.setattr(outbox_mod, "check_redis_outbox_durability", not_durable)
    app = FastAPI()
    em = LifecycleEmitter(outbox_enabled=True)
    cfg = {"outbox": {"store": "redis"}}
    await _resolve_outbox_durability(app, em, redis=fakeredis.aioredis.FakeRedis(), config=cfg,
                                     storage={}, enable_paid=True, refuse_if_not_durable=refuse)
    return app, em


@pytest.mark.asyncio
async def test_auto_wired_emitter_without_durable_outbox_turns_billing_off_loudly(monkeypatch, caplog):
    with caplog.at_level(logging.ERROR, logger="ab0t_quota.setup"):
        app, em = await _resolve(monkeypatch, refuse=False)
    assert em.billing_status().startswith("OFF")
    assert app.state.quota_capabilities["billing"].startswith("OFF")
    assert "LIFECYCLE BILLING OFF" in caplog.text and "billing_integration.lifecycle=false" in caplog.text
    from ab0t_quota.billing.meter import MeterConfigError, ResourceMeter
    from ab0t_quota.billing.testing import FakeBilling
    with pytest.raises(MeterConfigError, match="OFF"):
        ResourceMeter(billing=FakeBilling(), emitter=em, allow_missing_topic=True)


@pytest.mark.asyncio
async def test_control_explicit_emitter_still_refuses_to_start(monkeypatch):
    with pytest.raises(RuntimeError, match="NO durable outbox"):
        await _resolve(monkeypatch, refuse=True)


# ------------------------------------------------------------------ the same, through the lifespan
# Same hermetic shape as tests/test_http_pool_slot_leak_20261113.py (fakeredis, mesh URLs on a
# closed loopback port, Redis outbox, no DynamoDB self-provision). Proves the lifespan passes the
# auto-wired flag to the durability gate — not just that the gate honours it.

_CLOSED_LOCAL_PORT = "http://127.0.0.1:9"


def _lifespan_boot(tmp_path, monkeypatch, cfg):
    import ab0t_quota.billing.outbox as outbox_mod
    from fastapi.testclient import TestClient
    from ab0t_quota import setup_quota

    async def not_durable(redis, confirmed=False):
        return False, "test: not durable"

    for name in ENV:
        monkeypatch.delenv(name, raising=False)
    mesh_env._reset_warnings_for_tests()
    monkeypatch.setattr(outbox_mod, "check_redis_outbox_durability", not_durable)
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "k-billing")
    monkeypatch.setenv("BILLING_SERVICE_URL", _CLOSED_LOCAL_PORT)
    monkeypatch.setenv("PAYMENT_SERVICE_URL", _CLOSED_LOCAL_PORT)
    monkeypatch.setenv("AB0T_SERVICE_NAME", "test-svc")
    cfg = dict(cfg)
    cfg["activations"] = {"store": "redis"}
    p = tmp_path / "quota-config.json"
    p.write_text(json.dumps(cfg))
    monkeypatch.setenv("QUOTA_CONFIG_PATH", str(p))
    r = fakeredis.aioredis.FakeRedis()
    app = FastAPI()
    with patch("redis.asyncio.Redis.from_url", side_effect=lambda *a, **kw: r):
        setup_quota(app, enable_paid=True)
        with TestClient(app):
            pass
    return app


def test_lifespan_auto_wired_emitter_starts_with_billing_off(tmp_path, monkeypatch):
    app = _lifespan_boot(tmp_path, monkeypatch, _config())
    assert app.state.quota_emitter_auto_wired is True
    assert app.state.quota_emitter.billing_status().startswith("OFF")
    assert app.state.quota_capabilities["billing"].startswith("OFF")


def test_lifespan_control_explicit_emitter_refuses_to_start(tmp_path, monkeypatch):
    # The startup failure may surface as the RuntimeError itself or wrapped by the test client's
    # task group, depending on the starlette/anyio version — accept either, require the message.
    with pytest.raises(Exception) as ei:
        _lifespan_boot(tmp_path, monkeypatch, _config(cost_resource_key="thing.concurrent"))
    text = repr(ei.value) + "".join(repr(e) for e in getattr(ei.value, "exceptions", ()))
    assert "NO durable outbox" in text, text
