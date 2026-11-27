"""Packaging: what an install brings must cover what the code imports (0.7.0).

THE GAP (0.6.10, released). A client that installed ``ab0t-quota[billing]`` and metered over SNS
lost every lifecycle event: the SNS client is ``boto3``, imported by the lifecycle emitter on the
first publish, and ``boto3`` came only with ``[dynamo]`` / ``[all]``. Each event failed with a
WARNING (``heartbeat emit failed … No module named 'boto3'``) and nothing reached billing. The same
class bit ``import ab0t_quota`` itself: ``httpx`` was imported at the top of the package but
declared only in extras.

THE CONTRACT pinned here — a STATIC check of ``pyproject.toml`` against the source (no install, no
network):
  * every third-party module imported (at module level, unguarded) when ``import ab0t_quota`` runs
    is a CORE dependency;
  * every one imported by ``import ab0t_quota.billing``, plus what the SNS transport imports, is a
    core dependency or in the ``billing`` extra; ``all`` covers ``billing``;
  * the emitter REFUSES at construction (``LifecycleDependencyError``) when an SNS topic is
    configured and ``boto3`` cannot be imported — never a silent loss at publish time;
  * controls: the 0.6.10 declarations FAIL the same checks, so the checks can fail.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "ab0t_quota"
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
CORE = PYPROJECT["project"]["dependencies"]
EXTRAS = PYPROJECT["project"]["optional-dependencies"]

# An import name that is not its distribution's name, or that arrives with another declared
# distribution (starlette is FastAPI's own dependency — FastAPI is built on it).
_IMPORT_TO_DIST = {"starlette": "fastapi", "yaml": "pyyaml"}

# Exactly what 0.6.10 declared (the controls).
_CORE_0_6_10 = ["redis>=5.0", "pydantic>=2.0", "fastapi>=0.100"]
_BILLING_0_6_10 = ["httpx>=0.24", "jinja2>=3.0", "stripe>=7,<8", "structlog>=23.1"]

_GUARD_EXCEPTIONS = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}


# ----------------------------------------------------------------------------- helpers
def _dist_names(requirements) -> set:
    """Normalized distribution names of requirement strings ("boto3>=1.28" -> "boto3")."""
    out = set()
    for req in requirements:
        m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", req)
        assert m, f"unreadable requirement {req!r}"
        out.add(re.sub(r"[-_.]+", "-", m.group(1)).lower())
    return out


def _dist_of(import_name: str) -> str:
    return re.sub(r"[-_.]+", "-", _IMPORT_TO_DIST.get(import_name, import_name)).lower()


def _uncovered(import_names, requirements) -> set:
    declared = _dist_names(requirements)
    return {name for name in import_names if _dist_of(name) not in declared}


def _module_file(module: str):
    path = ROOT.joinpath(*module.split("."))
    if (path / "__init__.py").is_file():
        return path / "__init__.py"
    if path.with_suffix(".py").is_file():
        return path.with_suffix(".py")
    return None


def _is_guarded(node: ast.Try) -> bool:
    """A try whose handler catches ImportError (or broader): its imports are optional."""
    for handler in node.handlers:
        if handler.type is None:
            return True
        types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        if any(isinstance(t, ast.Name) and t.id in _GUARD_EXCEPTIONS for t in types):
            return True
    return False


def _module_level_imports(tree: ast.Module) -> list:
    """Imports that run when the module is imported: module level, inside if/else and unguarded
    try bodies; not inside functions/classes, not under ``if TYPE_CHECKING``."""
    found: list = []

    def visit(body):
        for node in body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                found.append(node)
            elif isinstance(node, ast.If):
                if isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
                    continue
                visit(node.body)
                visit(node.orelse)
            elif isinstance(node, ast.Try) and not _is_guarded(node):
                visit(node.body)
                visit(node.finalbody)

    visit(tree.body)
    return found


def _third_party_imports(start: str) -> dict:
    """{third-party top-level name: [importing modules]} for everything ``import <start>`` runs,
    following the package's own imports transitively."""
    stdlib = set(sys.stdlib_module_names)
    seen: set = set()
    third: dict = {}

    def note(name: str, module: str):
        top = name.split(".")[0]
        if top not in stdlib and top != "ab0t_quota":
            third.setdefault(top, []).append(module)

    def walk(module: str):
        if module in seen:
            return
        path = _module_file(module)
        if path is None:
            return
        seen.add(module)
        package = module if path.name == "__init__.py" else module.rsplit(".", 1)[0]
        # importing a submodule runs its parent packages' __init__ first
        if "." in module:
            walk(module.rsplit(".", 1)[0])
        for node in _module_level_imports(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] == "ab0t_quota":
                        walk(alias.name)
                    else:
                        note(alias.name, module)
                continue
            if node.level:
                parts = package.split(".")
                parts = parts[: len(parts) - (node.level - 1)]
                target = ".".join(parts + ([node.module] if node.module else []))
            else:
                target = node.module
            if target.split(".")[0] == "ab0t_quota":
                walk(target)
                for alias in node.names:       # "from .pkg import submodule"
                    walk(f"{target}.{alias.name}")
            else:
                note(target, module)

    walk(start)
    assert seen, f"the scan found no module for {start!r}"
    return third


