"""The release packaging gate (0.7.0): scripts/packaging-gate.sh + scripts/packaging_probe.py.

The gate builds the wheel and installs it into a FRESH venv per install shape (none / billing / all),
then runs the probe inside each — the only check that sees what a client's install actually has
(0.6.10 passed every test in a full dev venv and shipped httpx / boto3 undeclared). The gate itself
needs a package index, so it runs at release time; these tests pin the pieces that can be checked
here, with no install and no network:

  * the probe's checks pass in this environment for every shape it can (it is a working probe);
  * CONTROL: with boto3 made unimportable the probe FAILS the billing shape (it catches the 0.6.10
    defect) and the none-shape refusal check PASSES (the emitter refuses loudly);
  * the gate covers the three shapes, runs the probe from outside the source tree, builds from the
    committed tree; pre-publish runs it when a tag is published; both scripts parse (bash -n).
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "scripts" / "packaging-gate.sh"
PRE_PUBLISH = ROOT / "scripts" / "pre-publish.sh"
PROBE_PATH = ROOT / "scripts" / "packaging_probe.py"


def _probe():
    spec = importlib.util.spec_from_file_location("ab0t_quota_packaging_probe", PROBE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.delenv("AB0T_MESH_SNS_LIFECYCLE_TOPIC_ARN", raising=False)
    return _probe()


def test_probe_declares_exactly_the_three_install_shapes(probe):
    assert tuple(probe.CHECKS) == probe.EXTRAS == ("none", "billing", "all")


@pytest.mark.parametrize("shape", ["none", "billing"])
def test_probe_passes_in_a_complete_environment(probe, shape):
    pytest.importorskip("boto3")
    assert probe.run(shape) == []


def test_probe_all_shape_passes_when_aioboto3_is_installed(probe):
    pytest.importorskip("aioboto3")
    assert probe.run("all") == []


def test_control_probe_catches_the_0_6_10_boto3_defect(probe, monkeypatch):
    """Without boto3 the billing shape must FAIL (the meter-over-SNS check), and the none shape's
    refusal check must PASS (an SNS topic is refused at construction)."""
    monkeypatch.setitem(sys.modules, "boto3", None)
    failures = probe.run("billing")
    assert any("SNS" in f and "LifecycleDependencyError" in f for f in failures), failures
    assert probe.run("none") == []


def test_probe_cli_usage_error(probe):
    assert probe.main(["packaging_probe.py"]) == 2
    assert probe.main(["packaging_probe.py", "dynamo"]) == 2


def test_gate_covers_every_shape_and_installs_extras():
    text = GATE.read_text()
    assert re.search(r'PACKAGING_GATE_EXTRAS:-none billing all', text)
    assert '"${WHEEL}[${shape}]"' in text                       # billing / all install the extra
    assert "git archive --format=tar HEAD" in text               # what a tag ships, not the dev tree
    assert 'cd "$GATE_DIR"' in text                              # import resolves to the INSTALLED wheel
    assert "scripts/packaging_probe.py" in text


def test_pre_publish_runs_the_gate_when_a_tag_is_published():
    text = PRE_PUBLISH.read_text()
    assert "bash scripts/packaging-gate.sh" in text
    block = text[text.index("10. Packaging gate"):]
    assert 'PRE_PUBLISH_TAG:-' in block and 'PACKAGING_GATE:-' in block
    assert "err " in block                                       # a failure BLOCKS (counts as an error)


@pytest.mark.parametrize("script", [GATE, PRE_PUBLISH])
def test_scripts_parse(script):
    subprocess.run(["bash", "-n", str(script)], check=True)
