"""Packaging probe — run INSIDE a fresh virtualenv that installed ``ab0t-quota[<extra>]``.

``scripts/packaging-gate.sh`` builds the wheel, installs it into one fresh venv per install shape
(``none`` = no extra, ``billing``, ``all``) and runs this file there. It proves that what the
package DECLARES is enough for what the code IMPORTS — the class that shipped in 0.6.10 (``httpx``
imported by ``import ab0t_quota`` but declared only in extras; ``boto3`` used by the SNS lifecycle
transport but missing from ``[billing]``). Every check constructs real objects; none opens a
network connection (Redis and boto3 clients are lazy).

Usage (inside the venv):   python scripts/packaging_probe.py none|billing|all
Exit: 0 = every check passed · 1 = a check failed (each failure printed with its error).

Also importable: ``run(extra) -> list[str]`` returns the failures (used by the library's tests).
"""

from __future__ import annotations

import importlib
import os
import sys
import traceback
from typing import Callable, List

EXTRAS = ("none", "billing", "all")
_TOPIC = "arn:aws:sns:us-east-1:000000000000:packaging-gate"


def _core() -> None:
    import ab0t_quota
    from redis.asyncio import Redis
    from ab0t_quota import QuotaEngine, StaticTierProvider
    from ab0t_quota.models.core import CounterType, ResourceDef, TierConfig, TierLimits
    from ab0t_quota.registry import ResourceRegistry

    assert ab0t_quota.__version__, "ab0t_quota.__version__ is empty"
    reg = ResourceRegistry()
    reg.register(ResourceDef(service="gate", resource_key="gate.calls", display_name="Calls",
                             counter_type=CounterType.GAUGE, unit="calls"))
    QuotaEngine(redis=Redis.from_url("redis://127.0.0.1:1/0"),          # lazy: never connects here
                tier_provider=StaticTierProvider({}, default_tier="free"), registry=reg,
                tiers={"free": TierConfig(tier_id="free", display_name="Free",
                                          limits={"gate.calls": TierLimits(limit=1)})})


def _money() -> None:
    from decimal import Decimal
    from ab0t_quota.money import cost_for
    got = cost_for("0.000061", 60)
    assert got == Decimal("0.000002"), f"cost_for(0.000061/h, 60 s) = {got}, want 0.000002 (ROUND_UP)"


def _billing_meter_over_sns() -> None:
    """The 0.6.10 defect, directly: a meter on an emitter with an SNS topic needs boto3."""
    os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")
    from ab0t_quota.billing import LifecycleEmitter, ResourceMeter
    from ab0t_quota.billing.testing import FakeBilling
    emitter = LifecycleEmitter(sns_topic_arn=_TOPIC, aws_region="us-east-1")
    assert emitter.transport == "sns", f"transport = {emitter.transport}"
    assert emitter._get_client() is not None, "the SNS client did not build"   # boto3.client("sns")
    ResourceMeter(billing=FakeBilling({"org-1": "5"}), emitter=emitter)


def _billing_router_deps() -> None:
    for name in ("ab0t_quota.billing.router", "jinja2", "stripe", "structlog", "httpx"):
        importlib.import_module(name)


def _all_dynamo() -> None:
    importlib.import_module("aioboto3")


def _none_refuses_sns_loudly() -> None:
    """Core-only install: an SNS topic must be REFUSED at construction (not dropped at publish)."""
    try:
        import boto3  # noqa: F401
    except ImportError:
        pass
    else:
        return  # boto3 happens to be present (another package pulled it in) — nothing to prove
    from ab0t_quota.billing import LifecycleDependencyError, LifecycleEmitter
    try:
        LifecycleEmitter(sns_topic_arn=_TOPIC)
    except LifecycleDependencyError:
        return
    raise AssertionError("LifecycleEmitter accepted an SNS topic without boto3 (events would be lost)")


CHECKS = {
    "none": [("import ab0t_quota + construct QuotaEngine", _core),
             ("exact money (ROUND_UP)", _money),
             ("SNS topic without boto3 is refused at construction", _none_refuses_sns_loudly)],
    "billing": [("import ab0t_quota + construct QuotaEngine", _core),
                ("exact money (ROUND_UP)", _money),
                ("ResourceMeter on an SNS LifecycleEmitter (boto3)", _billing_meter_over_sns),
                ("billing router + its dependencies import", _billing_router_deps)],
    "all": [("import ab0t_quota + construct QuotaEngine", _core),
            ("exact money (ROUND_UP)", _money),
            ("ResourceMeter on an SNS LifecycleEmitter (boto3)", _billing_meter_over_sns),
            ("billing router + its dependencies import", _billing_router_deps),
            ("DynamoDB persistence dependency (aioboto3) imports", _all_dynamo)],
}


def run(extra: str) -> List[str]:
    """Run the checks for ``extra``; return one line per failure (empty = all passed)."""
    if extra not in CHECKS:
        raise ValueError(f"extra must be one of {EXTRAS}, got {extra!r}")
    failures: List[str] = []
    for name, fn in CHECKS[extra]:
        fn_: Callable[[], None] = fn
        try:
            fn_()
        except BaseException as e:  # noqa: BLE001 — report every failure, including ImportError
            failures.append(f"{name}: {type(e).__name__}: {e}")
            traceback.print_exc()
        else:
            print(f"ok   [{extra}] {name}")
    return failures


def main(argv: List[str]) -> int:
    if len(argv) != 2 or argv[1] not in EXTRAS:
        print(f"usage: {argv[0]} {'|'.join(EXTRAS)}", file=sys.stderr)
        return 2
    failures = run(argv[1])
    for line in failures:
        print(f"FAIL [{argv[1]}] {line}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
