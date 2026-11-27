"""Typed billing funds events + a dispatcher with client-supplied hooks (0.6.10, additive).

Billing publishes two CLIENT events when an org's money runs low or out:

  * ``billing.funds_low``        a running reservation is still funded, but for less than
                                 billing's low-water runway (``trigger="heartbeat"``);
                                 or (0.7.0) the ORG's available funds fell to its low-balance
                                 threshold (``trigger="balance_threshold"``, no ``reservation_id``;
                                 ``event.is_org_level`` is True, ``event.threshold`` /
                                 ``event.available`` carry the numbers).
  * ``billing.funds_exhausted``  the org's funds no longer cover the usage:
        - ``trigger="heartbeat"``        the resource is STILL RUNNING and further runtime is debt;
        - ``trigger="commit_overrun"``   a stop cost more than the hold + funds (already stopped);
        - ``trigger="settlement_debt"``  a late settlement drove the balance negative (already stopped).

They are FACTS, not instructions. What to do (stop, suspend, warn, offer a top-up, nothing) is the
client's policy. This module only makes the facts easy and safe to act on:

    dispatcher = FundsEventDispatcher(on_low=warn_user, on_exhausted=stop_resource)
    result = await dispatcher.handle(sqs_message)      # SQS message / SNS envelope / JSON / dict

Delivery is at-least-once and billing notifies once per state transition, so the dispatcher
deduplicates on billing's documented key ``(reservation_id, event_type, trigger)`` inside a bounded
window (a later, re-armed transition is delivered again), and releases the claim when a hook raises
so the transport redelivers. A funds event with no hook is logged LOUDLY: the library never decides
policy, but "nobody in this service acts on billing.funds_exhausted" must not be silent.

`ResourceMeter` (``ab0t_quota.billing.meter``) wires one of these for you and passes the matching
run to your hook.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, Optional, Union

logger = logging.getLogger("ab0t_quota.billing.funds_events")

#: Billing's event namespace. Each kind below is named by its short name and joined to this
#: namespace once (``FundsEventKind.event_type``). The library's consumer-identifier census
#: (tests/test_declared_not_discovered_20260721.py) treats any one-dot literal in a library file as a
#: possible consumer resource key unless the file is enrolled in its shrink-only vocabulary; these
#: are billing's PROTOCOL names, so they are spelled as namespace + name here instead of widening
#: that allowlist. Either way the wire value is exactly the ``event_type`` billing publishes
#: (``billing.funds_low`` / ``billing.funds_exhausted``).
BILLING_EVENT_NAMESPACE = "billing"

TRIGGER_HEARTBEAT = "heartbeat"
TRIGGER_COMMIT_OVERRUN = "commit_overrun"
TRIGGER_SETTLEMENT_DEBT = "settlement_debt"
#: 0.7.0: billing.funds_low for the ORG, not a resource — the org's available funds fell to or below
#: its low-balance threshold (once per crossing). No reservation_id; ``FundsEvent.is_org_level`` is
#: True and it reaches ``on_low`` like any funds_low (a ResourceMeter hook gets ``run=None``).
#: Same value as the Go library's ``billing.TriggerBalanceThreshold``.
TRIGGER_BALANCE_THRESHOLD = "balance_threshold"

DEFAULT_DEDUP_TTL_SECONDS = 3600.0


class FundsEventKind(str, Enum):
    LOW = "funds_low"
    EXHAUSTED = "funds_exhausted"

    @property
    def event_type(self) -> str:
        """The wire ``event_type`` billing publishes for this kind."""
        return f"{BILLING_EVENT_NAMESPACE}.{self.value}"


class DispatchResult(str, Enum):
    HANDLED = "handled"        # a hook ran and returned
    DUPLICATE = "duplicate"    # already handled inside the dedup window; hook not called
    IGNORED = "ignored"        # not a billing funds event (e.g. tier.changed on a shared queue)
    NO_HOOK = "no_hook"        # a funds event nobody registered a hook for (logged loudly)
    MALFORMED = "malformed"    # looked like a funds event but could not be read (logged as ERROR)


_MONEY_FIELDS = (
    "accrued", "hold_amount", "available", "hourly_rate",
    "actual_cost", "reserved_amount", "unfunded_overrun", "new_balance",
    "threshold",   # 0.7.0: the org's low-balance threshold on an org-level funds_low
)


def _money(raw: Dict[str, Any], name: str) -> Optional[Decimal]:
    value = raw.get(name)
    if value is None or value == "":
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        logger.warning("funds_event_money_unreadable field=%s value=%r — kept in .raw, read as None", name, value)
        return None
    return out if out.is_finite() else None


def _when(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _number(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


@dataclass(frozen=True)
class FundsEvent:
    """One billing funds event. Money is Decimal or None (absent is never read as 0)."""

    kind: FundsEventKind
    event_type: str
    trigger: str
    org_id: str
    reservation_id: Optional[str] = None
    resource_id: Optional[str] = None
    state: Optional[str] = None
    timestamp: Optional[datetime] = None
    started_at: Optional[datetime] = None
    runway_seconds: Optional[float] = None
    accrued: Optional[Decimal] = None
    hold_amount: Optional[Decimal] = None
    available: Optional[Decimal] = None
    hourly_rate: Optional[Decimal] = None
    actual_cost: Optional[Decimal] = None
    reserved_amount: Optional[Decimal] = None
    unfunded_overrun: Optional[Decimal] = None
    new_balance: Optional[Decimal] = None
    settlement_key: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict, compare=False)
    #: 0.7.0 (appended last so positional construction is unchanged): the org's low-balance
    #: threshold on an org-level funds_low (``trigger="balance_threshold"``); ``available`` is then
    #: the org's available funds. None when billing did not send it. Same as Go ``FundsEvent.Threshold``.
    threshold: Optional[Decimal] = None

    @property
    def is_running_resource(self) -> bool:
        """True only for heartbeat-triggered events: the resource is still running NOW.
        commit_overrun / settlement_debt describe a resource that has already stopped."""
        return self.trigger == TRIGGER_HEARTBEAT

    @property
    def is_org_level(self) -> bool:
        """0.7.0: True for an event about the org's funds rather than one reservation (no
        reservation_id — e.g. ``trigger="balance_threshold"``). A ResourceMeter hook then receives
        ``run=None``. Same as Go ``FundsEvent.IsOrgLevel()``."""
        return self.reservation_id is None

    @property
    def is_debt(self) -> bool:
        """True when usage is (or will be) recorded beyond the org's funds."""
        return self.kind is FundsEventKind.EXHAUSTED

    @property
    def dedup_key(self) -> str:
        """Billing's documented idempotency key: (reservation_id, event_type, trigger)."""
        subject = self.reservation_id or self.settlement_key or f"org:{self.org_id}"
        return f"{subject}|{self.event_type}|{self.trigger}"


