"""HTTP clients for the billing and payment mesh services.

These clients handle auth (X-API-Key), error extraction, timeouts,
and the specific URL patterns each service expects. They are used
internally by the router factory — consumers don't need to touch them.

Return types match the models in billing/models.py exactly.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Optional
from uuid import uuid4

import httpx

# Module reference (not `from … import`): the class is looked up at construction time, so a
# test seam that patches ab0t_quota.http_clients.CancellationSafeAsyncClient sees every client.
from .. import http_clients
# 0.7.0: client-declared billing options (funding_sources, tier default_limits), validated in ONE
# pure module so config load (no httpx needed) and these clients share the same rules. Re-exported.
from ..billing_options import (  # noqa: F401
    FUNDING_SOURCES,
    validate_default_limits,
    validate_funding_sources,
)
# 0.7.0: money is exact — request bodies carry amounts as JSON strings, never floats.
from ..money import money_text, to_money
from .models import (
    RecordUsageRequest,
    UsageMetadata,
    BillingBalanceResponse,
    BillingTransactionsResponse,
    BillingUsageRecordsResponse,
    BillingUsageSummaryResponse,
    CancelSubscriptionResponse,
    CheckoutSessionResponse,
    CheckoutInitResponse,
    CheckoutVerifyResponse,
    InvoicesResponse,
    PaymentMethodDeleteResponse,
    PaymentMethodSetDefaultResponse,
    PaymentMethodsResponse,
    PlansResponse,
    PortalSessionResponse,
    PromotionalCreditResponse,
    SubscriptionsResponse,
    TierChangeResponse,
    WebhookResponse,
)

logger = logging.getLogger("ab0t_quota.billing")


# =========================================================================
# Error types
# =========================================================================

class PaymentServiceError(Exception):
    """Structured error from the payment service."""

    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"Payment service error ({status_code}): {detail}")


class BillingServiceError(Exception):
    """Structured error from the billing service.

    `code` (0.6.8, optional, default None) carries billing's stable machine-readable
    error code from the response body (`{"detail", "code"}`) when billing sent
    one. Existing
    `BillingServiceError(status, detail)` constructions are unchanged."""

    def __init__(self, status_code: int, detail: str, code: Optional[str] = None,
                 body: Optional[dict] = None):
        self.status_code = status_code
        self.detail = detail
        self.code = code
        # `body` (0.6.10, optional, default None): billing's parsed JSON error body when it
        # sent one. Lets a caller read a STRUCTURED `detail` (e.g. the 402 reserve refusal's
        # available_balance / required_topup), which `detail` (a string) cannot carry.
        self.body = body
        super().__init__(f"Billing service error ({status_code}): {detail}")


class ReserveOutcome(str, Enum):
    """What a reserve attempt established (0.6.10, additive). See `ReserveResult`.

      RESERVED            2xx — a hold exists; `reservation_id` is set
      INSUFFICIENT_FUNDS  402 — billing refused: the org cannot fund the hold
      LIMITED             429 — a daily/monthly cap or the per-org reserve rate limit
                          (`reason` says which, from billing's body when it sent one)

    Anything else (5xx, 401/403, timeout, 4xx) is NOT an outcome — it raises
    `BillingServiceError`, so a caller fails CLOSED (never launches unreserved)."""

    RESERVED = "reserved"
    INSUFFICIENT_FUNDS = "insufficient_funds"
    LIMITED = "limited"


@dataclass(frozen=True)
class ReserveResult:
    """Typed answer from `BillingServiceClient.reserve_funds_result` (0.6.10, additive).

    Money is Decimal or None (None = billing did not say; never invented as 0)."""

    outcome: ReserveOutcome
    reservation_id: Optional[str] = None
    reserved_amount: Optional[Decimal] = None
    expires_at: Optional[str] = None
    available_balance: Optional[Decimal] = None
    requested_amount: Optional[Decimal] = None
    required_topup: Optional[Decimal] = None
    reason: Optional[str] = None
    request_id: Optional[str] = None
    raw: dict = field(default_factory=dict)
    #: 0.7.0: the funding sources billing says the hold may draw on, when billing echoes them
    #: (None = billing did not say — an older billing ignores a requested restriction).
    funding_sources: Optional[tuple] = None

    @property
    def reserved(self) -> bool:
        return self.outcome is ReserveOutcome.RESERVED


def _money_or_none(value: Any) -> Optional[Decimal]:
    """Decimal from a wire money value, or None when absent/unparseable (never 0)."""
    if value is None or value == "":
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return out if out.is_finite() else None


class RefundOutcome(str, Enum):
    """What a reservation refund attempt established (0.6.8).

    Answers the question a caller's alarm actually needs: "may a hold still be
    stranded?" (`hold_may_remain`). Classified ONLY from billing's stable error
    `code` — never from the free-text detail — and anything not positively
    recognised is FAILED (fail loud: a hold MAY remain).

      REFUNDED          2xx — the hold was released by this call
      ALREADY_TERMINAL  409 RESERVATION_NOT_ACTIVE — refunded/released/expired
                        earlier; nothing is held under this id
      ALREADY_SETTLED   409 RESERVATION_ALREADY_SETTLED — committed; the money is
                        accounted, nothing is held
      NOT_FOUND         404 RESERVATION_NOT_FOUND — no reservation/hold exists
      FAILED            anything else (5xx, auth, timeout, unknown code)
    """

    REFUNDED = "refunded"
    ALREADY_TERMINAL = "already_terminal"
    ALREADY_SETTLED = "already_settled"
    NOT_FOUND = "not_found"
    FAILED = "failed"

    @property
    def hold_may_remain(self) -> bool:
        return self is RefundOutcome.FAILED


_REFUND_CODE_OUTCOMES = {
    (409, "RESERVATION_NOT_ACTIVE"): RefundOutcome.ALREADY_TERMINAL,
    (409, "RESERVATION_ALREADY_SETTLED"): RefundOutcome.ALREADY_SETTLED,
    (404, "RESERVATION_NOT_FOUND"): RefundOutcome.NOT_FOUND,
}


#: `on_insufficient_funds` values billing's `/commit` accepts (0.6.10, additive). Absent = refuse.
ON_INSUFFICIENT_FUNDS_REFUSE = "refuse"
ON_INSUFFICIENT_FUNDS_RECORD_DEBT = "record_debt"


class CommitOutcome(str, Enum):
    """What a reservation commit established (0.6.10, additive). See `CommitResult`.

    Classified from the HTTP status and billing's stable error ``code`` — never the free text.

      COMMITTED           2xx — the usage is charged; no debt was recorded
      RECORDED_DEBT       2xx with ``unfunded_overrun > 0`` — charged in FULL, the part the org could
                          not fund recorded as debt (only when you sent ``on_insufficient_funds="record_debt"``)
      INSUFFICIENT_FUNDS  402 — refused: the overrun exceeds the hold + the org's funds. NOTHING was
                          charged and the hold is still live (it expires at $0 if nobody acts): retry
                          with ``on_insufficient_funds="record_debt"`` or decide otherwise (your policy)
      ALREADY_SETTLED     409 RESERVATION_ALREADY_SETTLED — the money is accounted; stop
      NOT_ACTIVE          409 RESERVATION_NOT_ACTIVE — refunded/released/expired: NO money was taken
                          for this usage; investigate (``settle_activation`` lands late usage)
      NOT_FOUND           404 RESERVATION_NOT_FOUND, or billing's uncoded ownership 404 — no live
                          reservation under this id for this org (``settle_activation`` if usage happened)
      CONFLICT            409 CONCURRENT_MODIFICATION / RESERVATION_COMMIT_CONFLICT — retry
      UNAVAILABLE         5xx, connect failure, timeout, transport error — billing's answer is UNKNOWN;
                          retrying the SAME commit is safe (billing replays a completed commit or
                          answers ALREADY_SETTLED)
      FAILED              anything else (400/401/403/422, an uncoded 409, an unknown code)
    """

    COMMITTED = "committed"
    RECORDED_DEBT = "recorded_debt"
    INSUFFICIENT_FUNDS = "insufficient_funds"
    ALREADY_SETTLED = "already_settled"
    NOT_ACTIVE = "not_active"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    UNAVAILABLE = "unavailable"
    FAILED = "failed"

    @property
    def accounted(self) -> bool:
        """True when the usage's money is on billing's books (this call or an earlier one)."""
        return self in (CommitOutcome.COMMITTED, CommitOutcome.RECORDED_DEBT, CommitOutcome.ALREADY_SETTLED)

    @property
    def hold_may_remain(self) -> bool:
        """True when a live hold may still exist under this reservation (act: retry, settle or refund)."""
        return self in (CommitOutcome.INSUFFICIENT_FUNDS, CommitOutcome.CONFLICT,
                        CommitOutcome.UNAVAILABLE, CommitOutcome.FAILED)

    @property
    def retryable(self) -> bool:
        """True when retrying the same commit unchanged may succeed."""
        return self in (CommitOutcome.CONFLICT, CommitOutcome.UNAVAILABLE)


_COMMIT_CODE_OUTCOMES = {
    (409, "RESERVATION_ALREADY_SETTLED"): CommitOutcome.ALREADY_SETTLED,
    (409, "RESERVATION_NOT_ACTIVE"): CommitOutcome.NOT_ACTIVE,
    (409, "CONCURRENT_MODIFICATION"): CommitOutcome.CONFLICT,
    (409, "RESERVATION_COMMIT_CONFLICT"): CommitOutcome.CONFLICT,
    (404, "RESERVATION_NOT_FOUND"): CommitOutcome.NOT_FOUND,
    # billing's /commit ownership guard answers an UNCODED 404 on purpose (no enumeration oracle)
    (404, None): CommitOutcome.NOT_FOUND,
}


def _classify_commit_error(status_code: int, code: Optional[str]) -> CommitOutcome:
    if status_code == 402:
        return CommitOutcome.INSUFFICIENT_FUNDS
    if status_code >= 500:
        return CommitOutcome.UNAVAILABLE
    return _COMMIT_CODE_OUTCOMES.get((status_code, code), CommitOutcome.FAILED)


@dataclass(frozen=True)
class CommitResult:
    """Typed answer from `BillingServiceClient.commit_reservation_result` (0.6.10, additive).

    Money is Decimal or None (None = billing did not say; never invented as 0). ``commit_mode`` is
    ``"record_debt"`` only when billing HONOURED that option (an older billing ignores it and leaves
    this None). ``status_code`` / ``code`` are set for error answers (``status_code`` None on 2xx
    and on a transport failure)."""

    outcome: CommitOutcome
    reservation_id: str
    reserved_amount: Optional[Decimal] = None
    actual_cost: Optional[Decimal] = None
    refunded_amount: Optional[Decimal] = None
    unfunded_overrun: Optional[Decimal] = None
    new_balance: Optional[Decimal] = None
    commit_mode: Optional[str] = None
    status_code: Optional[int] = None
    code: Optional[str] = None
    raw: dict = field(default_factory=dict)

    @property
    def accounted(self) -> bool:
        return self.outcome.accounted

    @property
    def hold_may_remain(self) -> bool:
        return self.outcome.hold_may_remain

    @property
    def retryable(self) -> bool:
        return self.outcome.retryable


def _wire_time(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _commit_request_body(
    org_id: str, reservation_id: str, *,
    actual_usage: Optional[dict],
    started_at: Any, stopped_at: Any,
    hourly_rate: Any, allocation_fee: Any,
    on_insufficient_funds: Optional[str],
    tool_id: str,
) -> dict:
    """The `/commit` body for `commit_reservation_result` (and `testing.FakeBilling`, so both refuse
    the same mistakes). Raises ValueError for a request billing would refuse or could not price."""
    if not reservation_id:
        raise ValueError("commit needs a reservation_id")
    if on_insufficient_funds not in (None, ON_INSUFFICIENT_FUNDS_REFUSE, ON_INSUFFICIENT_FUNDS_RECORD_DEBT):
        raise ValueError(
            "on_insufficient_funds must be None, %r or %r (got %r)"
            % (ON_INSUFFICIENT_FUNDS_REFUSE, ON_INSUFFICIENT_FUNDS_RECORD_DEBT, on_insufficient_funds))
    if (started_at is None) != (stopped_at is None):
        raise ValueError("started_at and stopped_at go together: send both (billing prices the usage) or neither")
    billing_priced = started_at is not None
    if on_insufficient_funds == ON_INSUFFICIENT_FUNDS_RECORD_DEBT and not billing_priced:
        raise ValueError(
            "on_insufficient_funds='record_debt' needs a billing-priced commit: send started_at and "
            "stopped_at (and hourly_rate / allocation_fee). Billing refuses to record debt for a "
            "caller-computed cost (422 RECORD_DEBT_REQUIRES_BILLING_PRICING).")
    if not billing_priced and not actual_usage:
        raise ValueError(
            "a commit needs either started_at + stopped_at (billing prices it — preferred) or "
            "actual_usage with a cost (deprecated caller-priced path)")
    body: dict = {"reservation_id": reservation_id}
    if actual_usage:
        body["actual_usage"] = dict(actual_usage)
    else:
        # Billing's /commit validates `actual_usage` as a usage record even when it prices the
        # commit itself; on that path the cost below is ignored (billing uses the inputs).
        body["actual_usage"] = {
            "org_id": org_id, "user_id": "", "tool_id": tool_id, "session_id": "",
            "cost": "0", "platform_fee": "0", "reservation_id": reservation_id,
        }
    if billing_priced:
        body["started_at"] = _wire_time(started_at)
        body["stopped_at"] = _wire_time(stopped_at)
        if hourly_rate is not None:
            body["hourly_rate"] = money_text(hourly_rate, name="hourly_rate")
        if allocation_fee is not None:
            body["allocation_fee"] = money_text(allocation_fee, name="allocation_fee")
    if on_insufficient_funds is not None:
        body["on_insufficient_funds"] = on_insufficient_funds
    return body


# =========================================================================
# Shared helpers
# =========================================================================

def _extract_detail(response: httpx.Response) -> str:
    """Extract error detail from an upstream response."""
    try:
        body = response.json()
        if isinstance(body, dict):
            detail = body.get("detail") or body.get("message") or body.get("error")
            if isinstance(detail, str) and detail.strip():
                return detail.strip()
    except Exception:
        pass
    text = (response.text or "").strip()
    return text[:500] if text else f"HTTP {response.status_code}"


def _extract_code(response: httpx.Response) -> Optional[str]:
    """Billing's stable machine-readable error code (top-level `code`), or None."""
    try:
        body = response.json()
    except Exception:
        return None
    if isinstance(body, dict):
        code = body.get("code")
        if isinstance(code, str) and code.strip():
            return code.strip()
    return None


def _extract_body(response: httpx.Response) -> Optional[dict]:
    """Billing's parsed JSON error body (a dict), or None."""
    try:
        body = response.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _api_key_headers(api_key: str) -> dict[str, str]:
    """Build auth headers from an opaque API key."""
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        if "." in api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        else:
            headers["X-API-Key"] = api_key
    return headers


# =========================================================================
# Payment Service Client
# =========================================================================

class PaymentServiceClient:
    """Async HTTP client for the payment service (port 8005).

    Handles: plans, checkout, portal, subscriptions, invoices, payment
    methods, setup intents, and webhook forwarding.
    """

    def __init__(self, base_url: str, api_key: str, timeout: float = 15.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        # Long-lived and used inside requests (the paid-router proxy routes): a caller
        # cancelled mid-request must not strand a pool slot, and an exhausted pool must
        # fail fast (pool wait 5 s, not the full timeout). See ab0t_quota/http_clients.py.
        self.client = http_clients.CancellationSafeAsyncClient(
            timeout=http_clients.bounded_timeout(timeout), name="payment",
        )

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.base_url}{path}"
        try:
            response = await self.client.request(
                method, url, headers=_api_key_headers(self.api_key), **kwargs,
            )
        except httpx.ConnectError as e:
            logger.warning("payment_unreachable url=%s error=%s", url, str(e))
            raise PaymentServiceError(503, "Payment service unreachable")
        except httpx.TimeoutException:
            logger.warning("payment_timeout url=%s", url)
            raise PaymentServiceError(504, "Payment service timeout")

        if response.status_code >= 400:
            detail = _extract_detail(response)
            logger.warning("payment_error url=%s status=%s detail=%s", url, response.status_code, detail)
            raise PaymentServiceError(response.status_code, detail)

        return response.json()

    async def close(self) -> None:
        await self.client.aclose()

    # --- Plans ---

    async def get_plans(self, org_id: str, provider_org: Optional[str] = None) -> PlansResponse:
        params: dict[str, str] = {"include_prices": "true"}
        if provider_org:
            params["provider_org"] = provider_org
        data = await self._request("GET", f"/checkout/{org_id}/plans", params=params)
        return PlansResponse.model_validate(data)

    # --- Checkout ---

    async def init_checkout(self) -> CheckoutInitResponse:
        data = await self._request("POST", "/checkout/init")
        return CheckoutInitResponse.model_validate(data)

    async def create_checkout_session(
        self, org_id: str, plan_id: str,
        success_url: str, cancel_url: str,
        customer_email: Optional[str] = None,
        session_token: Optional[str] = None,
        fingerprint: Optional[str] = None,
    ) -> CheckoutSessionResponse:
        body: dict[str, str] = {"success_url": success_url, "cancel_url": cancel_url}
        if customer_email:
            body["customer_email"] = customer_email
        if session_token:
            body["session_token"] = session_token
        if fingerprint:
            body["fingerprint"] = fingerprint
        data = await self._request("POST", f"/checkout/{org_id}/plan/{plan_id}", json=body)
        return CheckoutSessionResponse.model_validate(data)

    async def create_topup_session(
        self, org_id: str, amount: "Decimal | str | int",
        success_url: str, cancel_url: str,
    ) -> CheckoutSessionResponse:
        """``amount`` (USD): a Decimal, str or int (0.7.0: sent as a JSON string; a float still
        works but is deprecated — see ``ab0t_quota.money.to_money``)."""
        exact = to_money(amount, name="amount")
        data = await self._request("POST", f"/checkout/{org_id}/session", json={
            "amount": str(exact),
            "currency": "usd",
            "description": f"Balance top-up ${exact:.2f}",
            "mode": "payment",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "metadata": {"type": "account_funding", "org_id": org_id},
        })
        return CheckoutSessionResponse.model_validate(data)

    async def verify_checkout_session(
        self, session_id: str, process_if_complete: bool = True,
        verification_token: Optional[str] = None,
    ) -> CheckoutVerifyResponse:
        # Payment service now requires `verification_token` when
        # process_if_complete=True (returns 403 "Verification token is
        # required for session processing" otherwise). The token is minted
        # by `create_checkout_session` and is hashed into the Stripe session's
        # metadata; the caller is expected to stash the plaintext token and
        # replay it here.
        params: dict[str, str] = {"process_if_complete": str(process_if_complete).lower()}
        if verification_token:
            params["verification_token"] = verification_token
        data = await self._request(
            "GET", f"/checkout/sessions/{session_id}/verify",
            params=params,
        )
        return CheckoutVerifyResponse.model_validate(data)

    # --- Portal ---

    async def create_portal_session(self, org_id: str, return_url: str) -> PortalSessionResponse:
        data = await self._request("POST", f"/portal/{org_id}/session", json={"return_url": return_url})
        return PortalSessionResponse.model_validate(data)

    # --- Subscriptions ---

    async def get_subscriptions(self, org_id: str) -> SubscriptionsResponse:
        data = await self._request("GET", f"/subscriptions/{org_id}")
        return SubscriptionsResponse.model_validate(data)

    async def cancel_subscription(self, org_id: str, subscription_id: str) -> CancelSubscriptionResponse:
        data = await self._request("DELETE", f"/subscriptions/{org_id}/{subscription_id}")
        return CancelSubscriptionResponse.model_validate(data)

    # --- Invoices ---

    async def get_invoices(self, org_id: str, limit: int = 10, offset: int = 0) -> InvoicesResponse:
        data = await self._request("GET", f"/invoices/{org_id}/", params={"limit": limit, "offset": offset})
        return InvoicesResponse.model_validate(data)

    async def get_invoice_pdf_url(self, org_id: str, invoice_id: str) -> str:
        # Payment's actual download endpoint (the legacy /pdf path doesn't exist)
        url = f"{self.base_url}/invoices/v2/invoices/{org_id}/{invoice_id}/download"
        try:
            response = await self.client.request(
                "GET", url, headers=_api_key_headers(self.api_key), follow_redirects=False,
            )
        except httpx.ConnectError:
            raise PaymentServiceError(503, "Payment service unreachable")
        except httpx.TimeoutException:
            raise PaymentServiceError(504, "Payment service timeout")
        if response.status_code in (301, 302, 307, 308):
            return response.headers.get("location", "")
        if response.status_code >= 400:
            raise PaymentServiceError(response.status_code, _extract_detail(response))
        try:
            body = response.json()
            return body.get("url") or body.get("pdf_url") or ""
        except Exception:
            raise PaymentServiceError(502, "Unexpected invoice PDF response")

    # --- Payment Methods ---

    async def get_payment_methods(self, org_id: str) -> PaymentMethodsResponse:
        data = await self._request("GET", f"/payment-methods/{org_id}")
        return PaymentMethodsResponse.model_validate(data)

    async def set_default_method(self, org_id: str, method_id: str) -> PaymentMethodSetDefaultResponse:
        data = await self._request("PUT", f"/payment-methods/{org_id}/{method_id}/default")
        return PaymentMethodSetDefaultResponse.model_validate(data)

    async def remove_method(self, org_id: str, method_id: str) -> PaymentMethodDeleteResponse:
        data = await self._request("DELETE", f"/payment-methods/{org_id}/{method_id}")
        return PaymentMethodDeleteResponse.model_validate(data)

    # --- Webhook forwarding ---

    async def forward_webhook(self, body: bytes, stripe_signature: str) -> WebhookResponse:
        url = f"{self.base_url}/webhooks/stripe"
        headers = {"Content-Type": "application/json", "Stripe-Signature": stripe_signature}
        try:
            response = await self.client.request("POST", url, content=body, headers=headers)
        except httpx.ConnectError:
            raise PaymentServiceError(503, "Payment service unreachable")
        except httpx.TimeoutException:
            raise PaymentServiceError(504, "Payment service timeout")
        if response.status_code >= 400:
            raise PaymentServiceError(response.status_code, _extract_detail(response))
        data = response.json()
        return WebhookResponse.model_validate(data)


# =========================================================================
# Billing Service Client
# =========================================================================

class BillingServiceClient:
    """Async HTTP client for the billing service (port 8002).

    Handles: balance, usage, transactions, tier management.

    `service_name` is the CONSUMER's own mesh identity — the default `tool_id`
    for metering rows. Omit it only if callers pass `tool_id` explicitly or
    `AB0T_SERVICE_NAME` is set; there is no fallback literal.
    """

    def __init__(self, base_url: str, api_key: str, timeout: float = 15.0,
                 service_name: Optional[str] = None):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.service_name = (service_name or "").strip() or None
        # Same as PaymentServiceClient: cancellation-safe, pool wait capped (http_clients.py).
        self.client = http_clients.CancellationSafeAsyncClient(
            timeout=http_clients.bounded_timeout(timeout), name="billing",
        )

    def _resolve_tool_id(self, tool_id: Optional[str]) -> str:
        """Caller identity for a metering row: explicit arg → constructor
        `service_name` → `AB0T_SERVICE_NAME`. Never a hardcoded consumer name.

        Mirrors setup.py::_resolve_service_name's env knob so a consumer that
        already declared its identity gets this for free.
        """
        for candidate in (tool_id, self.service_name, os.getenv("AB0T_SERVICE_NAME")):
            if candidate and candidate.strip():
                return candidate.strip()
        logger.error(
            "record_resource_usage has no caller identity: pass tool_id=, "
            "construct BillingServiceClient(service_name=...), or export "
            "AB0T_SERVICE_NAME. The row is REFUSED — it will not be filed "
            "under another consumer's name."
        )
        raise ValueError(
            "record_resource_usage requires a caller identity. Supply one of: "
            "tool_id= argument, BillingServiceClient(service_name=...), or the "
            "AB0T_SERVICE_NAME environment variable."
        )

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.base_url}{path}"
        try:
            response = await self.client.request(
                method, url, headers=_api_key_headers(self.api_key), **kwargs,
            )
        except httpx.ConnectError as e:
            logger.warning("billing_unreachable url=%s error=%s", url, str(e))
            raise BillingServiceError(503, "Billing service unreachable")
        except httpx.TimeoutException:
            logger.warning("billing_timeout url=%s", url)
            raise BillingServiceError(504, "Billing service timeout")

        if response.status_code >= 400:
            detail = _extract_detail(response)
            logger.warning("billing_error url=%s status=%s detail=%s", url, response.status_code, detail)
            raise BillingServiceError(response.status_code, detail, code=_extract_code(response),
                                      body=_extract_body(response))

        return response.json()

    async def close(self) -> None:
        await self.client.aclose()

    async def get_balance(self, org_id: str) -> BillingBalanceResponse:
        data = await self._request("GET", f"/billing/{org_id}/balance")
        return BillingBalanceResponse.model_validate(data)

    async def get_usage_summary(self, org_id: str) -> BillingUsageSummaryResponse:
        # Billing's actual path: /billing/usage/{org}/summary (not /billing/{org}/usage/summary)
        data = await self._request("GET", f"/billing/usage/{org_id}/summary")
        return BillingUsageSummaryResponse.model_validate(data)

    async def get_usage_records(self, org_id: str, limit: int = 20, offset: int = 0) -> BillingUsageRecordsResponse:
        # Billing's actual path: /billing/usage/{org}/records
        data = await self._request("GET", f"/billing/usage/{org_id}/records", params={"limit": limit, "offset": offset})
        return BillingUsageRecordsResponse.model_validate(data)

    async def get_transactions(self, org_id: str, limit: int = 20, offset: int = 0) -> BillingTransactionsResponse:
        # No trailing slash — billing returns 307 then the proxy can't decode it
        data = await self._request("GET", f"/billing/{org_id}/transactions", params={"limit": limit, "offset": offset})
        return BillingTransactionsResponse.model_validate(data)

    async def set_tier(self, org_id: str, tier_id: str, reason: str = "checkout_complete", *,
                       default_limits: Optional[dict] = None) -> TierChangeResponse:
        """Set the org's tier in billing.

        ``default_limits`` (0.7.0, optional): the tier's money caps from YOUR config
        (``tiers[].default_limits`` → ``{"daily_limit": ..., "monthly_limit": ...}``, USD, > 0;
        ``null`` for a field clears a previous default). Omitted (the default) = the request body is
        exactly as before and billing leaves the account's limits untouched. The library's own
        tier changes send it automatically when your tier declares it."""
        body: dict = {"tier_id": tier_id, "reason": reason}
        if default_limits is not None:
            body["default_limits"] = validate_default_limits(default_limits, where="default_limits")
        data = await self._request("PUT", f"/billing/{org_id}/tier", json=body)
        return TierChangeResponse.model_validate(data)

    async def post_lifecycle_event(self, org_id: str, event: dict) -> dict:
        """Deliver one lifecycle event to billing over HTTPS (0.7.0) —
        ``POST /billing/{org_id}/lifecycle-events`` with this client's API key (the same auth as
        reserve). Returns billing's answer (``{"accepted": true, "outcome": ...}``); raises
        ``BillingServiceError`` for any non-2xx (503 = retry) and for connect/timeout (503/504).

        `LifecycleEmitter` calls this for you when no SNS topic is configured; you rarely call it
        directly. Exactly-once is billing's: resend the SAME event (same ``event_id``) to retry."""
        if not org_id:
            raise ValueError("post_lifecycle_event requires an org_id")
        data = await self._request("POST", f"/billing/{org_id}/lifecycle-events", json=event)
        return data if isinstance(data, dict) else {}

    async def record_usage(self, payload: "RecordUsageRequest | dict") -> dict:
        """Record a usage event in billing. Accepts a typed RecordUsageRequest
        (the typed path) or a raw dict (the legacy back-compat path). org_id is
        read from the body and used in the URL so callers don't pass it twice.

        Billing's contract: POST /billing/usage/{org_id}/ with body =
        RecordUsageRequest (org_id, user_id, tool_id, session_id, request_id,
        resource_type, reservation_id, cost, platform_fee, metadata). NOTE:
        billing has NO top-level `action` field — `action` lives in metadata,
        and billing IGNORES unknown top-level fields (metadata is the only
        propagating open channel). Omitting cost/platform_fee is the PRICED
        path (MINIMUM_USAGE_COST + balance debit); for metering rows use
        record_resource_usage which forces cost="0"/platform_fee="0".

        A RecordUsageRequest is dumped with exclude_none=True. A raw dict is
        passed through UNCHANGED (legacy back-compat — deprecated; migrate to
        the typed path / record_resource_usage). Legacy dicts are NOT validated
        through the forbid model so existing callers that send extra top-level
        keys do not start failing.
        """
        if isinstance(payload, RecordUsageRequest):
            body = payload.model_dump(exclude_none=True)
        else:
            body = payload
        org_id = body.get("org_id")
        if not org_id:
            raise BillingServiceError(400, "record_usage payload missing org_id")
        try:
            return await self._request("POST", f"/billing/usage/{org_id}/", json=body)
        except BillingServiceError:
            # Best-effort: usage recording failures must not crash the
            # caller's primary path. Log + return.
            logger.warning("record_usage failed for org=%s", org_id)
            return {}

    async def record_resource_usage(
        self, org_id: str, user_id: str, *,
        resource_type: str = "compute",
        session_id: str = "",
        reservation_id: Optional[str] = None,
        request_id: Optional[str] = None,
        tool_id: Optional[str] = None,
        metadata: Optional[dict] = None,
        cost: str = "0",
        platform_fee: str = "0",
        compute_time: float = 0.0,
    ) -> dict:
        """Record a metering/analytics usage row for an infra resource.

        This is the METERING path, NOT the money path. The actual charge is the
        reserve -> commit proration done by billing's lifecycle consumer at
        stop/delete. To avoid double-charging / cost fabrication, this row MUST
        send cost="0" + platform_fee="0" + reservation_id (a priced usage row
        next to the reservation's own commit would charge the usage twice).
        These defaults are baked in here so a metering caller can never enter
        billing's priced branch (MINIMUM_USAGE_COST floor + balance debit).

        resource_type is an OPEN string (public mesh). action + descriptive
        dimensions go in the metadata channel via UsageMetadata; never put a
        session token in session_id. Best-effort: returns {} on billing error.

        `tool_id` is the CALLER's identity. It used to default to one hard-coded
        consumer name, so every other consumer's rows were mis-attributed to
        that one service. It now resolves explicit arg → constructor
        `service_name` → `AB0T_SERVICE_NAME`, and REFUSES (ValueError, after an
        ERROR log) if none is available. A row with no identity is dropped
        loudly, never filed under someone else's name.
        """
        resolved_tool_id = self._resolve_tool_id(tool_id)
        req = RecordUsageRequest(
            org_id=org_id, user_id=user_id, tool_id=resolved_tool_id,
            session_id=session_id,
            request_id=request_id or f"sbx-{uuid4().hex[:12]}",
            resource_type=resource_type,
            reservation_id=reservation_id,
            cost=money_text(cost, name="cost"),
            platform_fee=money_text(platform_fee, name="platform_fee"),
            compute_time=compute_time,
            metadata=(metadata if isinstance(metadata, dict) else {}),
        )
        return await self.record_usage(req)

    async def settle_activation(
        self, org_id: str, *,
        settlement_key: str,
        observation: "SettlementObservation",
        reservation_id: Optional[str] = None,
        usage_record_id: Optional[str] = None,
    ) -> dict:
        """Settle usage that can no longer be committed — so late usage is billed, not lost.

        `POST /billing/{org_id}/settle`. Billing's `/commit` is state-guarded on a LIVE Redis
        reservation hash: past the reservation window it 404s and the revenue is **lost
        forever**. This endpoint is the durable, activation-scoped path — it needs no live
        hash, so a settlement arriving arbitrarily late still lands, in the correct
        three-bucket spend order.

        This method is the CALLER of that endpoint — without it, billing's settlement
        endpoint is a mechanism nobody invokes, and the money is still gone.

        ⚠️ `settlement_key` is the ONLY thing standing between a retry and a double-charge.
        Billing dedups it with a **DynamoDB conditional write that has NO TTL** — the dedup is
        durable and *eternal*, which is precisely the point (a 24h Redis window cannot dedup a
        settlement that arrives on day 3). Two consequences, both load-bearing:

          1. **Reusing a key across two genuinely different settlements silently refuses the
             second.** Uniqueness is a contract, not a nicety.
          2. **Pass `reservation_id`** — the same key billing's OWN SQS lifecycle consumer
             settles under (`settlement_key=reservation_id`). This is what
             makes the two settlement paths dedup **against each other**: if this library
             settles an event and the SNS copy of that same event is later delivered to
             billing's consumer, billing's DynamoDB condition refuses the second. Keying on
             anything else (e.g. `activation_id`) would open a **double-charge** — two keys,
             one usage, two debits.

        ⚠️ **THIS SENDS THE INPUTS, NOT A COST.**
        -----------------------------------------
        We send what we **OBSERVED** — when it started, when it stopped, the rate we were
        quoted — and **billing computes what it costs** with the one pricing rule it owns.

        This method used to send a pre-computed `actual_cost`, and that single field pushed the
        cost law across the mesh boundary: this library carried a **port of billing's
        proration**, as did the Go library. Three implementations of one money law. They were
        guarded by a frozen vector table — but *a copy kept in sync is still a copy*, and it
        stays equal only until the day it doesn't, silently.

          **A caller that cannot compute a cost cannot compute it wrong.**

        The library's proration was removed, not synchronised.
        **Do not reintroduce arithmetic here.** In particular: if `hourly_rate` is missing, do
        NOT invent one. Billing prices a rate-less runtime at **ZERO and ALERTS**
        (`settle_missing_hourly_rate`) — a fabricated price is worse than no price, and that
        policy lives in exactly one place. We do not duplicate it and we do not compete with it.

        Idempotent. A replay returns HTTP 200 with `replayed=true` and the ORIGINAL payload;
        no money moves.

        Raises `BillingServiceError`. The status codes are billing's `/settle` contract:
          * **409** — "not eligible for settlement": `/commit` already took this money, or the
            reservation is still live and `/commit` should be used. **The books are correct.**
            This is NOT an error and NOT a revenue loss — the caller must treat it as success.
          * **400** — invalid lifetime (`stopped_at < started_at`) or a negative computed cost
            (reachable only via a negative rate/fee — a caller sending garbage).
          * **404** — no billing account for this org.
          * **5xx / 503 / 504** — transient. The settlement did **not** land, or landed and the
            response was lost. **Retry** — never void, never assume. The durable key makes the
            retry safe in both readings.
        """
        body = {
            "settlement_key": settlement_key,
            **observation.to_settlement_payload(),
        }
        # Send absence as ABSENCE. `to_settlement_payload()` OMITS a money key it has no value
        # for rather than sending an explicit `null` — an always-present key whose value is
        # sometimes `None` defeats a `.get(k, default)` on the other side, which only defaults
        # on an ABSENT key.
        if reservation_id is not None:
            body["reservation_id"] = reservation_id
        if usage_record_id is not None:
            body["usage_record_id"] = usage_record_id

        return await self._request("POST", f"/billing/{org_id}/settle", json=body)

    async def apply_promotional_credit(
        self, org_id: str, amount: "Decimal | str | int",
        reason: str = "initial_credit",
        idempotency_key: Optional[str] = None,
    ) -> PromotionalCreditResponse:
        """Apply promotional/trial credits to an org's billing account.

        Idempotent — the billing service deduplicates on idempotency_key.
        Server enforces per-request and lifetime caps.

        ``amount``: a Decimal, str or int (0.7.0: sent as a JSON string; a float still works but
        is deprecated).
        """
        data = await self._request("POST", f"/billing/{org_id}/promotional-credit", json={
            "amount": money_text(amount, name="amount"),
            "reason": reason,
            "idempotency_key": idempotency_key or f"{org_id}:{reason}",
        })
        return PromotionalCreditResponse.model_validate(data)

    async def reset_subscription_credit(
        self, org_id: str,
        expected_source_tier: str,
        idempotency_key: str,
        reason: str = "downgrade_reset",
    ) -> dict:
        """Zero `subscription_credit` after a downgrade, with safety check.

        The endpoint compares the stored `subscription_credit_source_tier`
        against `expected_source_tier`. Mismatch → 409 (the credit came
        from a different subscription; don't wipe). Idempotent on
        `idempotency_key`.
        """
        return await self._request(
            "POST", f"/billing/{org_id}/reset-subscription-credit",
            json={
                "expected_source_tier": expected_source_tier,
                "idempotency_key": idempotency_key,
                "reason": reason,
            },
        )

    async def apply_credit_grant(
        self, org_id: str, amount: "Decimal | str | int",
        destination: str,
        lifecycle: str,
        idempotency_key: str,
        rollover_max: "Optional[Decimal | str | int]" = None,
        reason: str = "subscription_credit_grant",
        source: Optional[str] = None,
        source_tier: Optional[str] = None,
    ) -> dict:
        """Apply a credit grant per a consumer-declared lifecycle policy.

        Used by the subscription-invoice webhook handler to land
        subscription-bundled credits on an org's billing account per
        the consumer's TierConfig.credit_grant policy.

        Args:
          org_id: target org.
          amount: grant amount (positive) — a Decimal, str or int (0.7.0: sent as a JSON
                  string; a float still works but is deprecated). Same for rollover_max.
          destination: "balance" | "credit_balance" | "subscription_credit".
          lifecycle: "persistent" | "use_it_or_lose_it" |
                     "rollover_unlimited" | "rollover_capped".
          rollover_max: required iff lifecycle == "rollover_capped".
          idempotency_key: typically the source invoice ID, so Stripe
                           webhook redelivery is naturally idempotent.
          reason: audit-log reason tag.

        Returns the billing-service response payload (UpdateBalanceResponse
        shape) on success. Raises BillingServiceError on non-2xx.
        """
        body: dict = {
            "amount": money_text(amount, name="amount"),
            "destination": destination,
            "lifecycle": lifecycle,
            "idempotency_key": idempotency_key,
            "reason": reason,
        }
        if rollover_max is not None:
            body["rollover_max"] = money_text(rollover_max, name="rollover_max")
        if source is not None:
            body["source"] = source
        if source_tier is not None:
            body["source_tier"] = source_tier
        return await self._request(
            "POST", f"/billing/{org_id}/apply-credit-grant", json=body,
        )

    # --- Reservation lifecycle ---

    async def reserve_funds(
        self, org_id: str, user_id: str, estimated_cost: str,
        tool_id: str = "default", session_id: str = "",
        operation_type: str = "api_call", metadata: Optional[dict] = None,
        request_id: Optional[str] = None,
        *, funding_sources: Optional[list] = None,
    ) -> Optional[str]:
        """Reserve funds before provisioning. Returns reservation_id or None on 402.

        `funding_sources` (0.7.0, optional): which of billing's buckets may pay for this hold —
        see `reserve_funds_result`. Omitted = the body is exactly as before.

        operation_type default aligns with billing's ReservationRequest default
        ("api_call"). The client
        always sends operation_type on the wire, so billing never applies its
        own default; matching the defaults keeps callers that rely on the
        default sending the value billing's contract would have chosen (it also
        feeds billing's fallback idempotency fingerprint). Pass an explicit
        value (e.g. the resource_type) to categorise the reservation.

        `request_id` (0.6.10, optional): billing's idempotency key for this
        reserve — a retry with the same id returns the SAME reservation instead
        of a second hold. Omitted (the default) = the body is exactly as before
        and billing falls back to its short-lived request fingerprint. Use one id
        per launch attempt, never one per resource (a restarted resource is a new
        lifetime and needs a new reservation).
        """
        try:
            data = await self._request("POST", f"/billing/{org_id}/reserve", json=self._reserve_body(
                org_id, user_id, estimated_cost, tool_id=tool_id, session_id=session_id,
                operation_type=operation_type, metadata=metadata, request_id=request_id,
                funding_sources=funding_sources,
            ))
            return data.get("reservation_id")
        except BillingServiceError as e:
            if e.status_code == 402:
                return None
            raise

    @staticmethod
    def _reserve_body(org_id: str, user_id: str, estimated_cost: Any, *, tool_id: str,
                      session_id: str, operation_type: str, metadata: Optional[dict],
                      request_id: Optional[str], funding_sources: Optional[list] = None) -> dict:
        body = {
            "org_id": org_id, "user_id": user_id, "tool_id": tool_id,
            "estimated_cost": money_text(estimated_cost, name="estimated_cost"),
            "session_id": session_id, "operation_type": operation_type,
            "metadata": metadata or {},
        }
        if request_id is not None:
            body["request_id"] = request_id
        if funding_sources is not None:
            # Validated BEFORE any network (ValueError) — a typo must never silently widen or
            # empty what may pay.
            body["funding_sources"] = validate_funding_sources(funding_sources)
        return body

    async def reserve_funds_result(
        self, org_id: str, user_id: str, estimated_cost: Any, *,
        tool_id: str = "default", session_id: str = "",
        operation_type: str = "api_call", metadata: Optional[dict] = None,
        request_id: Optional[str] = None,
        funding_sources: Optional[list] = None,
    ) -> ReserveResult:
        """Reserve funds and say WHAT happened (0.6.10, additive) — see ReserveOutcome.

        Same request as `reserve_funds` (which is unchanged). Differences:
          * 402 keeps billing's numbers (`available_balance`, `requested_amount`,
            `required_topup`) instead of collapsing to None;
          * 429 is an outcome (`LIMITED`, `reason` = billing's `error` code such as
            `daily_limit_exceeded`, or `rate_limited` when billing sent only text);
          * every other failure RAISES `BillingServiceError` (fail closed).

        `funding_sources` (0.7.0, optional): which of billing's money buckets may pay for this hold
        — any of ``"balance"`` (paid cash), ``"subscription_credit"``, ``"credit_balance"``
        (granted/promotional credit). Omitted = every bucket (the body is exactly as before).
        Validated before any network (ValueError). `ResourceMeter` sends it for you from
        ``pricing.products.<product>.funding_sources``. Needs a billing that supports the option;
        when billing echoes the list it is on ``ReserveResult.funding_sources``.
        """
        body = self._reserve_body(
            org_id, user_id, estimated_cost, tool_id=tool_id, session_id=session_id,
            operation_type=operation_type, metadata=metadata, request_id=request_id,
            funding_sources=funding_sources,
        )
        try:
            data = await self._request("POST", f"/billing/{org_id}/reserve", json=body)
        except BillingServiceError as e:
            if e.status_code not in (402, 429):
                raise
            body = e.body if isinstance(e.body, dict) else {}
            detail = body.get("detail") if isinstance(body.get("detail"), dict) else {}
            if e.status_code == 402:
                return ReserveResult(
                    outcome=ReserveOutcome.INSUFFICIENT_FUNDS,
                    available_balance=_money_or_none(detail.get("available_balance")),
                    requested_amount=_money_or_none(detail.get("requested_amount")),
                    required_topup=_money_or_none(detail.get("required_topup")),
                    reason=str(detail.get("error") or "insufficient_balance"),
                    request_id=request_id, raw=body,
                )
            return ReserveResult(
                outcome=ReserveOutcome.LIMITED,
                reason=str(detail.get("error") or "rate_limited"),
                request_id=request_id, raw=body,
            )
        data = data if isinstance(data, dict) else {}
        reservation_id = data.get("reservation_id")
        if not reservation_id:
            # A 2xx without an id is not a reservation we can commit or refund.
            raise BillingServiceError(502, "Billing reserve answered without a reservation_id")
        echoed = data.get("funding_sources")
        return ReserveResult(
            outcome=ReserveOutcome.RESERVED,
            reservation_id=str(reservation_id),
            reserved_amount=_money_or_none(data.get("reserved_amount")),
            expires_at=(str(data["expires_at"]) if data.get("expires_at") else None),
            available_balance=_money_or_none(data.get("available_balance")),
            request_id=request_id, raw=data,
            funding_sources=(tuple(str(s) for s in echoed) if isinstance(echoed, list) else None),
        )

    async def commit_reservation(
        self, org_id: str, reservation_id: str,
        actual_usage: Optional[dict] = None,
    ) -> bool:
        """Commit a reservation after successful provisioning.

        .. deprecated:: 0.7.0
           Use `commit_reservation_result()`. Billing validates ``actual_usage`` as a usage record,
           so a call without ``actual_usage`` (or with ``{}``, the default) cannot succeed: billing
           refuses it and this returns False — the same False as "no such reservation" or "billing
           down". `commit_reservation_result()` sends the shape billing accepts (or the
           billing-priced form: ``started_at`` / ``stopped_at`` / ``hourly_rate`` /
           ``allocation_fee``) and says what happened. Behaviour of this method is unchanged.
        """
        try:
            await self._request("POST", f"/billing/{org_id}/commit", json={
                "reservation_id": reservation_id,
                "actual_usage": actual_usage or {},
            })
            return True
        except BillingServiceError:
            return False

    async def commit_reservation_result(
        self, org_id: str, reservation_id: str, *,
        actual_usage: Optional[dict] = None,
        started_at: Any = None,
        stopped_at: Any = None,
        hourly_rate: Any = None,
        allocation_fee: Any = None,
        on_insufficient_funds: Optional[str] = None,
        tool_id: Optional[str] = None,
    ) -> CommitResult:
        """Commit a reservation and say WHAT happened (0.6.10, additive) — see CommitOutcome.

        `commit_reservation` (bool) is unchanged. Prefer the billing-priced form: pass
        ``started_at`` / ``stopped_at`` (datetimes or ISO strings) with ``hourly_rate`` /
        ``allocation_fee`` and billing prices the usage with its own cost law; ``actual_usage`` may
        then be omitted (the library sends the usage-record shape billing validates).

        ``on_insufficient_funds`` — YOUR policy for this commit when the usage exceeds the hold AND
        the org's funds: None / ``"refuse"`` = billing's default (402 → ``INSUFFICIENT_FUNDS``,
        nothing charged); ``"record_debt"`` = charge in full and record the shortfall as debt
        (``RECORDED_DEBT`` with ``unfunded_overrun``; billing also alerts ops and publishes
        ``funds_exhausted`` with trigger ``commit_overrun``). ``record_debt`` requires the
        billing-priced form.

        Raises ValueError (before any network) for a request billing would refuse or could not
        price. Never raises for a billing answer or a transport failure (``UNAVAILABLE``).
        """
        body = _commit_request_body(
            org_id, reservation_id,
            actual_usage=actual_usage, started_at=started_at, stopped_at=stopped_at,
            hourly_rate=hourly_rate, allocation_fee=allocation_fee,
            on_insufficient_funds=on_insufficient_funds,
            tool_id=(tool_id or self.service_name or os.getenv("AB0T_SERVICE_NAME") or "default"),
        )
        try:
            data = await self._request("POST", f"/billing/{org_id}/commit", json=body)
        except BillingServiceError as e:
            outcome = _classify_commit_error(e.status_code, e.code)
            if outcome in (CommitOutcome.UNAVAILABLE, CommitOutcome.FAILED):
                logger.warning("billing_commit_not_accounted reservation=%s status=%s code=%s outcome=%s",
                               reservation_id, e.status_code, e.code, outcome.value)
            return CommitResult(outcome=outcome, reservation_id=reservation_id,
                                status_code=e.status_code, code=e.code,
                                raw=(e.body if isinstance(e.body, dict) else {}))
        except (httpx.HTTPError, ValueError) as e:
            # A transport failure other than connect/timeout (which _request maps to 503/504), or a
            # 2xx whose body is not JSON: billing's answer is unknown — never read as committed.
            logger.warning("billing_commit_answer_unknown reservation=%s error=%s", reservation_id, e)
            return CommitResult(outcome=CommitOutcome.UNAVAILABLE, reservation_id=reservation_id)
        data = data if isinstance(data, dict) else {}
        unfunded = _money_or_none(data.get("unfunded_overrun"))
        commit_mode = data.get("commit_mode")
        return CommitResult(
            outcome=(CommitOutcome.RECORDED_DEBT if unfunded is not None and unfunded > 0
                     else CommitOutcome.COMMITTED),
            reservation_id=str(data.get("reservation_id") or reservation_id),
            reserved_amount=_money_or_none(data.get("reserved_amount")),
            actual_cost=_money_or_none(data.get("actual_cost")),
            refunded_amount=_money_or_none(data.get("refunded_amount")),
            unfunded_overrun=unfunded,
            new_balance=_money_or_none(data.get("new_balance")),
            commit_mode=(str(commit_mode) if commit_mode else None),
            raw=data,
        )

    async def refund_reservation(
        self, org_id: str, reservation_id: str, reason: str = "cancelled",
    ) -> bool:
        """Refund a reservation (launch failure, cancellation).

        True only when billing released the hold now (2xx); False for ANY other
        answer. Unchanged since 0.6.7. Use `refund_reservation_outcome` to tell
        "nothing was held" from "a hold may be stranded"."""
        return (await self.refund_reservation_outcome(org_id, reservation_id, reason)) is RefundOutcome.REFUNDED

    async def refund_reservation_outcome(
        self, org_id: str, reservation_id: str, reason: str = "cancelled",
    ) -> RefundOutcome:
        """Refund a reservation and say WHAT happened (0.6.8) — see RefundOutcome.

        Never raises for a billing answer, a connect failure or a timeout (those
        are FAILED — `_request` maps them to 503/504); any OTHER transport error
        propagates exactly as `refund_reservation` always did. Idempotent from the caller's side:
        refunding an already-refunded reservation is ALREADY_TERMINAL, never a
        second refund (billing's refund Lua gates on status == 'active')."""
        try:
            await self._request("POST", f"/billing/{org_id}/refund", json={
                "reservation_id": reservation_id,
                "reason": reason,
            })
            return RefundOutcome.REFUNDED
        except BillingServiceError as e:
            return _REFUND_CODE_OUTCOMES.get((e.status_code, e.code), RefundOutcome.FAILED)
