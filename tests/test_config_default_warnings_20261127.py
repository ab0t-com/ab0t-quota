"""0.7.1 — name, at startup, the two config keys the Go library used to default differently.

`enforcement.enabled` and a tier's `credit_grant.reset_on_downgrade`, when a config omits them, are TRUE in
this library (unchanged) and, since ab0t-quota-go v0.3.0, in the Go library too (it used false). This
library's behaviour does not change; it warns with the exact text the Go library prints (shared vectors
tests/config_default_warnings_golden_20261127.json, also read by the Go test suite, including the
`effective` values both libraries must run with).

RED before 0.7.1: default_divergence_warnings / the message constants do not exist; setup_quota is silent.
Run: .venv/bin/python -m pytest -q -p no:cacheprovider tests/test_config_default_warnings_20261127.py
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from ab0t_quota import config_schema as cs
from ab0t_quota.config import load_tiers

GOLDEN = json.loads((Path(__file__).parent / "config_default_warnings_golden_20261127.json").read_text())


def _expected(tokens):
    out = []
    for t in tokens:
        if t == "enforcement":
            out.append(GOLDEN["enforcement_enabled_unset"])
        else:
            out.append(GOLDEN["reset_on_downgrade_unset_template"].replace("{tier_id}", t.split(":", 1)[1]))
    return out


def test_the_texts_are_the_shared_ones():
    assert cs.ENFORCEMENT_ENABLED_UNSET_WARNING == GOLDEN["enforcement_enabled_unset"]
    assert cs.reset_on_downgrade_unset_warning("pro") == \
        GOLDEN["reset_on_downgrade_unset_template"].replace("{tier_id}", "pro")


@pytest.mark.parametrize("case", GOLDEN["cases"], ids=[c["name"] for c in GOLDEN["cases"]])
def test_warnings_match_the_shared_vectors(case):
    assert cs.default_divergence_warnings(case["config"]) == _expected(case["warnings"])


@pytest.mark.parametrize("case", GOLDEN["cases"], ids=[c["name"] for c in GOLDEN["cases"]])
def test_this_library_runs_the_shared_effective_values(case):
    """The values Python runs with are the vectors' `effective` (the same ones the Go library must load)."""
    cfg = case["config"]
    assert (cfg.get("enforcement") or {}).get("enabled", True) is case["effective"]["enforcement_enabled"]
    tiers = load_tiers(cfg)
    for tier_id, want in case["effective"]["reset_on_downgrade"].items():
        assert tiers[tier_id].credit_grant.reset_on_downgrade is want


def test_setup_logs_each_warning_at_startup():
    src = (Path(cs.__file__).parent / "setup.py").read_text()
    i = src.index("from .config_schema import default_divergence_warnings")
    assert "for _msg in default_divergence_warnings(config):" in src[i:i + 200]
    assert 'logger.warning("%s", _msg)' in src[i:i + 260]
