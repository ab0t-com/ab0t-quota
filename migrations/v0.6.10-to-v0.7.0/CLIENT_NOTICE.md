# Client notice — ab0t-quota 0.7.0

*Copy/paste to any team whose service depends on `ab0t-quota`.*

---

**Subject: ab0t-quota 0.7.0: the library no longer ships tiers; billing/payment env vars use the names `authsetup connect` prints; lifecycle events reach billing over HTTPS with no SNS topic; money is never a float.**

**ab0t-quota 0.7.0** is a MINOR release. No method signature changed incompatibly and every new
option is off unless you declare it. Five things can change for an existing service:

| What | 0.6.10 | 0.7.0 |
|---|---|---|
| `ab0t_quota.tiers.DEFAULT_TIERS` | a built-in four-tier catalog written for one particular service | still imports; **using it raises `QuotaConfigError` (QUOTA-CFG-004)** with the fix |
| Billing / payment env names | `AB0T_MESH_BILLING_API_KEY`, `AB0T_MESH_PAYMENT_API_KEY`, `AB0T_MESH_BILLING_URL`, `AB0T_MESH_PAYMENT_URL` (then `AB0T_MESH_API_KEY`) | **`BILLING_SERVICE_API_KEY`, `PAYMENT_SERVICE_API_KEY`, `BILLING_SERVICE_URL`, `PAYMENT_SERVICE_URL` first** (what `authsetup connect billing|payment` prints); the old names still work with one deprecation warning each; `AB0T_MESH_API_KEY` is still the last fallback |
| Lifecycle emitter (`app.state.quota_emitter`) | built only with `billing_integration.cost_resource_key` | built whenever `enable_paid=True` and a billing API key is set |
| Lifecycle events with no SNS topic | could not reach billing (stops settled late, heartbeats were voided) | sent over HTTPS to billing with your billing API key |
| Money values | some amounts were `float` and went on the wire as JSON numbers | exact `Decimal`, sent as JSON strings; a `float` still works with one deprecation warning; prices with more than 6 decimal places are refused at startup; computed amounts round UP to 6 decimal places, as billing does |

## What to do

```bash
ab0t-quota @ git+https://github.com/ab0t-com/ab0t-quota.git@v0.7.0
```

1. **Do you import `DEFAULT_TIERS`?** Check: `grep -rn 'DEFAULT_TIERS' .`
   If yes, declare your tiers in your own `quota-config.json` (`"tiers": [...]`) and use
   `load_tiers(config)`. In tests, build a `dict[str, TierConfig]` with the limits the test needs.
   To keep the exact 0.6.10 values, export them once from the old version and paste the output into
   your config:

   ```bash
   python -m venv /tmp/abq-0610 && /tmp/abq-0610/bin/pip install -q \
     "ab0t-quota @ git+https://github.com/ab0t-com/ab0t-quota.git@v0.6.10"
   /tmp/abq-0610/bin/python -c '
   import json
   from ab0t_quota.tiers import DEFAULT_TIERS
   print(json.dumps({"tiers": [{
       "tier_id": t.tier_id, "display_name": t.display_name, "description": t.description,
       "sort_order": t.sort_order, "features": sorted(t.features), "upgrade_url": t.upgrade_url,
       "default_per_user_fraction": t.default_per_user_fraction,
       "limits": {k: v.limit for k, v in t.limits.items()},
   } for t in sorted(DEFAULT_TIERS.values(), key=lambda t: t.sort_order)]}, indent=2))'
   ```

   Then delete the resource keys and features your service does not have — the old catalog was
   written for a different service.

2. **Env vars.** When convenient, rename:
   `AB0T_MESH_BILLING_API_KEY` → `BILLING_SERVICE_API_KEY`,
   `AB0T_MESH_PAYMENT_API_KEY` → `PAYMENT_SERVICE_API_KEY`,
   `AB0T_MESH_BILLING_URL` → `BILLING_SERVICE_URL`,
   `AB0T_MESH_PAYMENT_URL` → `PAYMENT_SERVICE_URL`.
   **If you already set a new name to a different value than the old one, the new one now wins**
   (a startup warning says so) — make them equal or remove the old one.

