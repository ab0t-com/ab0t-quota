"""In-process fake billing for testing a client's integration WITHOUT the billing service
(0.6.10, additive).

`FakeBilling` is both halves a client talks to:

  * the billing CLIENT — ``reserve_funds_result`` / ``reserve_funds`` (balance check, request-id
    idempotency), ``refund_reservation_outcome`` / ``refund_reservation``, ``get_balance``,
    ``commit_reservation_result`` (typed commit; script answers with ``commit_outcomes``);
  * the lifecycle EMITTER — ``resource_started`` / ``resource_heartbeat`` / ``resource_stopped`` /
    ``resource_deleted`` / ``emit``, recording every event in the wire shape LifecycleEmitter sends.

So ``ResourceMeter(billing=fake, emitter=fake)`` runs end to end in a unit test, and the test can

  * assert what reached "billing": ``fake.events()``, ``fake.heartbeats(rid)``,
    ``fake.unpriced_heartbeats()`` (heartbeats that would NOT engage billing's funded hold),
    ``fake.reservation(rid).status`` (reserved | running | committed | refunded);
  * drive the funds signals billing would send: ``await fake.trigger_funds_low(rid)`` /
    ``await fake.trigger_funds_exhausted(rid, trigger=...)`` build billing's exact wire payload, wrap it
    the way SNS→SQS delivers it, and hand it to every ``attach()``-ed meter or dispatcher
    (0.7.0: ``await fake.trigger_org_funds_low(org_id)`` sends the org-level funds_low).

What it deliberately does NOT do: price anything. Billing owns the cost law (one implementation); a
fake that re-implemented proration would be a second copy that drifts. Funds states here are driven by
the test, not simulated, and a stop event releases the hold without charging it. Billing's own suite
proves billing's behaviour.

Never import this in production code paths.
"""

from __future__ import annotations

import inspect
import itertools
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Union

from .clients import (
    BillingServiceError,
    CommitOutcome,
    CommitResult,
    ON_INSUFFICIENT_FUNDS_RECORD_DEBT,
    RefundOutcome,
    ReserveOutcome,
    ReserveResult,
    _commit_request_body,
    validate_funding_sources,
)
from .funds_events import (
    FundsEventKind,
    TRIGGER_BALANCE_THRESHOLD,
    TRIGGER_COMMIT_OVERRUN,
    TRIGGER_HEARTBEAT,
    TRIGGER_SETTLEMENT_DEBT,
)
from .models import BillingBalanceResponse
from ..money import money_text_lenient, to_money

#: The lifecycle event namespace the emitter publishes under (same reason as
#: funds_events.BILLING_EVENT_NAMESPACE: protocol names spelled as namespace + name).
_LIFECYCLE_NAMESPACE = "resource"


def _lifecycle(name: str) -> str:
    return f"{_LIFECYCLE_NAMESPACE}.{name}"


STARTED = _lifecycle("started")
HEARTBEAT = _lifecycle("heartbeat")
STOPPED = _lifecycle("stopped")
DELETED = _lifecycle("deleted")
_TERMINAL = (STOPPED, DELETED)


