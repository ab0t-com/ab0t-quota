"""Billing / payment URL + API-key environment names — ONE family (0.7.0).

The canonical names are the ones ``authsetup connect billing`` / ``authsetup connect payment``
print when they mint your scoped key, so what the CLI tells you to set is what this library reads:

    BILLING_SERVICE_URL       BILLING_SERVICE_API_KEY
    PAYMENT_SERVICE_URL       PAYMENT_SERVICE_API_KEY

Precedence (the first SET, NON-EMPTY value wins):

    URL   <SVC>_SERVICE_URL  >  AB0T_MESH_<SVC>_URL (deprecated)  >  the library's built-in default
    key   <SVC>_SERVICE_API_KEY  >  AB0T_MESH_<SVC>_API_KEY (deprecated)  >  AB0T_MESH_API_KEY

* A deprecated name still works in 0.7.x. Using it logs ONE warning per process (per name) that
  names the canonical replacement.
* ``AB0T_MESH_API_KEY`` is the shared mesh credential (also used by bridge mode and the CLI). It
  stays a supported last fallback for the billing/payment key and is NOT deprecated.
* When a canonical and a deprecated name are BOTH set to different values, the canonical one is
  used and ONE warning says so (two keys for one service is almost always a leftover).
* Values are never logged — only which variable a value came from.

These names are this mesh's own published contract (the CLI prints them for exactly this purpose),
which is why they are read even though they carry no ``AB0T_``/``QUOTA_`` prefix. Every read is a
literal name below, so the env-read census attributes each one.
"""

from __future__ import annotations

import logging
import os
from typing import Optional, Tuple

logger = logging.getLogger("ab0t_quota.mesh_env")

__all__ = [
    "CANONICAL_ENV",
    "DEPRECATED_ENV",
    "canonical_service_url",
    "resolve_service_url",
    "resolve_service_api_key",
    "service_api_key",
]

#: service -> (URL name, API-key name) — the names `authsetup connect <service>` prints.
CANONICAL_ENV = {
    "billing": ("BILLING_SERVICE_URL", "BILLING_SERVICE_API_KEY"),
    "payment": ("PAYMENT_SERVICE_URL", "PAYMENT_SERVICE_API_KEY"),
}

#: service -> (deprecated URL name, deprecated API-key name). Read until a future MINOR removes them.
DEPRECATED_ENV = {
    "billing": ("AB0T_MESH_BILLING_URL", "AB0T_MESH_BILLING_API_KEY"),
    "payment": ("AB0T_MESH_PAYMENT_URL", "AB0T_MESH_PAYMENT_API_KEY"),
}

_warned: set = set()


def _nonempty(value: Optional[str]) -> Optional[str]:
    return value if value else None


def _warn_once(key: str, message: str, *args) -> None:
    if key in _warned:
        return
    _warned.add(key)
    logger.warning(message, *args)


def note_deprecated(deprecated_name: str, canonical_name: str, service: str) -> None:
    """One warning per process for a deprecated name that supplied a value."""
    _warn_once(
        f"deprecated:{deprecated_name}",
        "DEPRECATED env %s supplied the %s value — rename it to %s (the name `authsetup connect "
        "%s` prints). %s still works in 0.7.x.",
        deprecated_name, service, canonical_name, service, deprecated_name)


def note_conflict(canonical_name: str, deprecated_name: str) -> None:
    """One warning per process when both names are set to different values."""
    _warn_once(
        f"conflict:{deprecated_name}",
        "%s and the deprecated %s are BOTH set, to different values — using %s. Remove %s.",
        canonical_name, deprecated_name, canonical_name, deprecated_name)


def canonical_service_url(service: str) -> Tuple[Optional[str], Optional[str]]:
    """(canonical name, value or None) for ``<SVC>_SERVICE_URL``."""
    if service == "billing":
        return "BILLING_SERVICE_URL", _nonempty(os.getenv("BILLING_SERVICE_URL"))
    if service == "payment":
        return "PAYMENT_SERVICE_URL", _nonempty(os.getenv("PAYMENT_SERVICE_URL"))
    return None, None


def resolve_service_url(service: str, deprecated_value: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """(value, source env name) from the canonical name, else the deprecated value the caller
    read (``AB0T_MESH_<SVC>_URL``). (None, None) = use the built-in default."""
    canonical_name, canonical = canonical_service_url(service)
    deprecated_name = DEPRECATED_ENV.get(service, (f"AB0T_MESH_{service.upper()}_URL", None))[0]
    deprecated_value = _nonempty(deprecated_value)
    if canonical:
        if deprecated_value and deprecated_value != canonical:
            note_conflict(canonical_name, deprecated_name)
        return canonical, canonical_name
    if deprecated_value:
        if canonical_name:
            note_deprecated(deprecated_name, canonical_name, service)
        return deprecated_value, deprecated_name
    return None, None


def resolve_service_api_key(service: str) -> Tuple[str, Optional[str]]:
    """(key or "", source env name or None) for billing / payment. See the module docstring."""
    if service == "billing":
        canonical_name, canonical = "BILLING_SERVICE_API_KEY", _nonempty(os.getenv("BILLING_SERVICE_API_KEY"))
        deprecated_name, deprecated = "AB0T_MESH_BILLING_API_KEY", _nonempty(os.getenv("AB0T_MESH_BILLING_API_KEY"))
    elif service == "payment":
        canonical_name, canonical = "PAYMENT_SERVICE_API_KEY", _nonempty(os.getenv("PAYMENT_SERVICE_API_KEY"))
        deprecated_name, deprecated = "AB0T_MESH_PAYMENT_API_KEY", _nonempty(os.getenv("AB0T_MESH_PAYMENT_API_KEY"))
    else:
        raise KeyError(f"unknown mesh service: {service}")
    if canonical:
        if deprecated and deprecated != canonical:
            note_conflict(canonical_name, deprecated_name)
        return canonical, canonical_name
    if deprecated:
        note_deprecated(deprecated_name, canonical_name, service)
        return deprecated, deprecated_name
    shared = _nonempty(os.getenv("AB0T_MESH_API_KEY"))
    if shared:
        return shared, "AB0T_MESH_API_KEY"
    return "", None


def service_api_key(service: str) -> str:
    """The billing / payment API key ("" when none is set)."""
    return resolve_service_api_key(service)[0]


def _reset_warnings_for_tests() -> None:
    """Forget which warnings were emitted (tests only)."""
    _warned.clear()
