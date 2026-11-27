"""Run a metered resource against billing with one helper (0.6.10, additive).

The money path for anything that runs for a while (a sandbox, a browser, a GPU job) is four steps
that every client used to wire by hand — and each had a silent way to lose money:

    reserve  ->  resource.started  ->  resource.heartbeat (every few minutes)  ->  resource.stopped
                                                                           \\-> refund (never started)

`ResourceMeter` does all of it, and the right behaviour happens WITHOUT the client remembering it:

  * every heartbeat carries the hourly rate, the allocation fee and the start time, so billing keeps
    the hold funded to the running cost and tells you when funds run low or out (billing's funded
    hold engages only for heartbeats that carry both — an unpriced heartbeat is a silent TTL-only
    extension);
  * heartbeats are scheduled for you (default every 300 s);
  * reserve retries are idempotent (a fresh billing ``request_id`` per launch attempt, one same-id
    retry on 502/503/504);
  * leaving a ``session()`` block stops the run (billing commits) — or refunds it if it never
    started; ``close()`` does the same for long-lived resources;
  * ``billing.funds_low`` / ``billing.funds_exhausted`` reach your hooks through
    ``meter.handle_billing_event(message)`` with the matching run; with no hook they are logged loudly
    and recorded on ``run.funds_state`` (policy is yours; the library never stops anything itself);
  * a missing dependency fails at CONSTRUCTION (no billing client, no emitter, billing OFF, no way
    for events to reach billing — neither an SNS lifecycle topic nor the HTTPS intake), never as a
    silent drop at runtime;
  * a product's ``pricing.products.<product>.funding_sources`` (which of billing's buckets may pay)
    rides every reserve for that product (0.7.0).

Quick start (FastAPI, with setup_quota's emitter)::

    meter = ResourceMeter(billing=BillingServiceClient(url, key, service_name="my-svc"),
                          emitter=app.state.quota_emitter,
                          pricing=load_pricing("quota-config.json"),  # prices declared ONCE
                          on_funds_exhausted=stop_my_resource)      # your policy

    # a job whose lifetime is the block:
    async with meter.session(org_id=org, user_id=user, resource_id=job.id,
                             product="gpu_job") as run:
        await run_the_job()

    # a long-lived resource: reserve, provision, started; persist run.state() on your row
    run = await meter.reserve(org_id=..., user_id=..., resource_id=box.id,
                              product="vm", variant="large")
    try:
        await provision(box)
    except Exception:
        await run.abort()                    # refund: it never ran
        raise
    await run.started()
    box.billing_state = run.state()          # survive a restart: meter.resume(box.billing_state)
    ...
    await run.stop(reason="user_stopped")    # billing prices the lifetime and commits

What this does NOT do: price anything (billing owns the cost law; the only arithmetic here is the
hold ESTIMATE ``allocation_fee + hourly_rate * hold_hours``, the same sizing BudgetChecker uses), call
HTTP ``/commit`` (the stop event is the commit — billing's consumer records an unaffordable overrun as
debt instead of refusing it), or decide what happens at $0.

Heartbeats of a process that dies die with it. Persist ``run.state()`` and either ``resume()`` it at
boot or call ``meter.heartbeat(state)`` from a sweeper that reads your own resource table.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Optional, Union

from ..money import MoneyError, config_money, exact_money, round_money
from .clients import BillingServiceError, RefundOutcome, ReserveOutcome, validate_funding_sources
from .funds_events import (
    DispatchResult,
    FundsEvent,
    FundsEventDispatcher,
    _DEFAULT as _DEFAULT_DEDUP,
)

logger = logging.getLogger("ab0t_quota.billing.meter")

DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 300.0
#: billing's default HOLD_TOPUP_LOW_WATER_SECONDS: beats slower than this can let a hold drain
#: between top-ups, so a longer interval is allowed but logged.
BILLING_LOW_WATER_SECONDS = 1800.0
STATE_VERSION = 1

STATUS_RESERVED = "reserved"
STATUS_RUNNING = "running"
STATUS_STOPPED = "stopped"
STATUS_ABORTED = "aborted"

FUNDS_FUNDED = "funded"
FUNDS_LOW = "low"
FUNDS_EXHAUSTED = "exhausted"

_TRANSIENT_STATUSES = (502, 503, 504)

RunHook = Callable[[FundsEvent, Optional["MeteredRun"]], Union[None, Awaitable[None]]]


class MeterConfigError(ValueError):
    """The meter cannot meter: a required dependency or setting is missing. Raised at construction
    (or before any money moves), never as a silent drop later."""


class MeterStateError(RuntimeError):
    """An operation that does not fit the run's state (e.g. abort() on a running resource —
    that would refund runtime that happened; use stop())."""


class InsufficientFundsError(Exception):
    """Billing refused the hold (HTTP 402). Do not launch."""

    def __init__(self, *, org_id: str, estimated_cost: Decimal,
                 available_balance: Optional[Decimal], required_topup: Optional[Decimal]):
        self.org_id = org_id
        self.estimated_cost = estimated_cost
        self.available_balance = available_balance
        self.required_topup = required_topup
        super().__init__(f"insufficient funds for org {org_id}: hold {estimated_cost}, "
                         f"available {available_balance}")

    def to_api_error(self) -> dict:
        """The response body BudgetChecker already returns for a 402 (`budget_exceeded`),
        plus billing's `required_topup` when it sent one."""
        body = {
            "error": "budget_exceeded",
            "message": f"Insufficient budget (estimated ${self.estimated_cost})",
            "available_balance": str(self.available_balance) if self.available_balance is not None else None,
            "estimated_cost": str(self.estimated_cost),
        }
        if self.required_topup is not None:
            body["required_topup"] = str(self.required_topup)
        return body


