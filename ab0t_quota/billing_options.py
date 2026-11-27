"""Client-declared billing options, validated once (0.7.0). Pure: no network, no optional deps.

Two options a client declares in ITS OWN ``quota-config.json`` and the library carries to billing:

* ``pricing.products.<product>.funding_sources`` — which of billing's money buckets may pay for a
  reservation of that product: any of ``"balance"`` (paid cash), ``"subscription_credit"``
  (credit a subscription granted) and ``"credit_balance"`` (promotional / granted credit). These
  are billing's own bucket names; the library never learns what a product is. Absent = every
  bucket may pay (billing's behaviour before the option existed).
* ``tiers[].default_limits`` — the tier's default money caps, ``{"daily_limit": ...,
  "monthly_limit": ...}`` in USD, sent as ``default_limits`` when the library sets an org's tier in
  billing. Per field: a number > 0 = the cap; ``null`` = this tier has no default cap (clears one a
  previous tier set); absent = leave the account's value alone. Absent block = today's request.

Both are refused at config load when invalid — a typo must never silently widen what may pay, or
turn a cap into "unlimited".
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

__all__ = ["FUNDING_SOURCES", "DEFAULT_LIMIT_KEYS", "validate_funding_sources",
           "validate_default_limits"]

#: Billing's own money buckets.
FUNDING_SOURCES = ("balance", "subscription_credit", "credit_balance")

#: The money caps billing accepts on a tier change.
DEFAULT_LIMIT_KEYS = ("daily_limit", "monthly_limit")


def validate_funding_sources(value: Any, *, where: str = "funding_sources") -> list:
    """Return ``value`` as a list of bucket names, or raise ValueError naming ``where``.

    A non-empty list of `FUNDING_SOURCES`, no duplicates. An empty list is refused: it would mean
    "nothing may pay", so every reserve would fail — omit the key to allow every bucket."""
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{where} must be a list of {list(FUNDING_SOURCES)}, got {value!r}")
    if not value:
        raise ValueError(f"{where} is empty — nothing could pay; omit it to allow every bucket "
                         f"({list(FUNDING_SOURCES)})")
    out: list = []
    for item in value:
        if item not in FUNDING_SOURCES:
            raise ValueError(f"{where} contains {item!r}; allowed: {list(FUNDING_SOURCES)}")
        if item in out:
            raise ValueError(f"{where} lists {item!r} twice")
        out.append(item)
    return out


def validate_default_limits(value: Any, *, where: str = "default_limits") -> dict:
    """Return the JSON body for billing's ``default_limits`` (only the declared keys; amounts as
    decimal strings, ``None`` kept), or raise ValueError naming ``where``.

    Keys: ``daily_limit`` / ``monthly_limit`` only; each a number > 0 (USD) or null. 0 is refused:
    billing stores 0 as "no cap", so it would silently mean UNLIMITED."""
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be an object with daily_limit and/or monthly_limit, "
                         f"got {value!r}")
    unknown = sorted(set(value) - set(DEFAULT_LIMIT_KEYS))
    if unknown:
        raise ValueError(f"{where}: unknown key(s) {unknown}; allowed: {list(DEFAULT_LIMIT_KEYS)}")
    if not value:
        raise ValueError(f"{where} is empty — declare daily_limit and/or monthly_limit, or omit it")
    out: dict = {}
    for key in DEFAULT_LIMIT_KEYS:
        if key not in value:
            continue
        raw = value[key]
        if raw is None:
            out[key] = None
            continue
        if isinstance(raw, bool):
            raise ValueError(f"{where}.{key} must be a number > 0 or null, got {raw!r}")
        try:
            amount = Decimal(str(raw))
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError(f"{where}.{key} must be a number > 0 or null, got {raw!r}")
        if not amount.is_finite() or amount <= 0:
            raise ValueError(f"{where}.{key} must be > 0 (0 would mean UNLIMITED in billing; use "
                             f"null to clear a cap), got {raw!r}")
        out[key] = str(amount)
    return out