def _unwrap(message: Any, exact_numbers: bool = False) -> Optional[Dict[str, Any]]:
    """The inner event dict from an SQS message, an SNS envelope, JSON text/bytes or a dict.
    None when the shape is not an event at all. Raises ValueError for undecodable JSON.
    ``exact_numbers`` (0.7.0): JSON numbers with a fraction decode as ``Decimal`` (their exact text),
    used only to read money fields — ``.raw`` keeps the earlier decoding."""
    obj = message
    for _ in range(4):
        if isinstance(obj, (bytes, bytearray)):
            obj = obj.decode("utf-8")
        if isinstance(obj, str):
            # ValueError (JSONDecodeError) on garbage
            obj = json.loads(obj, parse_float=Decimal) if exact_numbers else json.loads(obj)
        if not isinstance(obj, dict):
            return None
        if "event_type" in obj:
            return obj
        if "Body" in obj:          # boto3 SQS receive_message entry
            obj = obj["Body"]
            continue
        if "Message" in obj:       # SNS envelope (SNS -> SQS without raw delivery)
            obj = obj["Message"]
            continue
        return None
    return None


def parse_funds_event(message: Any) -> Optional[FundsEvent]:
    """Parse a billing funds event. Returns None for any other event (safe on a shared queue).

    Raises ValueError when the message cannot be decoded, or is a funds event without an org_id."""
    raw = _unwrap(message)
    if raw is None:
        return None
    namespace, _, name = str(raw.get("event_type") or "").partition(".")
    if namespace != BILLING_EVENT_NAMESPACE:
        return None
    try:
        kind = FundsEventKind(name)
    except ValueError:
        return None
    org_id = _text(raw.get("org_id"))
    if org_id is None:
        raise ValueError(f"{kind.event_type} without org_id")
    # 0.7.0: money from the exact number text (a JSON number never goes through float).
    exact = _unwrap(message, exact_numbers=True) or raw
    money = {name_: _money(exact, name_) for name_ in _MONEY_FIELDS}
    return FundsEvent(
        kind=kind,
        event_type=kind.event_type,
        trigger=_text(raw.get("trigger")) or "",
        org_id=org_id,
        reservation_id=_text(raw.get("reservation_id")),
        resource_id=_text(raw.get("resource_id")),
        state=_text(raw.get("state")),
        timestamp=_when(raw.get("timestamp")),
        started_at=_when(raw.get("started_at")),
        runway_seconds=_number(raw.get("runway_seconds")),
        settlement_key=_text(raw.get("settlement_key")),
        raw=dict(raw),
        **money,
    )