class ReservationLimitedError(Exception):
    """Billing refused the hold with HTTP 429 (a daily/monthly cap, or the per-org reserve rate
    limit). `reason` is billing's error code when it sent one."""

    def __init__(self, *, org_id: str, reason: str):
        self.org_id = org_id
        self.reason = reason
        super().__init__(f"reservation limited for org {org_id}: {reason}")

    def to_api_error(self) -> dict:
        return {"error": self.reason, "message": "Usage limit reached for this organization"}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _decimal(name: str, value: Any) -> Decimal:
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise MeterConfigError(f"{name} must be a decimal amount, got {value!r}")
    if not out.is_finite():
        raise MeterConfigError(f"{name} must be finite, got {value!r}")
    return out


def _money(name: str, value: Any) -> Decimal:
    """A price/amount the meter will send (0.7.0): exact, at most 6 decimal places (Decimal, str
    or int; a float still works but is deprecated). Refused at reserve, before any money moves."""
    try:
        return exact_money(value, name=name)
    except MoneyError as e:
        raise MeterConfigError(str(e))


def _required(name: str, value: Any) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        raise MeterConfigError(f"{name} is required (blank given)")
    return text


async def _maybe_await(result: Any) -> None:
    if inspect.isawaitable(result):
        await result


class PriceBook:
    """Strict prices from quota-config.json's ``pricing`` section — same rules as the Go
    ``meter.PriceBook``. Build it with `strict_price_book`."""

    def __init__(self, products: Dict[str, Dict[str, Dict[str, Any]]],
                 funding_sources: Optional[Dict[str, list]] = None):
        self._products = products
        # 0.7.0: product -> the billing buckets that may pay for it (absent = all).
        self._funding_sources = dict(funding_sources or {})

    def products(self) -> list:
        return sorted(self._products)

    def funding_sources(self, product: str) -> Optional[list]:
        """The product's declared ``funding_sources`` (``pricing.products.<product>.funding_sources``),
        or None when it declares none (every bucket may pay)."""
        declared = self._funding_sources.get(product)
        return list(declared) if declared is not None else None

    def costs(self, product: str, variant: Optional[str] = None) -> tuple:
        """(hourly_rate, allocation_fee) as Decimals. A product with several variants needs the
        variant named, or exactly one variant marked ``default: true`` — never a silent first pick."""
        variants = self._products.get(product)
        if variants is None:
            raise MeterConfigError(f"pricing product {product!r} is not declared in pricing.products "
                                   f"(declared: {self.products()})")
        if variant:
            chosen = variants.get(variant)
            if chosen is None:
                raise MeterConfigError(f"pricing variant {product}:{variant} is not declared "
                                       f"(declared: {sorted(variants)})")
        elif len(variants) == 1:
            chosen = next(iter(variants.values()))
        else:
            defaults = [v for v in variants.values() if v.get("default") is True]
            if len(defaults) != 1:
                raise MeterConfigError(
                    f"pricing product {product!r} has {len(variants)} variants and {len(defaults)} marked "
                    f"default: true — name the variant, or mark exactly one default")
            chosen = defaults[0]
        # Validated exact (<= 6 decimal places) by strict_price_book; read the same way here.
        return (config_money(chosen["price_per_hour"], where=f"{product}.price_per_hour"),
                config_money(chosen["allocation_price"], where=f"{product}.allocation_price"))


