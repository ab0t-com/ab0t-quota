"""Publish this service's price list (``pricing.products``) to billing once per start (0.7.1, additive).

Why: a usage event tells billing a rate (``hourly_rate`` / ``allocation_fee``, plus the ``product`` and
``variant`` in its metadata). Without the price list billing has nothing to check that rate against —
a forgotten or wrong rate is billed as sent. With it, billing can compare every event with the prices
you declared once in ``quota-config.json``. Your prices stay where they are: the library already reads
them from ``pricing.products`` for ``ResourceMeter``; this module only sends the same table to billing.

Wire (the same in the Go library — shared vectors ``tests/price_list_golden_*.json``)::

    PUT {billing}/billing/price-list/{service_name}
    X-API-Key: <the service's billing key>        X-Service-Name: <service_name>
    {"schema": "ab0t.price_list.v1", "service_name": "...", "version": "sha256:<64 hex>",
     "products": {<product>: {["funding_sources": [...],] "variants": {<variant>:
                  {"allocation_price": "<money>", "default": <bool>, "price_per_hour": "<money>"}}}},
     "published_by": "ab0t-quota/<version>"}

* Money travels as JSON strings in the canonical text (``money.format_money``: no exponent, no
  trailing zeros, ``"0"``) — the Go library's ``billing.Money.String()`` writes the same text.
* ``version`` is ``"sha256:" + sha256(canonical JSON of products)`` — keys sorted at every level, no
  spaces, UTF-8. The same config gives the same version from either library, so a re-publish of an
  unchanged price list is recognisably the same (billing answers ``unchanged``).
* The rules are ``strict_price_book``'s: every variant states ``price_per_hour`` (> 0) and
  ``allocation_price`` (>= 0), at most 6 decimal places; ``funding_sources`` (when declared) names
  billing's buckets. Billing also refuses a product or variant id containing ``#`` and more than 500
  variants in one list — refused here first. A price list that breaks them is not published (logged),
  never "fixed". Billing recomputes ``version`` from ``products`` and refuses a mismatch (422).

Delivery: one attempt per process start, in the BACKGROUND (startup never waits for billing). 2xx =
done. 5xx / timeout / connection error = retried with capped backoff (30, 60, 120, 300 s, then every
300 s) until billing acknowledges or the service stops. 404 = this billing has no price-list route yet
(logged once, no retry). Any other 4xx = refused (logged once with the status, no retry — a retry
would be refused the same way). The outcome is in the capability snapshot (``price_list``, plus
``price_list_publish_attempts`` / ``price_list_publish_failures``). Off switch:
``"billing_integration": {"price_list": false}``.

0.7.3 — a 403 is different: it means billing has not (yet) bound this service name to the calling
account, which changes on billing's side without a restart here. It is retried RARELY: every
``REFUSED_403_RETRY_SECONDS`` (6 h), at most ``REFUSED_403_MAX_RETRIES`` (28: one week), with a
capability string that says what it means (``refused(403: billing has not bound …)``; shared with the
Go library, tests/money_safety_golden_20261128.json). After the last retry it stops until restart.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Any, Mapping, Optional

from .billing_options import validate_funding_sources
from .money import MoneyError, config_money, format_money

logger = logging.getLogger("ab0t_quota.price_list")

PRICE_LIST_SCHEMA = "ab0t.price_list.v1"
PRICE_LIST_PATH = "/billing/price-list/{service_name}"
#: billing accepts at most this many variants in one price list (and no '#' in a product or variant id)
MAX_VARIANTS = 500
#: capped backoff between retries (seconds); module constants so tests can shrink them
RETRY_BACKOFF_SECONDS = (30, 60, 120, 300)
RETRY_MAX_INTERVAL_SECONDS = 300

OUTCOME_PUBLISHED = "published"
OUTCOME_RETRY = "retry"
OUTCOME_UNSUPPORTED = "unsupported"
OUTCOME_REFUSED = "refused"

#: 0.7.3 — a 403 (billing has not bound this service name to the calling account) is retried rarely.
REFUSED_403_RETRY_SECONDS = 21600
REFUSED_403_MAX_RETRIES = 28
_NOT_BOUND = ("billing has not bound this service name to your account yet — not a key problem; run "
              "authsetup status and send its price-list request to ab0t support")
REFUSED_403_RETRYING_STATE = f"refused(403: {_NOT_BOUND}; retrying every 6h)"
REFUSED_403_GAVE_UP_STATE = (f"refused(403: {_NOT_BOUND}; gave up after {REFUSED_403_MAX_RETRIES} retries — "
                             f"restart the service to try again)")


class PriceListError(ValueError):
    """The declared ``pricing`` section cannot be published (it breaks the price rules)."""


def declared_products(config: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """``pricing.products`` when the config declares one (a non-empty object), else None."""
    pricing = config.get("pricing") if isinstance(config, Mapping) else None
    products = pricing.get("products") if isinstance(pricing, Mapping) else None
    return products if isinstance(products, Mapping) and products else None


def canonical_products(products: Mapping[str, Any]) -> dict:
    """The price table as it goes on the wire (and into the version hash). Raises PriceListError
    naming every problem — the same rules ``strict_price_book`` applies."""
    if not isinstance(products, Mapping) or not products:
        raise PriceListError("pricing.products is empty")
    problems: list = []
    out: dict = {}
    total_variants = 0
    for product_id, product in products.items():
        if "#" in str(product_id):  # billing keys its rows with '#' — refused there, so refused here first
            problems.append(f"{product_id}: a product id may not contain '#'")
        if not isinstance(product, Mapping):
            problems.append(f"{product_id}: not an object")
            continue
        entry: dict = {}
        if "funding_sources" in product:
            try:
                entry["funding_sources"] = validate_funding_sources(
                    product["funding_sources"], where=f"{product_id}.funding_sources")
            except ValueError as e:
                problems.append(str(e))
        variants = product.get("variants")
        if not isinstance(variants, Mapping) or not variants:
            problems.append(f"{product_id}: no variants")
            continue
        entry["variants"] = {}
        total_variants += len(variants)
        for variant_id, v in variants.items():
            if "#" in str(variant_id):
                problems.append(f"{product_id}:{variant_id}: a variant id may not contain '#'")
            v = v if isinstance(v, Mapping) else {}
            prices: dict = {}
            for name, positive in (("price_per_hour", True), ("allocation_price", False)):
                raw = v.get(name)
                if raw is None:
                    problems.append(f"{product_id}:{variant_id} missing {name}")
                    continue
                try:
                    value = config_money(raw, where=f"{product_id}:{variant_id} {name}")
                except MoneyError as e:
                    problems.append(str(e))
                    continue
                if not value.is_finite() or value < 0 or (positive and value == 0):
                    problems.append(f"{product_id}:{variant_id} {name}={raw!r} is not allowed")
                    continue
                prices[name] = format_money(value)
            if len(prices) == 2:
                entry["variants"][str(variant_id)] = {
                    "allocation_price": prices["allocation_price"],
                    "default": v.get("default") is True,
                    "price_per_hour": prices["price_per_hour"],
                }
        out[str(product_id)] = entry
    if total_variants > MAX_VARIANTS:
        problems.append(f"{total_variants} variants in total (billing accepts at most {MAX_VARIANTS})")
    if problems:
        raise PriceListError("pricing.products cannot be published: " + "; ".join(problems))
    return out


def canonical_json(value: Any) -> str:
    """Keys sorted at every level, no whitespace, UTF-8 (the Go library writes the same bytes)."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def price_list_version(canonical: Mapping[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(canonical).encode("utf-8")).hexdigest()


