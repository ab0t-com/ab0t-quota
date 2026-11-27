"""ab0t_quota.billing — Drop-in billing & payment proxy for mesh services.

Mount all billing, payment, checkout, and webhook routes with one call:

    from ab0t_quota.billing import create_billing_router

    app.include_router(create_billing_router(
        payment_url="http://payment:8005",
        payment_api_key="ab0t_sk_live_...",
        billing_url="http://billing:8002",
        billing_api_key="ab0t_sk_live_...",
        consumer_org_id="...",
    ))

Provides 20 routes: plans, checkout (auth + anonymous), portal, top-up,
subscriptions, invoices, payment methods, billing balance/usage/transactions,
webhook forwarding, and post-checkout processing with defense-in-depth.

Requires: pip install ab0t-quota[billing]
"""

from __future__ import annotations

from .clients import (
    PaymentServiceClient, PaymentServiceError, BillingServiceClient, BillingServiceError, RefundOutcome,
    ReserveOutcome, ReserveResult, CommitOutcome, CommitResult,
)
from .models import RecordUsageRequest, UsageMetadata
# 0.7.0: exact money helpers (ab0t_quota.money) — amounts are Decimals, never floats.
from ..money import MoneyError, cost_for, format_money, parse_money, to_money
from .lifecycle import LifecycleDependencyError, LifecycleEmitter
from .funds_events import (
    DispatchResult,
    FundsEvent,
    FundsEventDispatcher,
    FundsEventKind,
    InMemoryEventDedup,
    parse_funds_event,
)
from .meter import (
    InsufficientFundsError,
    MeterConfigError,
    MeterStateError,
    MeteredRun,
    ReservationLimitedError,
    ResourceMeter,
)
from .budget import BudgetChecker, PricingAmbiguousError, PricingNotDeclaredError
from .heartbeat import HeartbeatMonitor
from .config import load_pricing
from .auth_helpers import (
    make_reader_dep,
    make_admin_dep,
    DEFAULT_READER_PERMISSIONS,
    DEFAULT_ADMIN_PERMISSIONS,
)


def create_billing_router(**kwargs):
    """Create a FastAPI router with all billing & payment proxy routes.

    Lazy-imported to avoid requiring jinja2 at module level.
    See router.py for full parameter docs.
    """
    from .router import create_billing_router as _create
    return _create(**kwargs)


__all__ = [
    "create_billing_router",
    "PaymentServiceClient",
    "PaymentServiceError",
    "BillingServiceClient",
    "BillingServiceError",
    "RefundOutcome",
    "ReserveOutcome",
    "ReserveResult",
    "CommitOutcome",
    "CommitResult",
    "ResourceMeter",
    "MeteredRun",
    "MeterConfigError",
    "MeterStateError",
    "InsufficientFundsError",
    "ReservationLimitedError",
    "FundsEvent",
    "FundsEventKind",
    "FundsEventDispatcher",
    "DispatchResult",
    "InMemoryEventDedup",
    "parse_funds_event",
    "RecordUsageRequest",
    "UsageMetadata",
    "MoneyError",
    "cost_for",
    "format_money",
    "parse_money",
    "to_money",
    "LifecycleEmitter",
    "LifecycleDependencyError",
    "BudgetChecker",
    "PricingAmbiguousError",
    "PricingNotDeclaredError",
    "HeartbeatMonitor",
    "load_pricing",
    "make_reader_dep",
    "make_admin_dep",
    "DEFAULT_READER_PERMISSIONS",
    "DEFAULT_ADMIN_PERMISSIONS",
]