def strict_price_book(pricing: Any) -> PriceBook:
    """A price lookup over quota-config.json's ``pricing`` section that REFUSES incomplete pricing
    up front: every declared variant must state ``price_per_hour`` (> 0) and
    ``allocation_price`` (>= 0; write 0 for none). (BudgetChecker fills a missing price with an
    invented $0.10/h / $0.01; the meter never uses that path.)"""
    if not isinstance(pricing, dict) or not isinstance(pricing.get("products"), dict) or not pricing["products"]:
        raise MeterConfigError(
            "pricing has no products (load_pricing() returns {} for a missing file or section) — "
            "declare pricing.products.<product>.variants.<variant>.{price_per_hour, allocation_price} "
            "in quota-config.json")
    problems = []
    funding: Dict[str, list] = {}
    for product_id, product in pricing["products"].items():
        # 0.7.0: which of billing's buckets may pay for this product — validated here, at
        # construction, so a typo can never silently widen (or empty) what pays.
        if isinstance(product, dict) and "funding_sources" in product:
            try:
                funding[product_id] = validate_funding_sources(
                    product["funding_sources"], where=f"{product_id}.funding_sources")
            except ValueError as e:
                problems.append(str(e))
        variants = (product or {}).get("variants") if isinstance(product, dict) else None
        if not isinstance(variants, dict) or not variants:
            problems.append(f"{product_id}: no variants")
            continue
        for variant_id, v in variants.items():
            v = v if isinstance(v, dict) else {}
            for name, minimum_exclusive in (("price_per_hour", True), ("allocation_price", False)):
                raw = v.get(name)
                if raw is None:
                    problems.append(f"{product_id}:{variant_id} missing {name}")
                    continue
                # 0.7.0: exact or refused — more than 6 decimal places (or a JSON number a double
                # cannot carry exactly) is a load error, never a silently rounded price.
                try:
                    value = config_money(raw, where=f"{product_id}:{variant_id} {name}")
                except MoneyError as e:
                    problems.append(str(e) if e.kind == "precision" or e.kind == "range"
                                    else f"{product_id}:{variant_id} {name}={raw!r} is not a number")
                    continue
                if not value.is_finite() or value < 0 or (minimum_exclusive and value == 0):
                    problems.append(f"{product_id}:{variant_id} {name}={raw!r} is not allowed")
    if problems:
        raise MeterConfigError("pricing.products is incomplete — a variant without a price would be "
                               "reserved and billed at a number nobody agreed: " + "; ".join(problems))
    return PriceBook({pid: {vid: dict(v) for vid, v in prod["variants"].items()}
                      for pid, prod in pricing["products"].items()}, funding_sources=funding)


class MeteredRun:
    """One metered lifetime of one resource. Created by `ResourceMeter.reserve` / `resume`."""

    def __init__(self, meter: "ResourceMeter", *, org_id: str, user_id: str, resource_id: str,
                 resource_type: str, reservation_id: str, hourly_rate: Decimal,
                 allocation_fee: Decimal, status: str = STATUS_RESERVED,
                 started_at: Optional[datetime] = None, instance_type: Optional[str] = None,
                 metadata: Optional[dict] = None, request_id: Optional[str] = None):
        self._meter = meter
        self.org_id = org_id
        self.user_id = user_id
        self.resource_id = resource_id
        self.resource_type = resource_type
        self.reservation_id = reservation_id
        self.hourly_rate = hourly_rate
        self.allocation_fee = allocation_fee
        self.status = status
        self.started_at = started_at
        self.instance_type = instance_type
        self.metadata = dict(metadata or {})
        self.request_id = request_id
        #: last funds state billing told this process about: funded | low | exhausted
        self.funds_state = FUNDS_FUNDED
        self.last_funds_event: Optional[FundsEvent] = None
        self.heartbeats_sent = 0
        self.heartbeat_failures = 0
        self._task: Optional[asyncio.Task] = None

    # --- delegation: the run is what callers hold -------------------------------------------
    async def started(self, started_at: Optional[datetime] = None) -> None:
        await self._meter.started(self, started_at=started_at)

    async def heartbeat_now(self) -> bool:
        return await self._meter._send_heartbeat(self)

    async def stop(self, *, reason: str = "user_stopped", stopped_at: Optional[datetime] = None,
                   deleted: bool = False) -> bool:
        return await self._meter.stop(self, reason=reason, stopped_at=stopped_at, deleted=deleted)

    async def abort(self, *, reason: str = "launch_failed") -> RefundOutcome:
        return await self._meter.abort(self, reason=reason)

    async def close(self, *, reason: str = "closed") -> None:
        await self._meter.close(self, reason=reason)

    @property
    def finished(self) -> bool:
        return self.status in (STATUS_STOPPED, STATUS_ABORTED)

    def state(self) -> dict:
        """JSON-safe snapshot to store on YOUR resource row; `ResourceMeter.resume(state)` /
        `ResourceMeter.heartbeat(state)` accept it back."""
        return {
            "version": STATE_VERSION,
            "org_id": self.org_id,
            "user_id": self.user_id,
            "resource_id": self.resource_id,
            "resource_type": self.resource_type,
            "reservation_id": self.reservation_id,
            "hourly_rate": str(self.hourly_rate),
            "allocation_fee": str(self.allocation_fee),
            "status": self.status,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "instance_type": self.instance_type,
            "metadata": dict(self.metadata),
            "request_id": self.request_id,
        }

    def _event_kwargs(self, reason: str) -> Dict[str, Any]:
        # The LifecycleEmitter.emit keyword set. Rate, fee and start ride EVERY event.
        return {
            "org_id": self.org_id,
            "user_id": self.user_id,
            "resource_id": self.resource_id,
            "resource_type": self.resource_type,
            "reservation_id": self.reservation_id,
            "instance_type": self.instance_type,
            "hourly_rate": self.hourly_rate,
            "allocation_fee": self.allocation_fee,
            "started_at": self.started_at,
            "reason": reason,
            "metadata": dict(self.metadata),
        }

    def __repr__(self) -> str:  # never prints money-path internals beyond ids
        return (f"MeteredRun(resource_id={self.resource_id!r}, reservation_id={self.reservation_id!r}, "
                f"status={self.status!r}, funds_state={self.funds_state!r})")