def build_price_list(service_name: str, products: Mapping[str, Any], *, published_by: str) -> dict:
    """The PUT body. Raises PriceListError when the prices break the rules."""
    name = (service_name or "").strip()
    if not name:
        raise PriceListError("a service name is required to publish a price list")
    canonical = canonical_products(products)
    return {
        "schema": PRICE_LIST_SCHEMA,
        "service_name": name,
        "version": price_list_version(canonical),
        "products": canonical,
        "published_by": published_by,
    }


def classify_status(status: int) -> str:
    """What one HTTP answer means for the publisher."""
    if 200 <= status < 300:
        return OUTCOME_PUBLISHED
    if status == 404:
        return OUTCOME_UNSUPPORTED
    if status >= 500 or status == 429 or status == 408:
        return OUTCOME_RETRY
    return OUTCOME_REFUSED


async def publish_price_list(body: Mapping[str, Any], *, billing_url: str, api_key: str,
                             timeout: float = 5.0, client: Any = None) -> tuple:
    """ONE attempt. Returns (outcome, status_or_None). Never raises (a transport error is RETRY)."""
    import httpx

    url = billing_url.rstrip("/") + PRICE_LIST_PATH.format(service_name=body["service_name"])
    headers = {"X-API-Key": api_key, "X-Service-Name": body["service_name"],
               "Content-Type": "application/json"}
    payload = canonical_json(body).encode("utf-8")
    try:
        if client is not None:
            resp = await client.put(url, content=payload, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=timeout) as c:
                resp = await c.put(url, content=payload, headers=headers)
    except Exception as e:  # timeout / connection refused / DNS: billing is down, try again later
        logger.warning("price list publish error service=%s error=%s", body["service_name"], type(e).__name__)
        return OUTCOME_RETRY, None
    return classify_status(resp.status_code), resp.status_code