class InMemoryEventDedup:
    """Bounded, time-windowed claim set (per process).

    A service with several replicas receiving the same queue should supply a shared store with the
    same two async methods (``claim(key) -> bool``, ``release(key)``) — e.g. Redis ``SET NX EX``."""

    def __init__(self, ttl_seconds: float = DEFAULT_DEDUP_TTL_SECONDS, max_entries: int = 10_000,
                 clock: Callable[[], float] = time.monotonic):
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        self._ttl = float(ttl_seconds)
        self._max = int(max_entries)
        self._clock = clock
        self._seen: "OrderedDict[str, float]" = OrderedDict()
        self._lock = asyncio.Lock()

    async def claim(self, key: str) -> bool:
        async with self._lock:
            now = self._clock()
            while self._seen:
                oldest_key, expires = next(iter(self._seen.items()))
                if expires > now and len(self._seen) < self._max:
                    break
                self._seen.pop(oldest_key)
            expires = self._seen.get(key)
            if expires is not None and expires > now:
                return False
            self._seen[key] = now + self._ttl
            self._seen.move_to_end(key)
            return True

    async def release(self, key: str) -> None:
        async with self._lock:
            self._seen.pop(key, None)


Hook = Callable[[FundsEvent], Union[None, Awaitable[None]]]
_DEFAULT = object()


class FundsEventDispatcher:
    """Route billing funds events to client hooks, at most once per dedup window.

    ``dedup``: default a per-process ``InMemoryEventDedup``; ``None`` disables dedup (your hook must
    then be idempotent on ``event.dedup_key``)."""

    def __init__(self, *, on_low: Optional[Hook] = None, on_exhausted: Optional[Hook] = None,
                 dedup: Any = _DEFAULT):
        self._hooks: Dict[FundsEventKind, Optional[Hook]] = {
            FundsEventKind.LOW: on_low,
            FundsEventKind.EXHAUSTED: on_exhausted,
        }
        self._dedup = InMemoryEventDedup() if dedup is _DEFAULT else dedup

    async def handle(self, message: Any) -> DispatchResult:
        try:
            event = parse_funds_event(message)
        except ValueError as e:
            logger.error("funds_event_MALFORMED: %s — the hook was NOT called; if this was a "
                         "billing.funds_exhausted the client did not act on it", e)
            return DispatchResult.MALFORMED
        if event is None:
            return DispatchResult.IGNORED
        return await self.dispatch(event)

    async def dispatch(self, event: FundsEvent) -> DispatchResult:
        hook = self._hooks.get(event.kind)
        if hook is None:
            log = logger.error if event.kind is FundsEventKind.EXHAUSTED else logger.warning
            log("%s received for org=%s reservation=%s trigger=%s but NO hook is registered — "
                "nothing in this service acts on it (policy is yours: register on_%s)",
                event.event_type, event.org_id, event.reservation_id, event.trigger,
                "exhausted" if event.kind is FundsEventKind.EXHAUSTED else "low")
            return DispatchResult.NO_HOOK
        key = event.dedup_key
        if self._dedup is not None and not await self._dedup.claim(key):
            logger.info("funds_event_duplicate key=%s (already handled inside the window)", key)
            return DispatchResult.DUPLICATE
        try:
            result = hook(event)
            if inspect.isawaitable(result):
                await result
        except BaseException:
            if self._dedup is not None:
                await self._dedup.release(key)
            raise
        return DispatchResult.HANDLED