@dataclass
class FakeReservation:
    reservation_id: str
    org_id: str
    user_id: str
    amount: Decimal
    status: str = "reserved"          # reserved | running | committed | refunded
    request_id: Optional[str] = None
    operation_type: Optional[str] = None
    resource_id: Optional[str] = None
    hourly_rate: Optional[str] = None
    started_at: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    #: 0.7.0: the funding_sources the reserve asked for (None = not sent = every bucket)
    funding_sources: Optional[List[str]] = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class FakeBilling:
    """See the module docstring. ``balances``: ``{org_id: amount}`` (cash, any numeric/str)."""

    def __init__(self, balances: Optional[Dict[str, Any]] = None, *, service_name: Optional[str] = None,
                 topic_configured: bool = True):
        self.service_name = service_name
        self._topic_configured = topic_configured
        # 0.7.0: exact — Decimal / str / int as given; a float works but is deprecated (str(), warned
        # once), exactly like the real client. Never Decimal(float).
        self._balance: Dict[str, Decimal] = {k: to_money(v, name=f"balances[{k!r}]")
                                             for k, v in (balances or {}).items()}
        self._reservations: Dict[str, FakeReservation] = {}
        self._by_request_id: Dict[str, ReserveResult] = {}
        self._events: List[Dict[str, Any]] = []
        self._targets: List[Any] = []
        self._ids = itertools.count(1)
        #: orgs whose reserve answers 429 (value = billing's reason code)
        self.limited_orgs: Dict[str, str] = {}
        #: exceptions to raise from the next reserve calls, in order (e.g. a 503 to test retries)
        self.reserve_failures: List[BaseException] = []
        #: refund outcomes to return next, in order (default: billing's real classification)
        self.refund_outcomes: List[RefundOutcome] = []
        self.reserve_calls: List[Dict[str, Any]] = []
        #: commit answers to return next, in order — a CommitOutcome (e.g. INSUFFICIENT_FUNDS,
        #: RECORDED_DEBT, UNAVAILABLE) or a full CommitResult. Default: billing's classification of
        #: the fake's state (the fake prices nothing, so it never decides INSUFFICIENT_FUNDS itself).
        self.commit_outcomes: List[Union[CommitOutcome, CommitResult]] = []
        #: every commit_reservation_result call: {"org_id": ..., **the /commit body billing would get}
        self.commit_calls: List[Dict[str, Any]] = []

    # ------------------------------------------------------------------ billing-client half
    def set_balance(self, org_id: str, amount: Any) -> None:
        self._balance[org_id] = to_money(amount, name="amount")

    def held(self, org_id: str) -> Decimal:
        return sum((r.amount for r in self._reservations.values()
                    if r.org_id == org_id and r.status in ("reserved", "running")), Decimal("0"))

    def available(self, org_id: str) -> Decimal:
        return self._balance.get(org_id, Decimal("0")) - self.held(org_id)

    async def reserve_funds_result(self, org_id: str, user_id: str, estimated_cost: Any, *,
                                   tool_id: str = "default", session_id: str = "",
                                   operation_type: str = "api_call", metadata: Optional[dict] = None,
                                   request_id: Optional[str] = None,
                                   funding_sources: Optional[list] = None) -> ReserveResult:
        # Same conversion as the real client's request body (a str, never a float).
        amount = to_money(estimated_cost, name="estimated_cost")
        call = {"org_id": org_id, "user_id": user_id, "estimated_cost": str(amount),
                "tool_id": tool_id, "session_id": session_id,
                "operation_type": operation_type, "request_id": request_id}
        if funding_sources is not None:
            # Same validation the real client applies before any network (0.7.0); recorded only
            # when sent, so a reserve without it records exactly what 0.6.10 recorded.
            call["funding_sources"] = validate_funding_sources(funding_sources)
        self.reserve_calls.append(call)
        if self.reserve_failures:
            raise self.reserve_failures.pop(0)
        if request_id and request_id in self._by_request_id:
            return self._by_request_id[request_id]          # billing's request_id idempotency
        if org_id in self.limited_orgs:
            return ReserveResult(outcome=ReserveOutcome.LIMITED, reason=self.limited_orgs[org_id],
                                 request_id=request_id)
        available = self.available(org_id)
        if available < amount:
            return ReserveResult(outcome=ReserveOutcome.INSUFFICIENT_FUNDS, available_balance=available,
                                 requested_amount=amount, required_topup=amount - available,
                                 reason="insufficient_balance", request_id=request_id)
        rid = f"fake_reservation_{next(self._ids)}"
        self._reservations[rid] = FakeReservation(
            reservation_id=rid, org_id=org_id, user_id=user_id, amount=amount, request_id=request_id,
            operation_type=operation_type, metadata=dict(metadata or {}),
            funding_sources=call.get("funding_sources"),
        )
        result = ReserveResult(outcome=ReserveOutcome.RESERVED, reservation_id=rid, reserved_amount=amount,
                               available_balance=self.available(org_id), request_id=request_id)
        if request_id:
            self._by_request_id[request_id] = result
        return result

    async def reserve_funds(self, org_id: str, user_id: str, estimated_cost: Any, tool_id: str = "default",
                            session_id: str = "", operation_type: str = "api_call",
                            metadata: Optional[dict] = None, request_id: Optional[str] = None,
                            *, funding_sources: Optional[list] = None) -> Optional[str]:
        result = await self.reserve_funds_result(org_id, user_id, estimated_cost, tool_id=tool_id,
                                                 session_id=session_id, operation_type=operation_type,
                                                 metadata=metadata, request_id=request_id,
                                                 funding_sources=funding_sources)
        if result.outcome is ReserveOutcome.INSUFFICIENT_FUNDS:
            return None
        if result.outcome is ReserveOutcome.LIMITED:
            raise BillingServiceError(429, result.reason or "limited")
        return result.reservation_id

    async def refund_reservation_outcome(self, org_id: str, reservation_id: str,
                                         reason: str = "cancelled") -> RefundOutcome:
        if self.refund_outcomes:
            return self.refund_outcomes.pop(0)
        res = self._reservations.get(reservation_id)
        if res is None or res.org_id != org_id:
            return RefundOutcome.NOT_FOUND
        if res.status == "committed":
            return RefundOutcome.ALREADY_SETTLED
        if res.status == "refunded":
            return RefundOutcome.ALREADY_TERMINAL
        res.status = "refunded"
        return RefundOutcome.REFUNDED

    async def refund_reservation(self, org_id: str, reservation_id: str, reason: str = "cancelled") -> bool:
        return (await self.refund_reservation_outcome(org_id, reservation_id, reason)) is RefundOutcome.REFUNDED

    async def commit_reservation_result(self, org_id: str, reservation_id: str, *,
                                        actual_usage: Optional[dict] = None, started_at: Any = None,
                                        stopped_at: Any = None, hourly_rate: Any = None,
                                        allocation_fee: Any = None,
                                        on_insufficient_funds: Optional[str] = None,
                                        tool_id: Optional[str] = None) -> CommitResult:
        """The typed commit (see BillingServiceClient.commit_reservation_result). Same local
        validation (ValueError for record_debt without started_at/stopped_at, etc.); records the
        body billing would receive in ``commit_calls``; answers from ``commit_outcomes`` when
        scripted, else from the fake's state. Prices nothing (actual_cost stays None)."""
        body = _commit_request_body(
            org_id, reservation_id, actual_usage=actual_usage, started_at=started_at,
            stopped_at=stopped_at, hourly_rate=hourly_rate, allocation_fee=allocation_fee,
            on_insufficient_funds=on_insufficient_funds,
            tool_id=(tool_id or self.service_name or "default"),
        )
        self.commit_calls.append({"org_id": org_id, **body})
        record_debt = on_insufficient_funds == ON_INSUFFICIENT_FUNDS_RECORD_DEBT
        res = self._reservations.get(reservation_id)
        if self.commit_outcomes:
            scripted = self.commit_outcomes.pop(0)
            if isinstance(scripted, CommitResult):
                result = scripted
            else:
                charged = scripted in (CommitOutcome.COMMITTED, CommitOutcome.RECORDED_DEBT)
                result = CommitResult(
                    outcome=scripted, reservation_id=reservation_id,
                    reserved_amount=(res.amount if (res is not None and charged) else None),
                    commit_mode=("record_debt" if (record_debt and charged) else None),
                    unfunded_overrun=(Decimal("0") if (record_debt and scripted is CommitOutcome.COMMITTED)
                                      else None),
                )
            if result.outcome in (CommitOutcome.COMMITTED, CommitOutcome.RECORDED_DEBT) \
                    and res is not None and res.status in ("reserved", "running"):
                res.status = "committed"
            return result
        if res is None or res.org_id != org_id:
            return CommitResult(outcome=CommitOutcome.NOT_FOUND, reservation_id=reservation_id,
                                status_code=404, code="RESERVATION_NOT_FOUND")
        if res.status == "committed":
            return CommitResult(outcome=CommitOutcome.ALREADY_SETTLED, reservation_id=reservation_id,
                                status_code=409, code="RESERVATION_ALREADY_SETTLED")
        if res.status == "refunded":
            return CommitResult(outcome=CommitOutcome.NOT_ACTIVE, reservation_id=reservation_id,
                                status_code=409, code="RESERVATION_NOT_ACTIVE")
        res.status = "committed"
        return CommitResult(outcome=CommitOutcome.COMMITTED, reservation_id=reservation_id,
                            reserved_amount=res.amount,
                            commit_mode=("record_debt" if record_debt else None),
                            unfunded_overrun=(Decimal("0") if record_debt else None))

    async def get_balance(self, org_id: str) -> BillingBalanceResponse:
        return BillingBalanceResponse(balance=str(self._balance.get(org_id, Decimal("0"))),
                                      available_balance=str(self.available(org_id)),
                                      reserved_balance=str(self.held(org_id)))

    # ------------------------------------------------------------------ emitter half
    @property
    def topic_configured(self) -> bool:
        return self._topic_configured

    def billing_status(self) -> str:
        return "ON"

    async def emit(self, event_type: str, org_id: str, user_id: str, resource_id: str, resource_type: str,
                   reservation_id: Optional[str] = None, instance_type: Optional[str] = None,
                   hourly_rate: Optional[Decimal] = None, allocation_fee: Optional[Decimal] = None,
                   started_at: Optional[datetime] = None, stopped_at: Optional[datetime] = None,
                   reason: str = "user_action", metadata: Optional[Dict[str, Any]] = None,
                   activation_id: Optional[str] = None) -> bool:
        # The LifecycleEmitter wire shape (ab0t_quota/billing/lifecycle.py emit()), field for field,
        # including its rule that a falsy rate is sent as null.
        event = {
            "event_type": event_type,
            "org_id": org_id,
            "user_id": user_id,
            "resource_id": resource_id,
            "resource_type": resource_type,
            "reservation_id": reservation_id,
            "instance_type": instance_type,
            "hourly_rate": money_text_lenient(hourly_rate, name="hourly_rate") if hourly_rate else None,
            "allocation_fee": (money_text_lenient(allocation_fee, name="allocation_fee")
                               if allocation_fee else "0"),
            "started_at": started_at.isoformat() if started_at else None,
            "stopped_at": (stopped_at or datetime.now(timezone.utc)).isoformat(),
            "reason": reason,
            "metadata": metadata or {},
            "emitted_at": _now_iso(),
        }
        self._events.append(event)
        res = self._reservations.get(reservation_id or "")
        if res is not None:
            if event_type == STARTED and res.status == "reserved":
                res.status = "running"
            if event_type in (STARTED, HEARTBEAT):
                res.resource_id = resource_id
                res.hourly_rate = event["hourly_rate"]
                res.started_at = event["started_at"]
            if event_type in _TERMINAL and res.status in ("reserved", "running"):
                res.status = "committed"   # billing would price + commit; the fake charges nothing
        return True

    async def resource_started(self, **kwargs: Any) -> bool:
        return await self.emit(event_type=STARTED, **kwargs)

    async def resource_heartbeat(self, **kwargs: Any) -> bool:
        return await self.emit(event_type=HEARTBEAT, **kwargs)

    async def resource_stopped(self, **kwargs: Any) -> bool:
        return await self.emit(event_type=STOPPED, **kwargs)

    async def resource_deleted(self, **kwargs: Any) -> bool:
        return await self.emit(event_type=DELETED, **kwargs)

    # ------------------------------------------------------------------ assertions
    def events(self, event_type: Optional[str] = None, *, reservation_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Recorded lifecycle events. ``event_type`` accepts the full name or the short one
        ("heartbeat")."""
        if event_type and "." not in event_type:
            event_type = _lifecycle(event_type)
        return [e for e in self._events
                if (event_type is None or e["event_type"] == event_type)
                and (reservation_id is None or e.get("reservation_id") == reservation_id)]

    def heartbeats(self, reservation_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return self.events(HEARTBEAT, reservation_id=reservation_id)

    def unpriced_heartbeats(self) -> List[Dict[str, Any]]:
        """Heartbeats billing would treat as TTL-only (no rate or no start time): the silent opt-out
        of the funded hold. A correct integration keeps this empty."""
        return [e for e in self.heartbeats() if not e.get("hourly_rate") or not e.get("started_at")]

    def reservation(self, reservation_id: str) -> Optional[FakeReservation]:
        return self._reservations.get(reservation_id)

    # ------------------------------------------------------------------ funds events
    def attach(self, target: Any) -> None:
        """Deliver triggered funds events to ``target``: a ResourceMeter (``handle_billing_event``)
        or a FundsEventDispatcher (``handle``)."""
        if not (callable(getattr(target, "handle_billing_event", None)) or callable(getattr(target, "handle", None))):
            raise TypeError("attach() needs a ResourceMeter or a FundsEventDispatcher")
        self._targets.append(target)

    @staticmethod
    def as_sqs_message(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Wrap a billing event the way an SNS→SQS subscription delivers it."""
        envelope = {"Type": "Notification", "Message": json.dumps(payload)}
        return {"MessageId": f"fake-{payload.get('reservation_id')}", "Body": json.dumps(envelope)}

    def funds_payload(self, kind: FundsEventKind, reservation_id: str, *, trigger: str = TRIGGER_HEARTBEAT,
                      **fields: Any) -> Dict[str, Any]:
        """Billing's wire payload for a funds event (the shape billing publishes: event_type,
        trigger, org_id, timestamp + the trigger's fields). Extra ``fields`` override."""
        res = self._reservations.get(reservation_id)
        org_id = fields.pop("org_id", res.org_id if res else "")
        payload: Dict[str, Any] = {
            "event_type": kind.event_type,
            "trigger": trigger,
            "org_id": org_id,
            "timestamp": _now_iso(),
            "reservation_id": reservation_id,
        }
        if trigger == TRIGGER_HEARTBEAT:
            hold = str(res.amount) if res else "0"
            payload.update({
                "resource_id": res.resource_id if res else None,
                "state": "low" if kind is FundsEventKind.LOW else "exhausted",
                "accrued": hold if kind is FundsEventKind.EXHAUSTED else "0",
                "hold_amount": hold,
                "available": "0",
                "hourly_rate": res.hourly_rate if res else None,
                "started_at": res.started_at if res else None,
                "runway_seconds": 900 if kind is FundsEventKind.LOW else 0,
            })
        elif trigger == TRIGGER_COMMIT_OVERRUN:
            payload.update({"actual_cost": "0", "reserved_amount": str(res.amount) if res else "0",
                            "unfunded_overrun": "0", "new_balance": "0"})
        elif trigger == TRIGGER_SETTLEMENT_DEBT:
            payload.update({"settlement_key": reservation_id, "actual_cost": "0", "new_balance": "0"})
        payload.update({k: (str(v) if isinstance(v, Decimal) else v) for k, v in fields.items()})
        return payload

    async def deliver(self, payload: Dict[str, Any]) -> list:
        """Deliver one payload (SQS-wrapped) to every attached target; returns their results."""
        message = self.as_sqs_message(payload)
        results = []
        for target in self._targets:
            handler = getattr(target, "handle_billing_event", None) or getattr(target, "handle")
            out = handler(message)
            results.append(await out if inspect.isawaitable(out) else out)
        return results

    async def trigger_funds_low(self, reservation_id: str, **fields: Any) -> list:
        return await self.deliver(self.funds_payload(FundsEventKind.LOW, reservation_id, **fields))

    async def trigger_funds_exhausted(self, reservation_id: str, *, trigger: str = TRIGGER_HEARTBEAT,
                                      **fields: Any) -> list:
        return await self.deliver(self.funds_payload(FundsEventKind.EXHAUSTED, reservation_id,
                                                     trigger=trigger, **fields))

    def org_funds_low_payload(self, org_id: str, **fields: Any) -> Dict[str, Any]:
        """0.7.0: billing's wire payload for the ORG-level ``billing.funds_low``
        (``trigger="balance_threshold"``): no ``reservation_id``, the org's available funds and its
        threshold. Extra ``fields`` override (e.g. ``available=``, ``threshold=``, ``balance=``).
        Same shape as the Go fake's ``OrgFundsLowPayload``."""
        payload: Dict[str, Any] = {
            "event_type": FundsEventKind.LOW.event_type,
            "trigger": TRIGGER_BALANCE_THRESHOLD,
            "org_id": org_id,
            "timestamp": _now_iso(),
            "state": "low",
            "available": str(self.available(org_id)),
            "threshold": "0",
            "balance": str(self._balance.get(org_id, Decimal("0"))),
            "credit_balance": "0",
            "subscription_credit": "0",
            "reserved": str(self.held(org_id)),
        }
        payload.update({k: (str(v) if isinstance(v, Decimal) else v) for k, v in fields.items()})
        return payload

    async def trigger_org_funds_low(self, org_id: str, **fields: Any) -> list:
        """0.7.0: deliver the org-level ``billing.funds_low`` (no reservation) to every attached
        target — a ResourceMeter routes it to ``on_funds_low`` with ``run=None``."""
        return await self.deliver(self.org_funds_low_payload(org_id, **fields))


__all__ = ["FakeBilling", "FakeReservation"]