class ResourceMeter:
    """Reserve → started → priced heartbeats → stop / refund, with typed refusals and hooks.

    Args:
        billing: a `BillingServiceClient` (or anything with ``reserve_funds_result`` and
            ``refund_reservation_outcome``, e.g. `ab0t_quota.billing.testing.FakeBilling`).
        emitter: a `LifecycleEmitter` (or anything with ``resource_started/heartbeat/stopped/deleted``).
        heartbeat_interval_seconds: default 300. Must be > 0; above billing's 1800 s low-water it is
            allowed but logged.
        pricing: quota-config.json's ``pricing`` section (``load_pricing(path)``). With it, callers
            name a ``product`` (and optional ``variant``) and never pass a rate — prices are declared
            once. Incomplete pricing is refused HERE (`strict_price_book`).
        hold_hours: hours of runtime the initial hold covers (default 1, the same as BudgetChecker).
        on_funds_low / on_funds_exhausted: your policy, ``hook(event, run_or_None)``; sync or async.
            ``run`` is None when the reservation is not running in THIS process (another replica, or
            not resumed yet) — look it up by ``event.reservation_id``.
        event_dedup: dedup store for funds events (default per-process window; None = off).
        tool_id: billing ``tool_id`` on reserves; default the billing client's ``service_name``.
        allow_missing_topic: accept an emitter that cannot reach billing (no SNS lifecycle topic and,
            since 0.7.0, no HTTPS billing client either — settle-only mode; heartbeats then never
            reach billing). Default False — that is a construction error.
        clock: injectable ``() -> aware datetime`` (tests).
    """

    def __init__(self, billing: Any, emitter: Any, *,
                 pricing: Any = None,
                 heartbeat_interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
                 hold_hours: Any = 1,
                 on_funds_low: Optional[RunHook] = None,
                 on_funds_exhausted: Optional[RunHook] = None,
                 event_dedup: Any = _DEFAULT_DEDUP,
                 tool_id: Optional[str] = None,
                 allow_missing_topic: bool = False,
                 clock: Optional[Callable[[], datetime]] = None):
        if billing is None or not all(callable(getattr(billing, m, None))
                                      for m in ("reserve_funds_result", "refund_reservation_outcome")):
            raise MeterConfigError(
                "ResourceMeter needs a billing client with reserve_funds_result() and "
                "refund_reservation_outcome() — e.g. BillingServiceClient(base_url, api_key, "
                "service_name=...). Got: %r" % (billing,))
        if emitter is None or not all(callable(getattr(emitter, m, None)) for m in (
                "resource_started", "resource_heartbeat", "resource_stopped", "resource_deleted")):
            raise MeterConfigError(
                "ResourceMeter needs a lifecycle emitter (LifecycleEmitter). setup_quota() builds one "
                "whenever billing is configured (a billing API key, e.g. BILLING_SERVICE_API_KEY) — "
                "app.state.quota_emitter; otherwise construct LifecycleEmitter(...) yourself. Got: %r"
                % (emitter,))
        # 0.7.0: an emitter that reaches billing over HTTPS (no topic) is fine; the refusal is for
        # an emitter with NO transport. Emitters without `transport_configured` (custom/fakes) are
        # judged on `topic_configured` exactly as before.
        reaches_billing = getattr(emitter, "transport_configured", None)
        if reaches_billing is None:
            reaches_billing = getattr(emitter, "topic_configured", True) is not False
        if not allow_missing_topic and reaches_billing is False:
            raise MeterConfigError(
                "the lifecycle emitter cannot reach billing: no SNS topic "
                "(AB0T_MESH_SNS_LIFECYCLE_TOPIC_ARN / outbox.sns_topic_arn / sns_topic_arn=) and no "
                "billing client for the HTTPS lifecycle intake (setup_quota wires one when "
                "BILLING_SERVICE_API_KEY is set; or LifecycleEmitter(settlement_client=...)). No "
                "heartbeat would reach billing, so the funded hold and funds events would never "
                "engage. Configure either, or pass allow_missing_topic=True to accept settle-only "
                "metering knowingly.")
        self._check_billing_on(emitter)
        interval = float(heartbeat_interval_seconds)
        if interval <= 0:
            raise MeterConfigError("heartbeat_interval_seconds must be > 0")
        if interval >= BILLING_LOW_WATER_SECONDS:
            logger.warning("ResourceMeter heartbeat interval %.0fs >= billing's %.0fs low-water mark — "
                           "a hold can drain between beats; prefer <= 300s", interval, BILLING_LOW_WATER_SECONDS)
        hours = _decimal("hold_hours", hold_hours)
        if hours <= 0:
            raise MeterConfigError("hold_hours must be > 0")
        self._prices = strict_price_book(pricing) if pricing is not None else None
        self._billing = billing
        self._emitter = emitter
        self._interval = interval
        self._hold_hours = hours
        self._on_low = on_funds_low
        self._on_exhausted = on_funds_exhausted
        self._tool_id = (tool_id or getattr(billing, "service_name", None) or "default")
        self._clock = clock or _utcnow
        self._runs: Dict[str, MeteredRun] = {}
        self._dispatcher = FundsEventDispatcher(
            on_low=self._route_low, on_exhausted=self._route_exhausted, dedup=event_dedup,
        )

    @staticmethod
    def _check_billing_on(emitter: Any) -> None:
        status = getattr(emitter, "billing_status", None)
        if callable(status) and str(status()).startswith("OFF"):
            raise MeterConfigError(f"lifecycle billing is {status()} — refusing to reserve money "
                                   "whose stop event would be refused")

    # --- reserve / started -------------------------------------------------------------------
    def _resolve_price(self, product: Optional[str], variant: Optional[str],
                       hourly_rate: Any, allocation_fee: Any) -> tuple:
        """(rate, fee, pricing-metadata). Prices come from the declared pricing (``product``) OR
        are given explicitly — never both, never neither."""
        if product is not None:
            if hourly_rate is not None or allocation_fee is not None:
                raise MeterConfigError("pass product= OR hourly_rate=/allocation_fee=, not both — "
                                       "prices are declared once in pricing.products")
            if self._prices is None:
                raise MeterConfigError("product= needs ResourceMeter(pricing=load_pricing(path))")
            product = _required("product", product)
            rate, fee = self._prices.costs(product, variant)
            meta = {"product": product}
            if variant:
                meta["variant"] = variant
            # 0.7.1: billing checks the event's rate against the price list THIS service published,
            # keyed (metadata.service, product, variant) — the SNS lifecycle path carries no service
            # header. Same key as the Go meter. Omitted for the "default" tool id.
            if self._tool_id and self._tool_id != "default":
                meta["service"] = self._tool_id
            return rate, fee, meta
        if hourly_rate is None:
            raise MeterConfigError("a price is required: product= (declared in pricing.products) or hourly_rate=")
        fee = _money("allocation_fee", allocation_fee if allocation_fee is not None else 0)
        return _money("hourly_rate", hourly_rate), fee, {}

    async def reserve(self, *, org_id: str, user_id: str, resource_id: str,
                      resource_type: Optional[str] = None, product: Optional[str] = None,
                      variant: Optional[str] = None, hourly_rate: Any = None,
                      allocation_fee: Any = None, estimated_cost: Any = None,
                      operation_type: Optional[str] = None, request_id: Optional[str] = None,
                      instance_type: Optional[str] = None,
                      metadata: Optional[dict] = None,
                      funding_sources: Optional[list] = None) -> MeteredRun:
        """Hold funds for one lifetime. Raises InsufficientFundsError (402),
        ReservationLimitedError (429), MeterConfigError (bad input) or BillingServiceError
        (anything else — fail closed: do not launch).

        Price: ``product`` (+ ``variant``) from the meter's declared pricing, or an explicit
        ``hourly_rate`` (+ ``allocation_fee``). ``resource_type`` defaults to ``product``. The product
        and variant ride every lifecycle event's metadata so billing can check the rate against the
        catalog the client publishes.

        Funding sources (0.7.0): with ``product``, the product's declared
        ``pricing.products.<product>.funding_sources`` is sent automatically. Without a product,
        pass ``funding_sources=`` explicitly. Never both (declare it once). Absent = every bucket."""
        org_id = _required("org_id", org_id)
        user_id = _required("user_id", user_id)
        resource_id = _required("resource_id", resource_id)
        rate, fee, price_meta = self._resolve_price(product, variant, hourly_rate, allocation_fee)
        declared_funding = (self._prices.funding_sources(price_meta["product"])
                            if (self._prices is not None and "product" in price_meta) else None)
        if funding_sources is not None and declared_funding is not None:
            raise MeterConfigError(
                f"funding_sources is declared for product {price_meta['product']!r} in "
                "pricing.products — do not pass it again (declare it once)")
        if funding_sources is not None:
            try:
                funding_sources = validate_funding_sources(funding_sources)
            except ValueError as e:
                raise MeterConfigError(str(e))
        else:
            funding_sources = declared_funding
        resource_type = _required("resource_type", resource_type if resource_type is not None else product)
        if rate <= 0:
            raise MeterConfigError(
                "hourly_rate must be > 0: an unpriced heartbeat disables billing's funded hold and an "
                "unpriced stop bills the runtime at $0. Meter fee-only items with LifecycleEmitter directly.")
        if fee < 0:
            raise MeterConfigError("allocation_fee must be >= 0")
        metadata = {**(metadata or {}), **price_meta}
        # 0.7.0: the hold estimate is the meter's one COMPUTED amount — rounded ROUND_UP (away from
        # zero, at most one micro-unit) to 6 places, billing's rule (ab0t_quota.money.round_money);
        # an explicit estimate must already be exact.
        estimate = (_money("estimated_cost", estimated_cost) if estimated_cost is not None
                    else round_money(fee + rate * self._hold_hours))
        if estimate <= 0:
            raise MeterConfigError("estimated_cost must be > 0")
        self._check_billing_on(self._emitter)
        rid = (request_id or "").strip() or f"meter:{uuid.uuid4().hex}"
        meta = dict(metadata or {})
        meta.setdefault("resource_id", resource_id)

        # Sent only when declared, so a client (or test double) without the option sees exactly
        # the 0.6.10 call.
        extra = {"funding_sources": funding_sources} if funding_sources is not None else {}

        async def _call():
            return await self._billing.reserve_funds_result(
                org_id, user_id, estimate, tool_id=self._tool_id, session_id=resource_id,
                operation_type=operation_type or resource_type, metadata=meta, request_id=rid,
                **extra,
            )

        try:
            result = await _call()
        except BillingServiceError as e:
            if e.status_code not in _TRANSIENT_STATUSES:
                raise
            # Same request_id: if the first attempt landed, billing returns THAT reservation.
            logger.warning("reserve transient %s for org=%s resource=%s — one retry with the same "
                           "request_id", e.status_code, org_id, resource_id)
            result = await _call()

        if result.outcome is ReserveOutcome.INSUFFICIENT_FUNDS:
            raise InsufficientFundsError(org_id=org_id, estimated_cost=estimate,
                                         available_balance=result.available_balance,
                                         required_topup=result.required_topup)
        if result.outcome is ReserveOutcome.LIMITED:
            raise ReservationLimitedError(org_id=org_id, reason=result.reason or "limited")
        return MeteredRun(self, org_id=org_id, user_id=user_id, resource_id=resource_id,
                          resource_type=resource_type, reservation_id=result.reservation_id,
                          hourly_rate=rate, allocation_fee=fee, instance_type=instance_type,
                          metadata=metadata, request_id=rid)

    async def started(self, run: MeteredRun, *, started_at: Optional[datetime] = None) -> None:
        """The resource is up: emit resource.started and start priced heartbeats. Idempotent."""
        if run.status == STATUS_RUNNING:
            return
        if run.status != STATUS_RESERVED:
            raise MeterStateError(f"cannot start a run that is {run.status}")
        run.started_at = _aware(started_at) if started_at else self._clock()
        run.status = STATUS_RUNNING
        self._runs[run.reservation_id] = run
        self._start_loop(run)
        try:
            published = await self._emitter.resource_started(**run._event_kwargs("provisioned"))
            if not published:
                logger.warning("resource.started not published now for reservation=%s (outbox retains "
                               "it if durable); heartbeats are running", run.reservation_id)
        except Exception as e:  # billing does not act on started; never fail the launch on it
            logger.warning("resource.started emit failed for reservation=%s: %s", run.reservation_id, e)

    async def start(self, **reserve_kwargs: Any) -> MeteredRun:
        """reserve() + started() for a resource that is already up. Accepts reserve()'s keywords
        plus ``started_at``."""
        started_at = reserve_kwargs.pop("started_at", None)
        run = await self.reserve(**reserve_kwargs)
        await self.started(run, started_at=started_at)
        return run

    @asynccontextmanager
    async def session(self, *, auto_start: bool = True, **reserve_kwargs: Any) -> AsyncIterator[MeteredRun]:
        """``async with meter.session(...) as run:`` — reserves on entry; with ``auto_start`` (default)
        the lifetime starts at entry. Leaving the block stops the run (billing commits what ran), or
        refunds it if it never started (auto_start=False and run.started() not called). An exception
        in the block still stops/refunds, then propagates."""
        started_at = reserve_kwargs.pop("started_at", None)
        run = await self.reserve(**reserve_kwargs)
        try:
            if auto_start:
                await self.started(run, started_at=started_at)
            yield run
        except BaseException:
            try:
                await self.close(run, reason="failed")
            except Exception as close_error:  # the original error is the one the caller needs
                logger.error("metered session close failed for reservation=%s: %s",
                             run.reservation_id, close_error)
            raise
        else:
            await self.close(run, reason="completed")

    # --- heartbeats ----------------------------------------------------------------------------
    def _start_loop(self, run: MeteredRun) -> None:
        if run._task is None or run._task.done():
            run._task = asyncio.create_task(self._loop(run), name=f"ab0t_meter_heartbeat_{run.reservation_id}")

    async def _loop(self, run: MeteredRun) -> None:
        while run.status == STATUS_RUNNING:
            await asyncio.sleep(self._interval)
            if run.status != STATUS_RUNNING:
                return
            await self._send_heartbeat(run)

    async def _send_heartbeat(self, run: MeteredRun) -> bool:
        if run.status != STATUS_RUNNING or run.started_at is None:
            return False
        try:
            published = bool(await self._emitter.resource_heartbeat(**run._event_kwargs("heartbeat")))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # the next beat heals: billing's hold target is absolute
            run.heartbeat_failures += 1
            logger.warning("heartbeat emit failed for reservation=%s (%d so far): %s",
                           run.reservation_id, run.heartbeat_failures, e)
            return False
        run.heartbeats_sent += 1
        return published

    async def heartbeat(self, state: Union[dict, MeteredRun]) -> bool:
        """Stateless heartbeat for a sweeper that reads YOUR resource table (no loop, no
        registration). A state whose status is not running is skipped (returns False)."""
        run = state if isinstance(state, MeteredRun) else self._from_state(state)
        return await self._send_heartbeat(run)

    async def resume(self, state: dict, *, heartbeats: bool = True) -> MeteredRun:
        """Rebuild a run from `run.state()` after a restart; a running run is registered for funds
        events and (by default) its heartbeat loop restarts."""
        run = self._from_state(state)
        if run.status == STATUS_RUNNING:
            self._runs[run.reservation_id] = run
            if heartbeats:
                self._start_loop(run)
        return run

    def _from_state(self, state: dict) -> MeteredRun:
        if not isinstance(state, dict):
            raise MeterConfigError("state must be the dict returned by run.state()")
        if int(state.get("version") or 0) != STATE_VERSION:
            raise MeterConfigError(f"unsupported meter state version {state.get('version')!r}")
        started = state.get("started_at")
        return MeteredRun(
            self,
            org_id=_required("org_id", state.get("org_id")),
            user_id=_required("user_id", state.get("user_id")),
            resource_id=_required("resource_id", state.get("resource_id")),
            resource_type=_required("resource_type", state.get("resource_type")),
            reservation_id=_required("reservation_id", state.get("reservation_id")),
            hourly_rate=_decimal("hourly_rate", state.get("hourly_rate")),
            allocation_fee=_decimal("allocation_fee", state.get("allocation_fee", "0")),
            status=str(state.get("status") or STATUS_RESERVED),
            started_at=_aware(datetime.fromisoformat(started)) if started else None,
            instance_type=state.get("instance_type"),
            metadata=state.get("metadata") or {},
            request_id=state.get("request_id"),
        )

    # --- stop / abort / close -----------------------------------------------------------------
    async def stop(self, run: MeteredRun, *, reason: str = "user_stopped",
                   stopped_at: Optional[datetime] = None, deleted: bool = False) -> bool:
        """The resource is gone: emit resource.stopped (or .deleted) with the start, the stop time,
        the rate and the fee; billing prices the lifetime and commits. Returns True when the event
        was published now (False = retained by the durable outbox for drain). Idempotent: a finished
        run returns True without emitting. A never-started run is refunded instead (returns False)."""
        if run.finished:
            return True
        if run.status == STATUS_RESERVED:
            logger.warning("stop() on reservation=%s that never started — refunding instead (nothing ran)",
                           run.reservation_id)
            await self.abort(run, reason=f"never_started:{reason}")
            return False
        self._cancel_loop(run)
        kwargs = run._event_kwargs(reason)
        kwargs["stopped_at"] = _aware(stopped_at) if stopped_at else self._clock()
        emit = self._emitter.resource_deleted if deleted else self._emitter.resource_stopped
        try:
            published = bool(await emit(**kwargs))
        except Exception:
            # Not stopped as far as billing knows. Heartbeats stay off (the resource is gone); the
            # caller must retry stop() — safe: same reservation, billing commits once.
            logger.error("stop emit FAILED for reservation=%s — retry stop(); until then billing "
                         "still holds the reservation", run.reservation_id)
            raise
        run.status = STATUS_STOPPED
        self._runs.pop(run.reservation_id, None)
        return published

    async def abort(self, run: MeteredRun, *, reason: str = "launch_failed") -> RefundOutcome:
        """Refund a run that never started (launch failed). Refuses a running run: refunding would
        erase runtime that happened — use stop()."""
        if run.status == STATUS_ABORTED:
            return RefundOutcome.ALREADY_TERMINAL
        if run.status != STATUS_RESERVED:
            raise MeterStateError(f"abort() on a {run.status} run would refund real runtime — use stop()")
        outcome = await self._billing.refund_reservation_outcome(run.org_id, run.reservation_id, reason)
        if outcome.hold_may_remain:
            logger.error("refund FAILED for reservation=%s (a hold may remain) — retry abort()/close()",
                         run.reservation_id)
            return outcome
        run.status = STATUS_ABORTED
        self._runs.pop(run.reservation_id, None)
        return outcome

    async def close(self, run: MeteredRun, *, reason: str = "closed") -> None:
        """Do the right thing for wherever the run is: never started → refund; running → stop;
        finished → nothing."""
        if run.finished:
            return
        if run.status == STATUS_RESERVED:
            logger.warning("run for reservation=%s closed without started() — refunded", run.reservation_id)
            await self.abort(run, reason=f"never_started:{reason}")
            return
        await self.stop(run, reason=reason)

    def _cancel_loop(self, run: MeteredRun) -> None:
        task = run._task
        run._task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def shutdown(self) -> None:
        """Stop this process's heartbeat loops at app shutdown. Does NOT stop the resources (they may
        outlive this process) — resume their persisted state at the next boot."""
        tasks = [r._task for r in self._runs.values() if r._task is not None and not r._task.done()]
        for run in self._runs.values():
            run._task = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    # --- funds events --------------------------------------------------------------------------
    @property
    def funds_events(self) -> FundsEventDispatcher:
        return self._dispatcher

    def active_run(self, reservation_id: str) -> Optional[MeteredRun]:
        return self._runs.get(reservation_id)

    async def handle_billing_event(self, message: Any) -> DispatchResult:
        """Plug your queue consumer in here: an SQS message, SNS envelope, JSON or dict. Billing funds
        events reach your hooks (with the run, when it runs in this process); anything else is
        IGNORED so the queue can be shared."""
        return await self._dispatcher.handle(message)

    async def _route(self, event: FundsEvent, state: str, hook: Optional[RunHook]) -> None:
        run = self._runs.get(event.reservation_id or "")
        if run is not None:
            run.funds_state = state
            run.last_funds_event = event
        if hook is not None:
            await _maybe_await(hook(event, run))
            return
        log = logger.error if state == FUNDS_EXHAUSTED else logger.warning
        log("%s for org=%s reservation=%s trigger=%s running_here=%s — no on_funds_%s hook: nothing in "
            "this service acts on it (recorded on run.funds_state)", event.event_type, event.org_id,
            event.reservation_id, event.trigger, run is not None, state)

    async def _route_low(self, event: FundsEvent) -> None:
        await self._route(event, FUNDS_LOW, self._on_low)

    async def _route_exhausted(self, event: FundsEvent) -> None:
        await self._route(event, FUNDS_EXHAUSTED, self._on_exhausted)


__all__ = [
    "ResourceMeter",
    "MeteredRun",
    "MeterConfigError",
    "MeterStateError",
    "InsufficientFundsError",
    "ReservationLimitedError",
    "strict_price_book",
    "PriceBook",
    "DEFAULT_HEARTBEAT_INTERVAL_SECONDS",
]
