# ab0t-quota

Shared quota, rate-limiting, and tier enforcement library for the [ab0t mesh network](https://ab0t.com). Any service in the mesh can use this library to enforce usage limits, manage billing tiers, and gate features — without building its own rate-limiting infrastructure.

## Try it in 2 commands

No account, no credential, no cloud, nothing to provision:

```bash
python -m ab0t_quota provision --local   # starts a conforming local Redis
AB0T_QUOTA_OFFLINE=true python -m ab0t_quota preflight   # verifies it, contacts nothing
```

`provision --local` brings up a Redis that satisfies every requirement the
library enforces at boot; `preflight` re-runs those same checks read-only and
prints exactly what it resolved and from where. Neither command contacts the
mesh, creates cloud resources, or needs a mesh credential — **you can evaluate
this library end-to-end before talking to anyone.**

When you want the full commercial surface (tiers, checkout, invoices, the
customer portal), that needs a mesh credential — see the quickstart.

> **Ready to integrate?** → **[5-minute quickstart for external clients](docs/quickstart.md)**.
> One-line FastAPI wiring, one config file. Both engine-local and bridge
> (HTTPS-only) deployment modes covered.

## What it does

- **Tier-based limits** — your own tiers (declared in `quota-config.json`) with per-resource limits and optional default money caps
- **Three counter types** — Gauges (concurrent resources), Rates (sliding-window), Accumulators (monthly spend)
- **Per-org and per-user enforcement** — Org-level limits with optional per-user sub-quotas
- **Self-service increase requests** — Users request higher limits, admins approve/deny
- **Per-org overrides** — Enterprise customers get custom limits without a new tier
- **Drop-in FastAPI middleware** — One line to add rate limiting to any service
- **Alerts** — Webhook and log dispatchers when usage crosses warning/critical thresholds
- **DynamoDB persistence** — Redis is the hot path; DynamoDB backs up state for recovery
- **Feature gating** — Check if a tier includes a feature (e.g. `gpu_access`, `sso`)
- **Idempotency** — Built-in deduplication prevents double-counting on retries
- **Metered resources** — `ResourceMeter` runs reserve → started → priced heartbeats → stop/refund in one helper; typed billing answers (`ReserveResult`, `CommitResult`, `RefundOutcome`) and `billing.funds_low` / `billing.funds_exhausted` events routed to your hooks (`ab0t_quota.billing`, `[billing]` extra)
- **Local billing fake** — `ab0t_quota.billing.testing.FakeBilling` tests your billing integration without a billing service

## Install

```bash
# requirements.txt
ab0t-quota @ git+https://github.com/ab0t-com/ab0t-quota.git

# With optional extras
ab0t-quota[billing] @ git+https://github.com/ab0t-com/ab0t-quota.git    # billing/payment surface, ResourceMeter (incl. boto3 for SNS lifecycle events)
ab0t-quota[webhooks] @ git+https://github.com/ab0t-com/ab0t-quota.git   # httpx for webhook alerts
ab0t-quota[dynamo] @ git+https://github.com/ab0t-com/ab0t-quota.git     # aioboto3 for DynamoDB persistence
ab0t-quota[all] @ git+https://github.com/ab0t-com/ab0t-quota.git        # everything

# Pin to a release tag (use the latest tag from the repo's Releases page)
ab0t-quota @ git+https://github.com/ab0t-com/ab0t-quota.git@v0.7.3

# Local development
pip install -e ".[dev]"
```

Python dependencies: `redis`, `pydantic`, `fastapi`. **Infrastructure
prerequisites are real — see [docs/requirements.md](docs/requirements.md)**:
a declared Redis meeting the startup gate contract (or bridge mode), the
DynamoDB tables (pre-created, or opted-in `storage.auto_create_tables`), and
mesh credentials. The CLI does the legwork ([docs/cli.md](docs/cli.md)):

```bash
python -m ab0t_quota provision --emit compose|terraform|acl|iam  # conforming
                        # infra artifacts, emitted from the enforcing gates —
                        # applied by YOU; it never touches your cloud
python -m ab0t_quota preflight   # CI: "would this boot?", read-only, typed exits
python -m ab0t_quota doctor      # humans/auditors: production POSTURE, graded,
                                 # honest about what it could not check
```

Startup refusals carry stable `QUOTA-CFG-nnn` codes shared with the Go
runtime — [docs/error-codes.md](docs/error-codes.md).

## Quick start

```python
from fastapi import FastAPI
from ab0t_quota import setup_quota

app = FastAPI()
setup_quota(app)        # one line — reads quota-config.json (required)
```

Since 0.7 a missing `quota-config.json`, a missing `tiers` array, or an
undeclared Redis is a **startup error naming the fix** — the library declares
what it needs and never invents infrastructure or policy.

Plus `quota-config.json` next to your service and your mesh credentials as
env vars: the billing / payment keys `authsetup connect billing|payment`
prints (`BILLING_SERVICE_API_KEY`, `PAYMENT_SERVICE_API_KEY` — or one shared
`AB0T_MESH_API_KEY`) and `AB0T_CONSUMER_ORG_ID` for the paid surface. See
[Billing and payment environment variables](#billing-and-payment-environment-variables).

### Optional: react to auth events (signups, logins, etc.)

The lib provides a generic registry for auth-event handlers. Register
your own logic with `@on_auth_event("auth.user.registered")` and the
lib mounts the receiver, verifies HMACs, and auto-subscribes with auth.
The same pattern works for every event type auth delivers to webhooks:
`auth.user.registered`, `auth.user.login`, `org.member.added`,
`org.member.removed` and `auth.agent.suspended`. Other auth event names
(for example `org.created`) are not delivered to your receiver, so a
handler on them never runs.

```python
from ab0t_quota.auth_events import on_auth_event

@on_auth_event("auth.user.registered")
async def grant_initial_credit(event):
    user_id = event["data"]["user_id"]
    # ...whatever you want
```

**Full guide:** [docs/auth-events.md](docs/auth-events.md) — covers
registration patterns, available event types, reusable primitives
(`PinStore`, `resolve_billing_org`, `grant_initial_credit_for_user`),
6 handler cookbook recipes, lifecycle, configuration reference,
operator workflows, and testing.

**Sign-up gift for people who join with an existing account (0.7.1, opt-in).**
`auth.user.registered` is sent only for a new account. With
`"auth_events": {"grant_on_member_joined": true}` the library also gives your
tier's sign-up grant on auth's `org.member.added`, once per person per company,
on the person's own workspace when the event names it (`data.workspace_org_id`).

Then in a route:

```python
@app.post("/widgets")
async def create_widget(request: Request, user):
    quota = request.app.state.quota
    await quota.check_bundle(user.org_id, "widget", user_id=user.user_id)  # raises 429 if denied
    widget = await provision(...)
    await quota.increment_bundle(user.org_id, "widget", user_id=user.user_id)
    return widget
```

That's the whole API surface for 95% of consumers. See
[**docs/quickstart.md**](docs/quickstart.md) for the full walkthrough
(config schema, deployment modes, payment surface, cost cap auto-enforcement,
per-user fairness).

For low-level access to the engine and counter primitives (advanced use),
see the [Advanced API](#advanced-api) section below.

## Rate-limiting middleware

One line to protect any FastAPI service:

```python
app.add_middleware(
    QuotaGuard,
    engine=engine,
    resource_key="api.requests_per_hour",
)
```

The middleware extracts `org_id` from the JWT (via `request.state.user`), checks the rate counter, returns `429` with a structured error body when denied, and adds `X-Quota-Limit` / `X-Quota-Remaining` headers to every response. Health, docs, and metrics paths are exempt by default.

By default the middleware **fails closed** — if Redis is unavailable, requests get `503` rather than bypassing quota. Set `fail_open=True` if your service prefers availability over enforcement.

## Counter types

| Type | Behaviour | Use case | Example |
|------|-----------|----------|---------|
| **Gauge** | Inc on create, dec on destroy | Current resource level | Concurrent sandboxes, active CPU cores |
| **Rate** | Sliding window, auto-expires | Request throughput | API calls per hour |
| **Accumulator** | Monotonic within period, resets on boundary | Spend tracking | Monthly compute cost (USD) |

## Idempotency keys

Every gauge `increment`/`decrement` call accepts an `idempotency_key`. Its ONE job is to make a
retried call of the SAME lifecycle event a no-op, while a genuinely NEW event still applies. Get
this wrong and you get exactly the bug class 0.6.4–0.6.5 fixed: a gauge that silently drifts and
never comes back down.

**The rule: the key must carry a component that cannot repeat across two distinct activations of
the same recyclable id.** A resource/container id alone is NOT enough — pools and warm-starts reuse
ids, so `counter:lifecycle:end:{container_id}` computes the IDENTICAL key for two different
activations. The second one is then silently treated as a duplicate of the first and dropped — the
gauge sticks high (or, depending which side collides, a create is dropped and the gauge undercounts).

Use ONE of:
- **An activation/claim generation**, bumped on every reactivation, as a trailing segment:
  `counter:lifecycle:end:{resource_id}:{claim_generation}` (the convention this library's own
  consumers use — see `sandbox app/quota.py`).
- **A fresh UUID per lifecycle event**, when no reliable generation counter is available (e.g. a
  synthetic/out-of-band cleanup with no resource row in hand): `counter:lifecycle:end:{resource_id}:evt:{uuid4}`.
  If the call can genuinely retry itself (not one-shot) and you need that retry to dedup, derive the
  UUID deterministically from something stable across the retry (e.g. `uuid5(NAMESPACE_URL, f"{resource_id}:{started_at}")`)
  instead of minting a fresh random one per call — a random id per call defeats dedup for a real retry.

**Common mistake:** keying on the resource/container id alone, with no generation or UUID component.
`ab0t_quota.counters.gauge.guard_idempotency_key` runs on every gauge mutation and WARNS (by
default) when a key looks like this bare shape; set `AB0T_QUOTA_STRICT_IDEMPOTENCY_KEYS=1` to make
it a hard refusal instead. The warning text names this section.

## Keeping usage correct (self-healing counters)

The Redis counter is a **cache**, never the authority. Each resource declares a
`counter_type`, and the engine knows that type's **source of truth** and reconciles the
cache against it. Wiring the truth source is **purely additive** — wire neither provider
and the engine behaves exactly as it always has.

| Counter type | Source of truth | Provider you wire |
|---|---|---|
| **Gauge** (concurrency / live level) | a **live count** of what actually exists right now (your product rows / the cloud) | `observed_usage_provider` |
| **Accumulator** (metered spend this period) | a **re-sum of your durable event ledger** for the current period (the past is real — a stopped sandbox still owes this month's cost) | `accumulator_usage_provider` |
| **Rate** (windowed throughput) | the TTL'd window counter **is** the truth (self-heals on window roll) | none |

### Wire the truth sources

```python
setup_quota(
    app,
    config_path="quota-config.json",
    # GAUGE truth: a LIVE existence count of the consumer's product rows.
    #   fn(org_id) -> {resource_key: {"total": float, "per_user": {user_id: float}}}
    observed_usage_provider=count_live_resources,
    # ACCUMULATOR truth: RE-SUM the durable event ledger for the CURRENT period.
    #   fn(org_id) -> {resource_key: period_total}   (or {resource_key: {"total": ...}})
    accumulator_usage_provider=sum_period_ledger,
)
```

Both callbacks may be sync or async, are bounded by `truth_provider_timeout_seconds`
(default 10s), and return **only the keys they can observe** — a missing key means "no
observation", never an affirmative zero (absence never wipes a counter).

### Recount-before-deny

Before the engine denies on the cached number, it recomputes true usage from the
resource's type source, repairs a stale cache, and only denies if the truth is really at
the limit. A gauge stuck high from a lost `-1` can never wrongly block a user.

On a **truth-source outage** the fail direction is **type-aware**, because the two types
drift in opposite directions:

- **Gauge → fail OPEN** — a stale gauge must never block. A gauge only drifts *high*
  (lost decrements), so the engine allows + alerts (`reason=recount_fail_open`); any
  over-admission is bounded and healed by the reconciler.
- **Accumulator → keep the deny** (fail-to-last-known, `reason=recount_source_unavailable_kept_deny`).
  A ledger-backed meter is monotonic within its period with no lost-decrement drift, so
  "cache says over limit" is real spend — allowing it would let spend blow past the cap.
  A genuinely-wrong meter cache is corrected by `reconcile_org` / read-repair, never by fail-open.
- **Rate → unchanged** (the window is already truth).

### `reconcile_org` — the "Recalculate usage" button

`reconcile_org(org_id, resource_key=None)` recomputes **every** resource (or one) from
its type truth, repairs the counter, and returns a structured before→after. It is
**idempotent and safe to call anytime** — it only ever sets a counter to derived truth.
This is what backs a user-facing **"Recalculate usage"** button — the consumer exposes it
behind an endpoint of its own (e.g. `POST /api/quotas/recalculate`).

```python
report = await quota.reconcile_org(org_id)   # `quota` = the QuotaContext from setup_quota
# {
#   "org_id": "org_123",
#   "resources": {
#     "sandbox.concurrent":    {"counter_type": "gauge",       "before": 5, "after": 0,
#                               "changed": True,  "source": "provider", "status": "repaired"},
#     "sandbox.monthly_cost":  {"counter_type": "accumulator", "before": 42.0, "after": 42.0,
#                               "changed": False, "source": "ledger",   "status": "in_sync"},
#     "api.requests_per_hour": {"counter_type": "rate", "status": "skipped_rate"},
#   }
# }
```

Per-resource `status`: `repaired` | `in_sync` | `skipped_rate` | `no_truth_source` |
`no_observation` | `truth_unavailable`.

### Read-repair

`get_usage(org_id)` (the QuotaContext `usage()` / your billing page) opportunistically
recomputes from truth and repairs a drifted cache before returning, so the number a user
sees is honest and self-healing. It is throttled per-org
(`AB0T_QUOTA_READ_REPAIR_THROTTLE_SECONDS`, default 60s) and best-effort — a repair
failure never breaks the read.

### Detection

Every recount-repair and every `reconcile_org` repair emits
`quota.drift_detected{org, resource, type, delta}` (scrapeable Redis counters + optional
webhook), so drift is visible even as it self-heals.

### Troubleshooting: "usage looks wrong"

The number self-heals on the next read or denial. To force it immediately, call
`reconcile_org(org_id)` (or click the **Recalculate usage** button). **Never hand-edit the
Redis counter** — a manual `SET` is a new lie the next reconcile overwrites, and it
bypasses the drift metric. The counter is a cache of a derived truth; fix the truth (or
reconcile), not the cache.

## Tiers

The library ships **no tier catalog**. Your tiers — their names, limits,
features, prices and money caps — are your policy: declare them once in the
`tiers` array of your `quota-config.json` (see
[`quota-config.example.json`](quota-config.example.json) for the full schema)
and `setup_quota` loads them. A missing `tiers` array is a startup error
(`QUOTA-CFG-004`).

Up to 0.6.10, `ab0t_quota.tiers.DEFAULT_TIERS` exported a built-in catalog
written for one particular service. Since 0.7.0 the name still imports, but
using it raises `QuotaConfigError` (`QUOTA-CFG-004`) naming the fix — it is
never silently replaced by different limits. If you relied on it, see
`migrations/v0.6.10-to-v0.7.0/CLIENT_NOTICE.md` for a one-command export of
the 0.6.10 values into your own config.

### Default money caps per tier (`default_limits`)

A tier may declare default daily / monthly money caps (USD). Whenever the
library sets an org's tier in billing (checkout completion, the webhook
fallback), it sends them as billing's `default_limits`:

<!-- doc-exec: fragment (one tier entry, not a whole config — the complete, executable config ships as quota-config.example.json) -->
```json
{ "tiers": [ { "tier_id": "free", "display_name": "Free",
               "limits": { "api.requests_per_hour": 1000 },
               "default_limits": { "daily_limit": 5, "monthly_limit": 50 } } ] }
```

Each value must be `> 0` (billing stores `0` as "no cap", so `0` is refused at
startup rather than silently meaning unlimited); `null` clears a cap a lower
tier set (e.g. on `pro`: `"monthly_limit": null`). A tier without
`default_limits` sends exactly the request it always did, and billing leaves the
account's limits alone.

## 429 response format

When a request is denied, the engine returns a structured error designed for end-user display:

```json
{
  "error": "quota_exceeded",
  "resource": "sandbox.concurrent",
  "current": 5,
  "limit": 5,
  "tier": "starter",
  "message": "You've reached the max of 5 sandboxes on Starter. Upgrade to Pro for up to 25.",
  "upgrade_url": "/billing/upgrade"
}
```

Messages are human-readable, tier-aware, and include upgrade hints. No technical jargon.

## Architecture

```
Service --> QuotaEngine.check() --> Redis counters --> QuotaResult (allow/deny/warn)
                |
        TierProvider --> JWT claim or billing-service API (cached 5 min)
                |
        DynamoDB <-- periodic sync (backup/recovery, not in hot path)
```

- **Redis** is the hot path. Every check and increment hits Redis only. Sub-5ms p99.
- **DynamoDB** is the durable store. Single-table design with GSI for cross-org queries. Counter snapshots sync every 5 minutes. On cold start, `seed_redis()` restores counters from DynamoDB via GSI query (not scan).
- **Tier resolution** asks billing (`GET /billing/{org_id}/tier`, your billing key, Redis cache with a last-known-good tier) by default (`tier_provider.type: "mesh"`). Reading a customer's org needs the cross-customer capability on your billing key; without it the lookup is refused and a never-seen org gets `default_tier`. `"type": "jwt"` reads a claim instead (default name `org_tier`; the Go library's default is `tier`), but ab0t auth tokens carry no tier claim, so use it only when your own auth layer adds one.

## DynamoDB access patterns

| # | Pattern | Key | Index |
|---|---------|-----|-------|
| 1 | Get/set org tier | `PK=ORG#{org_id} SK=TIER` | Table |
| 2 | Get/set override | `PK=ORG#{org_id} SK=OVERRIDE#{resource}` | Table |
| 3 | Get/set counter snapshot | `PK=ORG#{org_id} SK=COUNTER#{resource}` | Table |
| 4 | List all org data | `PK=ORG#{org_id}` (query all SK) | Table |
| 5 | List org overrides | `PK=ORG#{org_id} SK begins_with OVERRIDE#` | Table |
| 6 | List org increase requests | `PK=ORG#{org_id} SK begins_with INCREASE#` | Table |
| 7 | List all counters (seed) | `GSI1PK=COUNTER` | GSI1 |
| 8 | List all overrides (admin) | `GSI1PK=OVERRIDE` | GSI1 |
| 9 | List all tiers (admin) | `GSI1PK=TIER` | GSI1 |

All hot-path reads are single-item `GetItem` (1 RCU). Cross-org queries use GSI1. No scans.

## Alerts

```python
from ab0t_quota import AlertManager, WebhookAlertDispatcher

alert_mgr = AlertManager(
    redis=redis,
    dispatchers=[WebhookAlertDispatcher(url="https://hooks.slack.com/services/...")],
    cooldown_seconds=3600,  # 1 alert per resource per org per hour
)
engine.set_alert_manager(alert_mgr)
```

Alerts fire at WARNING (80%), CRITICAL (95%), and EXCEEDED (100%) thresholds. Cooldown and severity escalation prevent alert spam.

### Gauge-drift metrics + the sustained-drift alert

The gauge reconciler's `DriftAlertManager` (`ab0t_quota.alerts`) does two things on
every heal, distinct from the escalation alerts above:

1. Emits a structured `QuotaMetric` (`name="quota.drift_detected"` /
   `"quota.drift_resolved"`, with `org_id`, `resource_key`, `observed`, `ledger`,
   `counter_before`, `counter_after`, `delta`) via every registered
   `MetricDispatcher` — **never** cooldown-gated, unlike the paired human alert, so a
   dashboard sees every observation. With no `metric_dispatchers=` supplied it
   defaults to `[LogMetricDispatcher(), RedisCounterMetricDispatcher(redis)]` — a
   consumer with no statsd/CloudWatch/Prometheus sink still gets a real, scrapeable
   Redis counter (`quota:metrics:drift_detected:total`, `...:drift_resolved:total`,
   `quota:metrics:drift:{org}:{resource_key}:sustained`) with zero extra config.
   Every consumer that calls `setup_quota` also gets this surfaced over HTTP for
   free, on the `drift_metrics` key of `/quota/capabilities` (totals + the list of
   `(org, resource)` pairs currently sustaining).
2. Tracks consecutive re-heals of the SAME `(org, resource)` with no intervening
   resolve, and raises a **distinct CRITICAL alert** (`quota_drift_sustained`,
   through the same dispatcher chain as `divergence_detected`) once
   `alerts.drift_sustained_threshold` (config; default `3`) is crossed — the
   signal that a gauge is *recurring* drift (e.g. an idempotency-key collision on a
   reused resource id), not a one-off blip a single heal already handles quietly.
   Wire `alerts.webhook_url` (or `alerts.drift_webhook_url`) to turn this into a
   real page instead of a (loud, structured) log line.

## Configuration

Copy `quota-config.example.json` to `quota-config.json` or set `QUOTA_CONFIG_PATH`
(the `redis_url` below is a local-dev example value — declare YOUR Redis; the
library never invents one):

<!-- doc-exec: fragment (ellipsis shape illustration — the complete, executable config ships as quota-config.example.json, which the execution control runs standalone) -->
```json
{
  "storage": { "redis_url": "redis://localhost:6379/0" },
  "tier_provider": { "type": "mesh", "default_tier": "free" },
  "enforcement": { "enabled": true, "shadow_mode": false },
  "tiers": [ ... ]
}
```

## Billing and payment environment variables

One family of names: the ones `authsetup connect billing` / `authsetup connect
payment` print when they mint your scoped keys.

| Value | Canonical (0.7.0) | Still read (deprecated) | Last fallback |
|---|---|---|---|
| billing API key | `BILLING_SERVICE_API_KEY` | `AB0T_MESH_BILLING_API_KEY` | `AB0T_MESH_API_KEY` (shared credential, not deprecated) |
| payment API key | `PAYMENT_SERVICE_API_KEY` | `AB0T_MESH_PAYMENT_API_KEY` | `AB0T_MESH_API_KEY` |
| billing URL | `BILLING_SERVICE_URL` | `AB0T_MESH_BILLING_URL` | built-in default |
| payment URL | `PAYMENT_SERVICE_URL` | `AB0T_MESH_PAYMENT_URL` | built-in default |

The first set, non-empty name wins. A deprecated name logs one warning per
process naming its canonical replacement; if a canonical and a deprecated name
are both set to different values, the canonical one is used and one warning
says so. Values are never logged.

## Metering a running resource

`ResourceMeter` (`ab0t_quota.billing`, `[billing]` extra) runs reserve →
started → priced heartbeats → stop/refund. Three things happen without you
wiring them (0.7.0):

- **The lifecycle emitter is wired whenever billing is configured.**
  `setup_quota(app)` builds `app.state.quota_emitter` as soon as a billing API
  key is set — `billing_integration.cost_resource_key` is no longer required
  (it still turns on the monthly-cost auto-record). Opt out with
  `"billing_integration": {"lifecycle": false}`. An emitter wired this way never
  stops your service from starting: with no durable outbox store, lifecycle
  billing is turned OFF and the reason is logged as an error (an explicitly
  configured `cost_resource_key` keeps the refuse-to-start rule).
- **No SNS topic needed.** With no lifecycle topic configured, events go to
  billing over HTTPS (`POST /billing/{org_id}/lifecycle-events`, the same API
  key as reserve). A configured topic (`outbox.sns_topic_arn` or
  `AB0T_MESH_SNS_LIFECYCLE_TOPIC_ARN`) keeps SNS. Billing's `503` and transport
  errors are retried with backoff and then kept pending in the durable outbox —
  an event is never dropped silently.
- **Your price list reaches billing (0.7.1).** At startup the library sends the
  prices you declared in `pricing.products` to billing once
  (`PUT /billing/price-list/{service_name}`, your billing key), in the
  background, so billing can check every usage event's rate against them.
  Billing down is retried with capped backoff; startup never waits. The
  outcome is `price_list` in `/quota/capabilities`. Opt out with
  `"billing_integration": {"price_list": false}`.
  `refused(403)` there means billing has not yet bound your `service_name`
  to your service account; it is not a problem with your key, whatever the
  log line suggests. Ask ab0t support to bind it, and send: the
  `service_name` from `quota-config.json`, the environment, and your billing
  consumer account email and key id (`.consumer_account.email` and
  `.api_key.id` in the file `authsetup connect billing` saved; never the key
  itself). Until then it is harmless while billing's price check only
  alerts: usage is still recorded at the rates your events send. A refused
  list is not retried, so restart the service once support confirms.
- **Funding sources per product.** A product may say which of billing's money
  buckets can pay for it; the meter (and `BudgetChecker`) send it on every
  reserve for that product:

<!-- doc-exec: fragment (pricing section only) -->
```json
{ "pricing": { "products": { "gpu_job": {
    "funding_sources": ["balance", "subscription_credit"],
    "variants": { "a10": { "price_per_hour": 1.20, "allocation_price": 0, "default": true } } } } } }
```

  Allowed values: `balance` (paid cash), `subscription_credit`,
  `credit_balance` (granted / promotional credit). Absent = every bucket may pay.
  An unknown value, a duplicate or an empty list is refused at startup.

`BillingServiceClient.commit_reservation()` is **deprecated**: called without
`actual_usage` (its default) billing cannot accept it, and its `False` cannot be
told apart from "billing down". Use `commit_reservation_result()`.

## Advanced API

For consumers who need raw access to the engine, counters, or
TierProvider (e.g. building admin tooling or a custom dashboard):

```python
from ab0t_quota import (
    QuotaEngine, QuotaCheckRequest, QuotaIncrementRequest,
    QuotaDecrementRequest, QuotaBatchCheckRequest,
    ResourceDef, CounterType, TierConfig, TierLimits,
    AlertManager, LogAlertDispatcher, WebhookAlertDispatcher,
    QuotaStore, MessageBuilder,
)
from ab0t_quota.providers import (
    JWTTierProvider, AuthServiceTierProvider, StaticTierProvider,
)
from ab0t_quota.registry import ResourceRegistry
```

The `QuotaContext` returned by `setup_quota` exposes `.engine` for
direct engine access. Most consumers never need this — the high-level
helpers (`check`, `check_bundle`, `increment_bundle`, `decrement_bundle`,
`usage`, `feature`) cover the API surface.

For bridge mode (third-party HTTPS-only):

```python
from ab0t_quota import BridgeClient, BridgeContext, CachedBridgeClient
```

See [docs/quickstart.md](docs/quickstart.md) and
[docs/mesh-quota-api.md](docs/mesh-quota-api.md) for the full bridge-mode
documentation.

## Testing

```bash
pip install -e ".[dev]"
pytest
```

## License

Proprietary. Copyright ab0t.com. See LICENSE for details.