3. **Lifecycle emitter.** If your service has `enable_paid=True` and a billing key but no
   `billing_integration.cost_resource_key`, it now gets a lifecycle emitter, and at startup the
   library resolves a durable outbox store for it (the DynamoDB table `ab0t_quota_outbox`, or a
   durable Redis — the same rules as before). If none is available your service **still starts**;
   lifecycle billing is OFF and an ERROR names the fix. Not metering anything? Opt out:
   `"billing_integration": {"lifecycle": false}`. A service that sets `cost_resource_key` keeps the
   existing rule (no durable outbox = refuse to start).

4. **Metering over SNS with `ab0t-quota[billing]`?** In 0.6.10 that extra did not install `boto3`
   (the SNS client), so every lifecycle event was lost with only a warning
   (`No module named 'boto3'`). 0.7.0's `[billing]` includes it — install with the extra. If a topic
   is configured and `boto3` is still missing, the emitter now refuses at startup
   (`LifecycleDependencyError`, naming the fix) instead of dropping events.

   **No SNS topic? Nothing to do.** Lifecycle events now go to
   `POST {billing}/billing/{org_id}/lifecycle-events` with your billing API key. A configured topic
   (`outbox.sns_topic_arn` or `AB0T_MESH_SNS_LIFECYCLE_TOPIC_ARN`) keeps SNS — and since 0.7.0 a
   topic declared only in `quota-config.json` is honoured too. To keep exactly the 0.6.10 transport
   on a hand-built emitter: `LifecycleEmitter(..., transport="sns")`.

5. **Money: pass `Decimal` or `str`, not `float`.** Every amount the library takes or sends is an
   exact decimal with at most 6 decimal places, and request bodies carry it as a JSON string.
   - Find floats passed as money:
     `grep -rnE 'apply_promotional_credit|apply_credit_grant|create_topup_session|reserve_funds|hourly_rate=|allocation_fee=|estimated_cost=|initial_credits' .`
     and change `12.5` → `Decimal("12.50")` (or `"12.50"`). A float still works in 0.7.x, converted
     through its text with one `DeprecationWarning` per process — but binary noise such as
     `0.1 + 0.2` (`0.30000000000000004`) is kept, and billing may refuse it.
   - Check your `pricing.products` prices have **at most 6 decimal places** (startup now refuses
     more, naming the price). Writing a price as a string (`"0.125"`) is always exact.
   - Amounts the library computes (rate × time, the `ResourceMeter` hold estimate) **round UP to
     6 decimal places** — away from zero, at most one micro-unit ($0.000001) — the same rule billing
     uses, so the library's number equals billing's. Your own cost arithmetic:
     `ab0t_quota.money.cost_for(rate, duration)` gives billing's rule (hourly rate × time, ROUND_UP
     to 6 places), exactly.
   - The top-up route now answers 422 for an amount with more than 6 decimal places.

## New, opt-in

- `pricing.products.<product>.funding_sources` — which of billing's buckets (`balance`,
  `subscription_credit`, `credit_balance`) may pay for a product; sent on every reserve by
  `ResourceMeter` and `BudgetChecker`. Needs a billing that supports it.
- `tiers[].default_limits` — default daily / monthly money caps (USD, > 0; `null` clears) sent to
  billing whenever the library sets an org's tier.
- `BillingServiceClient.commit_reservation()` is deprecated — use `commit_reservation_result()`.
- `ab0t_quota.money` — exact money helpers (`to_money`, `parse_money`, `format_money`,
  `cost_for`, …), the same rules as the Go library. `PlanPrice.amount_decimal` /
  `SubscriptionItem.amount_decimal` give exact amounts from payment responses.
- Floats as money are deprecated (see step 5).
- Org-level low-balance events: `billing.funds_low` with `trigger="balance_threshold"` and no
  reservation (`event.is_org_level`, `event.threshold`) reaches your `on_funds_low` hook with
  `run=None` — handle `run is None` if you register that hook.
- `enforcement.allow_unknown_tier: true` admits requests whose tier provider failed, without a limit
  (default `false`: fail closed, as before). Same key as the Go library.
- Auth-event webhooks: a delivery that carries the Standard Webhooks headers (`webhook-*`, which the
  auth service sends) must verify them — a timestamp more than 5 minutes from your clock is refused
  (401) as a replay. **Keep your servers' clocks synced (NTP).** During a webhook-secret rotation set
  `AB0T_AUTH_WEBHOOK_SECRET_PREVIOUS` to the old secret (comma-separated for several).

Full details: `CHANGELOG.md`, section 0.7.0 → "Upgrading from 0.6.10".