def _sns_transport_imports() -> set:
    """Third-party names the SNS transport imports — inside LifecycleEmitter._get_client (the
    publisher's client) and the construction-time dependency check."""
    tree = ast.parse((PKG / "billing" / "lifecycle.py").read_text())
    names: set = set()
    wanted = {"_get_client", "_boto3_import_error"}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            wanted.discard(node.name)
            for inner in ast.walk(node):
                if isinstance(inner, ast.Import):
                    names.update(a.name.split(".")[0] for a in inner.names)
                elif isinstance(inner, ast.ImportFrom) and not inner.level and inner.module:
                    names.add(inner.module.split(".")[0])
    assert not wanted, f"lifecycle.py no longer defines {sorted(wanted)} — update this test"
    return names - set(sys.stdlib_module_names)


# ----------------------------------------------------------------------------- the checks
def test_import_ab0t_quota_needs_only_core_dependencies():
    imports = _third_party_imports("ab0t_quota")
    # control: the scan sees the package's real top-level dependencies
    assert {"redis", "pydantic", "fastapi", "httpx"} <= set(imports), sorted(imports)
    missing = _uncovered(imports, CORE)
    assert not missing, {name: imports[name] for name in missing}


def test_billing_extra_covers_the_billing_package_and_the_sns_transport():
    imports = set(_third_party_imports("ab0t_quota.billing")) | _sns_transport_imports()
    missing = _uncovered(imports, CORE + EXTRAS["billing"])
    assert not missing, f"imported by ab0t_quota.billing / the SNS transport but not in core or [billing]: {missing}"


def test_sns_transport_imports_boto3_and_the_billing_extra_declares_it():
    assert "boto3" in _sns_transport_imports()       # control: the scan finds the SNS client
    assert "boto3" in _dist_names(EXTRAS["billing"])
    assert "boto3" in _dist_names(EXTRAS["all"])


def test_all_extra_covers_the_billing_extra():
    assert _dist_names(EXTRAS["billing"]) <= _dist_names(EXTRAS["all"]) | _dist_names(CORE)


def test_control_the_0_6_10_declarations_fail_these_checks():
    """The checks above can fail: 0.6.10's billing extra misses boto3 (the SNS transport) and its
    core misses httpx (imported by ``import ab0t_quota``)."""
    assert _uncovered(_sns_transport_imports(), _CORE_0_6_10 + _BILLING_0_6_10) == {"boto3"}
    assert "httpx" in _uncovered(_third_party_imports("ab0t_quota"), _CORE_0_6_10)


def test_control_the_scanner_ignores_guarded_and_function_level_imports():
    tree = ast.parse(
        "import os\n"
        "try:\n    import structlog\nexcept ImportError:\n    structlog = None\n"
        "try:\n    import needed_pkg\nfinally:\n    pass\n"
        "if TYPE_CHECKING:\n    import typing_only\n"
        "def f():\n    import lazy_pkg\n")
    names = {a.name for n in _module_level_imports(tree) for a in n.names}
    assert names == {"os", "needed_pkg"}


# ----------------------------------------------------------------------------- loud refusal
_TOPIC = "arn:aws:sns:us-east-1:123456789012:resource-lifecycle"


@pytest.fixture
def no_topic_env(monkeypatch):
    monkeypatch.delenv("AB0T_MESH_SNS_LIFECYCLE_TOPIC_ARN", raising=False)
    monkeypatch.delenv("SNS_LIFECYCLE_TOPIC_ARN", raising=False)


def test_emitter_refuses_an_sns_topic_without_boto3(monkeypatch, no_topic_env):
    from ab0t_quota.billing import LifecycleDependencyError
    from ab0t_quota.billing.lifecycle import LifecycleEmitter
    monkeypatch.setitem(sys.modules, "boto3", None)     # `import boto3` -> ImportError
    with pytest.raises(LifecycleDependencyError) as ei:
        LifecycleEmitter(sns_topic_arn=_TOPIC)
    message = str(ei.value)
    assert "boto3" in message and "ab0t-quota[billing]" in message and 'transport="https"' in message


def test_control_emitter_without_boto3_is_fine_when_sns_is_not_used(monkeypatch, no_topic_env):
    from ab0t_quota.billing.lifecycle import LifecycleEmitter
    monkeypatch.setitem(sys.modules, "boto3", None)

    class _Billing:
        async def post_lifecycle_event(self, org_id, event):
            return {"accepted": True}

    assert LifecycleEmitter().transport == "none"                                  # no topic
    assert LifecycleEmitter(settlement_client=_Billing()).transport == "https"     # HTTPS intake
    forced = LifecycleEmitter(sns_topic_arn=_TOPIC, transport="https", settlement_client=_Billing())
    assert forced.transport == "https"


def test_control_emitter_with_boto3_and_a_topic_constructs(no_topic_env):
    pytest.importorskip("boto3")
    from ab0t_quota.billing.lifecycle import LifecycleEmitter
    assert LifecycleEmitter(sns_topic_arn=_TOPIC).transport == "sns"