async def run_price_list_publisher(body: Mapping[str, Any], *, billing_url: str, api_key: str,
                                   caps: Optional[dict] = None, client: Any = None,
                                   sleep: Any = asyncio.sleep) -> str:
    """Publish once; on a retryable answer keep trying with capped backoff until acknowledged.
    Updates ``caps`` in place (the capability snapshot). Returns the final outcome; a CancelledError
    (the service is stopping) propagates."""
    caps = caps if caps is not None else {}
    attempt = 0
    refused_403_retries = 0
    service, version = body["service_name"], body["version"]
    while True:
        attempt += 1
        caps["price_list_publish_attempts"] = attempt
        outcome, status = await publish_price_list(body, billing_url=billing_url, api_key=api_key, client=client)
        if outcome == OUTCOME_PUBLISHED:
            caps["price_list"] = f"published({version})" if attempt == 1 else \
                f"published({version}, after {attempt - 1} retries)"
            logger.info("price list published service=%s version=%s attempt=%d", service, version, attempt)
            return outcome
        caps["price_list_publish_failures"] = caps.get("price_list_publish_failures", 0) + 1
        if outcome == OUTCOME_UNSUPPORTED:
            caps["price_list"] = "unsupported(404: this billing has no price-list route)"
            logger.warning("price list NOT published service=%s: billing answered 404 (no price-list route "
                           "yet) — not retried; usage is billed at the rates your events send", service)
            return outcome
        if outcome == OUTCOME_REFUSED and status == 403:
            # 0.7.3: not a key problem — billing has not bound this service name to this account.
            # That is fixed on billing's side (or by re-running setup) without a restart here, so
            # retry rarely, capped, and say what it means.
            if refused_403_retries >= REFUSED_403_MAX_RETRIES:
                caps["price_list"] = REFUSED_403_GAVE_UP_STATE
                logger.error("price list REFUSED by billing service=%s status=403 — %s; gave up after %d "
                             "retries (restart the service to try again)", service, _NOT_BOUND,
                             refused_403_retries)
                return outcome
            refused_403_retries += 1
            caps["price_list"] = REFUSED_403_RETRYING_STATE
            logger.error("price list REFUSED by billing service=%s status=403 — %s. Retrying in %ds "
                         "(%d of %d); billing cannot check usage rates for this service until it lands",
                         service, _NOT_BOUND, REFUSED_403_RETRY_SECONDS, refused_403_retries,
                         REFUSED_403_MAX_RETRIES)
            await sleep(REFUSED_403_RETRY_SECONDS)
            continue
        if outcome == OUTCOME_REFUSED:
            caps["price_list"] = f"refused({status})"
            logger.error("price list REFUSED by billing service=%s status=%s — not retried (a retry would be "
                         "refused the same way); check the service's billing key and its permissions", service, status)
            return outcome
        delay = min(RETRY_BACKOFF_SECONDS[min(attempt - 1, len(RETRY_BACKOFF_SECONDS) - 1)],
                    RETRY_MAX_INTERVAL_SECONDS)
        caps["price_list"] = f"retrying(attempt {attempt})"
        logger.warning("price list not yet published service=%s attempt=%d status=%s next_retry_s=%d — "
                       "billing cannot check usage rates for this service until it lands",
                       service, attempt, status, delay)
        await sleep(delay)


def price_list_enabled(config: Mapping[str, Any]) -> bool:
    """``billing_integration.price_list`` (default true). Only an explicit ``false`` turns it off."""
    bi = config.get("billing_integration") if isinstance(config, Mapping) else None
    return not (isinstance(bi, Mapping) and bi.get("price_list") is False)


__all__ = [
    "PRICE_LIST_SCHEMA", "PRICE_LIST_PATH", "PriceListError", "declared_products", "canonical_products",
    "canonical_json", "price_list_version", "build_price_list", "classify_status", "publish_price_list",
    "run_price_list_publisher", "price_list_enabled",
    "OUTCOME_PUBLISHED", "OUTCOME_RETRY", "OUTCOME_UNSUPPORTED", "OUTCOME_REFUSED",
]
