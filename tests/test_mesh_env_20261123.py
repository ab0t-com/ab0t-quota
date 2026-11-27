"""0.7.0 — one family of billing / payment env names: the ones `authsetup connect` prints.

    key   <SVC>_SERVICE_API_KEY  >  AB0T_MESH_<SVC>_API_KEY (deprecated)  >  AB0T_MESH_API_KEY
    URL   <SVC>_SERVICE_URL      >  AB0T_MESH_<SVC>_URL (deprecated)      >  built-in default

Pinned: precedence in every cell, ONE deprecation warning per process per name (naming the
canonical replacement), ONE conflict warning when both are set and differ, "" == unset, values
never logged, and the library's real read sites (`_mesh_url`, `_wire_paid_tier_sync`'s keys) use it.
"""

import logging

import pytest

from ab0t_quota import mesh_env
from ab0t_quota.mesh_env import resolve_service_api_key, resolve_service_url, service_api_key

ALL = ("BILLING_SERVICE_URL", "BILLING_SERVICE_API_KEY", "PAYMENT_SERVICE_URL",
       "PAYMENT_SERVICE_API_KEY", "AB0T_MESH_BILLING_URL", "AB0T_MESH_BILLING_API_KEY",
       "AB0T_MESH_PAYMENT_URL", "AB0T_MESH_PAYMENT_API_KEY", "AB0T_MESH_API_KEY")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ALL:
        monkeypatch.delenv(name, raising=False)
    mesh_env._reset_warnings_for_tests()
    yield
    mesh_env._reset_warnings_for_tests()


def _warnings(caplog):
    return [r for r in caplog.records if r.name == "ab0t_quota.mesh_env" and r.levelno == logging.WARNING]


def test_names_match_what_authsetup_connect_prints():
    """The contract the Go library mirrors (same source: the CLI's printed env block)."""
    assert mesh_env.CANONICAL_ENV == {
        "billing": ("BILLING_SERVICE_URL", "BILLING_SERVICE_API_KEY"),
        "payment": ("PAYMENT_SERVICE_URL", "PAYMENT_SERVICE_API_KEY"),
    }
    assert mesh_env.DEPRECATED_ENV == {
        "billing": ("AB0T_MESH_BILLING_URL", "AB0T_MESH_BILLING_API_KEY"),
        "payment": ("AB0T_MESH_PAYMENT_URL", "AB0T_MESH_PAYMENT_API_KEY"),
    }


@pytest.mark.parametrize("svc,canonical,deprecated", [
    ("billing", "BILLING_SERVICE_API_KEY", "AB0T_MESH_BILLING_API_KEY"),
    ("payment", "PAYMENT_SERVICE_API_KEY", "AB0T_MESH_PAYMENT_API_KEY"),
])
def test_key_precedence(monkeypatch, caplog, svc, canonical, deprecated):
    caplog.set_level(logging.WARNING, logger="ab0t_quota.mesh_env")
    assert resolve_service_api_key(svc) == ("", None)          # nothing set
    monkeypatch.setenv("AB0T_MESH_API_KEY", "shared")
    assert resolve_service_api_key(svc) == ("shared", "AB0T_MESH_API_KEY")
    assert _warnings(caplog) == [], "the shared credential is NOT deprecated"
    monkeypatch.setenv(deprecated, "old")
    assert resolve_service_api_key(svc) == ("old", deprecated)
    monkeypatch.setenv(canonical, "new")
    assert resolve_service_api_key(svc) == ("new", canonical)
    assert service_api_key(svc) == "new"


def test_deprecated_name_warns_once_per_process_naming_the_replacement(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="ab0t_quota.mesh_env")
    monkeypatch.setenv("AB0T_MESH_BILLING_API_KEY", "old-secret-value")
    for _ in range(3):
        assert service_api_key("billing") == "old-secret-value"
    w = _warnings(caplog)
    assert len(w) == 1, [r.getMessage() for r in w]
    msg = w[0].getMessage()
    assert "AB0T_MESH_BILLING_API_KEY" in msg and "BILLING_SERVICE_API_KEY" in msg
    assert "old-secret-value" not in caplog.text, "a key value was logged"


def test_conflict_uses_canonical_and_warns_once(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="ab0t_quota.mesh_env")
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "new-k")
    monkeypatch.setenv("AB0T_MESH_BILLING_API_KEY", "old-k")
    for _ in range(2):
        assert service_api_key("billing") == "new-k"
    w = _warnings(caplog)
    assert len(w) == 1 and "BOTH set" in w[0].getMessage()
    assert "new-k" not in caplog.text and "old-k" not in caplog.text


def test_control_equal_values_are_not_a_conflict(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="ab0t_quota.mesh_env")
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "same")
    monkeypatch.setenv("AB0T_MESH_BILLING_API_KEY", "same")
    assert service_api_key("billing") == "same"
    assert _warnings(caplog) == []


def test_empty_string_is_unset(monkeypatch):
    """Compose files commonly render `${BILLING_SERVICE_API_KEY:-}` as ''."""
    monkeypatch.setenv("BILLING_SERVICE_API_KEY", "")
    monkeypatch.setenv("AB0T_MESH_API_KEY", "shared")
    assert service_api_key("billing") == "shared"
    monkeypatch.setenv("BILLING_SERVICE_URL", "")
    assert resolve_service_url("billing", None) == (None, None)


def test_url_precedence_through_the_real_read_site(monkeypatch, caplog):
    from ab0t_quota.setup import _mesh_url, _MESH_DEFAULTS
    caplog.set_level(logging.WARNING, logger="ab0t_quota.mesh_env")
    assert _mesh_url("billing") == _MESH_DEFAULTS["billing"]
    monkeypatch.setenv("AB0T_MESH_BILLING_URL", "http://127.0.0.1:18002")
    assert _mesh_url("billing") == "http://127.0.0.1:18002"
    assert any("BILLING_SERVICE_URL" in r.getMessage() for r in _warnings(caplog))
    monkeypatch.setenv("BILLING_SERVICE_URL", "http://127.0.0.1:28002")
    assert _mesh_url("billing") == "http://127.0.0.1:28002"
    monkeypatch.setenv("PAYMENT_SERVICE_URL", "http://127.0.0.1:28005")
    assert _mesh_url("payment") == "http://127.0.0.1:28005"


def test_paid_wiring_reads_the_canonical_keys(monkeypatch):
    """The paid surface must use the resolver — not a private copy of the old names."""
    import inspect
    from ab0t_quota import setup
    src = inspect.getsource(setup._wire_paid_tier_sync)
    assert 'service_api_key("billing")' in src and 'service_api_key("payment")' in src
    assert 'os.getenv("AB0T_MESH_BILLING_API_KEY"' not in inspect.getsource(setup), \
        "a read site bypasses the one env-name resolver"


def test_unknown_service_url_keeps_the_legacy_only_path(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="ab0t_quota.mesh_env")
    assert resolve_service_url("audit", "http://127.0.0.1:9") == ("http://127.0.0.1:9", "AB0T_MESH_AUDIT_URL")
    assert _warnings(caplog) == [], "no canonical name exists for it, so nothing to point to"
    with pytest.raises(KeyError):
        resolve_service_api_key("audit")
