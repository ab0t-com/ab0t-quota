# Deployment Runbook — your service + billing + payment + ab0t-quota

End-to-end deployment guide for the four-service stack:

| Service | Port (intra-cluster) | Owns |
|---|---|---|
| **payment** | 8005 | Stripe integration, checkout sessions, customer portal, webhooks |
| **billing** | 8002 | Commercial accounts, balance, tier source-of-truth, quota catalog, bridge engine |
| **your service** | (yours) | Your product — consumer of quota + billing + payment |
| **ab0t-quota** (library) | n/a (pip package) | Quota engine + LifecycleEmitter + billing/payment proxy router |

Plus shared infrastructure already running:
- `shared-redis:6379` (quota counters, tier cache, alert cooldowns)
- DynamoDB (`ab0t_quota_state` table — pre-create it, or opt in to auto-creation
  with `storage.auto_create_tables: true`; since 0.7 the library never creates
  tables without that explicit opt-in)
- LocalStack SNS (lifecycle events for billing proration)

---

## Order of operations

```
1. Pin the library         →  the current release tag (v0.7.3) in your requirements.txt
2. Build payment service   →  docker compose -f <payment-service>/docker-compose.yml build
3. Build billing service   →  rebuild AFTER library is tagged; pulls from git tag
4. Build your service      →  rebuild AFTER library is tagged
5. Provision mesh creds    →  register your service as consumer of billing + payment
6. Configure Stripe        →  webhook URL, price IDs in quota-config.json
7. Boot in sequence        →  shared-infra → payment → billing → your service
8. Smoke test              →  hit a few endpoints to confirm wiring
9. Run UJ tests            →  full integration suite
```

---

## Step 1: Pin the library release

Pin the current release tag in your service's requirements.txt (read the
CHANGELOG and the release's `migrations/` client notice before every bump):

```bash
ab0t-quota @ git+https://github.com/ab0t-com/ab0t-quota.git@v0.7.3
```

---

## Step 2: Build payment service (no code changes for this release)

```bash
cd <payment-service>
docker compose build payment
```

Verify Stripe keys are set:
```bash
echo $STRIPE_SECRET_KEY            # sk_live_... or sk_test_...
echo $STRIPE_WEBHOOK_SECRET        # whsec_...
```

---

## Step 3: Build billing service

```bash
cd <billing-service>
docker compose build billing
```

This rebuild pulls the `ab0t-quota` tag pinned in the requirements.txt. Billing's quota module includes:
- `app/modules/quota/engine_factory.py` (per-service bridge engine)
- `app/modules/quota/router.py` — added `PUT /tier-catalog/{service}` and 5 bridge endpoints
- `app/modules/quota/store.py` — catalog storage
- `app/modules/quota/service.py` — catalog publish flow

Verify billing module imports cleanly:
```bash
cd <billing-service>
./venv/bin/python -c "from app.modules.quota import quota_router; print('OK')"
```

---

## Step 4: Build your service

```bash
cd <your-service>
docker compose build sandbox
```

Rebuild pulls library + applies the Phase 1-4 migration changes already in place:
- `app/quota.py` — slim shim over setup_quota
- `app/events.py` — delegation to library LifecycleEmitter
- `app/main.py` — `quota.bind_app(app)` after FastAPI(); old hand-rolled routes deleted
- No more `app/billing_client.py` or `app/payment_client.py`

---

## Step 5: Provision mesh credentials

Your service must be registered as a mesh consumer of billing + payment. This is
self-serve — install the onboarding client and register:

```bash
curl -fsSL https://raw.githubusercontent.com/ab0t-com/clientsetup/main/install.sh | sh
setup run 07     # register as billing + payment consumer
```

The installer verifies the published sha256 and is **idempotent — re-run the same
command to update.** There is no separate update flag. Pin with `REF=vX.Y.Z`.

Registration writes the credentials to
`~/.authmesh/<your-service>/billing-consumer.prod.json` and
`payment-consumer.prod.json`. Export what this library reads, and set the org
id printed by `run 07`:

```bash
export BILLING_SERVICE_API_KEY="$(jq -r .api_key.key \
  ~/.authmesh/<your-service>/billing-consumer.prod.json)"
export PAYMENT_SERVICE_API_KEY="$(jq -r .api_key.key \
  ~/.authmesh/<your-service>/payment-consumer.prod.json)"
export AB0T_CONSUMER_ORG_ID=<your service's UUID in the mesh>
# bridge mode and the commands below read the shared mesh credential
export AB0T_MESH_API_KEY="$BILLING_SERVICE_API_KEY"
```

> The `*_SERVICE_API_KEY` names are the ones the onboarding tool prints, and
> this library reads them first (0.7.0); `AB0T_MESH_API_KEY` is the shared last
> fallback and the one bridge mode reads. The billing and payment URLs default to
> production (`https://billing.service.ab0t.com`, `https://payment.service.ab0t.com`):
> nothing to set.

Load them from your secrets manager in production. **Never commit a key.**
Reference: <https://github.com/ab0t-com/clientsetup>.

The billing key needs read access for `/billing/{org}/balance`, `/usage`, etc.
(proxy reads). Publishing your tier catalog and price list at startup is a
separate permission billing grants per service name: until billing has bound
your `service_name` to your service account, the publish is refused (`403`;
the price list shows `refused(403)` in `/quota/capabilities`). That is not a
problem with your key; ask ab0t support to bind it (send the `service_name`, the
environment, and the billing consumer account email and key id from the file
above — never the key). It is harmless while billing's price check only alerts.

Verify the key with:

```bash
curl -H "X-API-Key: $AB0T_MESH_API_KEY" \
     https://billing.service.ab0t.com/billing/$AB0T_CONSUMER_ORG_ID/balance
# expect 200 with balance JSON
```

### 5b. Wire auth-event handlers (recommended for auto-credit-grant, etc.)

The lib provides a registry pattern: consumer code registers handlers
via `@on_auth_event` / `register_handler`, the lib mounts the receiver
and dispatches events. The lib has no opinion on what handlers do —
each consumer plugs in their own logic.

**Step 1 — register handlers** in your consumer (typically `app/quota.py`):

```python
from ab0t_quota.auth_events import on_auth_event

@on_auth_event("auth.user.registered")
async def grant_initial_credit(event):
    user_id = event["data"]["user_id"]
    org_id  = event["data"]["org_id"]
    # ...your logic. Reusable primitives also exported:
    #   from ab0t_quota.auth_events import (
    #       resolve_billing_org, grant_initial_credit_for_user, PinStore
    #   )
```

**Step 2 — set the webhook secret** so the lib mounts the receiver:

```bash
export AB0T_AUTH_WEBHOOK_SECRET="$(openssl rand -hex 32)"
```

`AB0T_AUTH_WEBHOOK_SECRET` is **per-subscription, operator-generated**. Auth doesn't pre-issue it — you choose it, pass it to auth in the subscription `secret` field, and put the same value in your consumer's container env so the receiver can verify HMAC. Auth signs payloads with HMAC-SHA256 in the `X-Event-Signature` header.

**Step 3 — register the subscription with auth.** Two ways:

**Auto (preferred):** set `AB0T_AUTH_ADMIN_TOKEN` and `AB0T_AUTH_WEBHOOK_PUBLIC_URL` in your env. The lib auto-registers at startup (idempotent — re-runs every boot, no-op if already exists). One env file, no extra commands.

```bash
export AB0T_AUTH_WEBHOOK_SECRET="$(openssl rand -hex 32)"
export AB0T_AUTH_ADMIN_TOKEN="<auth admin token>"   # or AB0T_MESH_API_KEY

python -m ab0t_quota subscribe-events \
  --auth-url https://auth.service.ab0t.com \
  --endpoint https://<your-consumer>.ab0t.com/api/quotas/_webhooks/auth \
  --org-id <end-users-org-id-to-watch>
```

Set the same `AB0T_AUTH_WEBHOOK_SECRET` in the consumer's container env
so the receiver can verify the HMAC. The CLI is idempotent — safe to
re-run; it returns the existing subscription id if one already exists
for the same endpoint.

**Or equivalently, with raw curl** (what the CLI does under the hood):

```bash
curl -X POST https://auth.service.ab0t.com/events/subscriptions \
  -H "Authorization: Bearer $AB0T_AUTH_ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{
    \"name\": \"ab0t-quota-credit-grant\",
    \"event_types\": [\"auth.user.registered\", \"auth.user.login\"],
    \"endpoint\": \"https://<your-consumer>.ab0t.com/api/quotas/_webhooks/auth\",
    \"secret\": \"$AB0T_AUTH_WEBHOOK_SECRET\",
    \"filters\": [{\"field\": \"org_id\", \"value\": \"<end-users-org-id>\"}]
  }"

# Verify
curl -H "Authorization: Bearer $AB0T_AUTH_ADMIN_TOKEN" \
  https://auth.service.ab0t.com/events/subscriptions
```

Or via the auth admin dashboard at `<auth_url>/admin` → Events → Subscriptions
→ Create (same fields). All three paths hit the same `POST /events/subscriptions`
endpoint and produce the same subscription record.

If you skip this, free users will see a $0 balance until you backfill
credits manually.

---

## Step 6: Configure Stripe

### 6a. Stripe price IDs in quota-config.json

Open `<your-service>/quota-config.json`, find the `billing_integration` block:

```json
{
  "billing_integration": {
    "stripe_price_to_tier": {
      "price_starter_monthly": "starter",
      "price_starter_annual": "starter",
      "price_pro_monthly": "pro",
      "price_pro_annual": "pro",
      "price_enterprise": "enterprise"
    }
  }
}
```

Replace the `price_*` keys with your real Stripe price IDs from the
Stripe dashboard (Products → click product → copy price ID, looks like
`price_1PxYz...`).

### 6b. Stripe webhook URL

In the Stripe dashboard:
- Developers → Webhooks → Add endpoint
- URL: `https://sandbox.your-domain.com/api/webhooks/stripe`
- Events to subscribe:
  - `checkout.session.completed`
  - `customer.subscription.created`
  - `customer.subscription.updated`
  - `customer.subscription.deleted`
  - `invoice.paid`
  - `invoice.payment_succeeded` (older Stripe API versions; safe to also enable — lib accepts both)
  - `invoice.payment_failed`
- Copy the signing secret → set `STRIPE_WEBHOOK_SECRET` in payment service env
  (payment-service's own variable; ab0t-quota consumers use `AB0T_QUOTA_STRIPE_WEBHOOK_SECRET` — the library never reads the generic name)

The library's webhook proxy in sandbox forwards to payment service which
verifies the signature.

---

## Step 7: Boot in sequence

```bash
# 1. Shared infrastructure (must be first)
docker compose -f docker-compose.shared.yml up -d

# 2. Payment service
cd <payment-service>
docker compose up -d payment

# 3. Billing service
cd <billing-service>
docker compose up -d billing

# Verify billing is healthy and the quota module loaded:
curl http://localhost:8002/health
docker compose logs billing 2>&1 | grep quota_module_initialized

# 4. Sandbox platform
cd <your-service>
docker compose up -d sandbox

# Verify sandbox is healthy and the library wired up:
curl http://localhost:8020/api/health
docker compose logs sandbox 2>&1 | grep "quota setup complete"
docker compose logs sandbox 2>&1 | grep "catalog published"
```

Expected log lines on a clean sandbox boot:
```
INFO ab0t_quota.setup: catalog published service=<your-service> tiers=4 resources=N bundles=4
INFO ab0t_quota.setup: paid-tier proxy router mounted at prefix=/api
INFO ab0t_quota.setup: quota setup complete: N resources, 4 tiers, 4 bundles, paid=True
```

---

## Step 8: Smoke test

```bash
# Public endpoints (no auth)
curl http://localhost:8020/api/payments/plans
curl http://localhost:8020/api/quotas/tiers

# Catalog publish landed in billing
curl -H "X-API-Key: $AB0T_MESH_API_KEY" \
  "https://billing.service.ab0t.com/billing/$AB0T_CONSUMER_ORG_ID/tier/limits?service=<your-service>"
# Should return YOUR service's declared limits (the library ships no tiers since 0.7.0)

# Bridge endpoint (proves billing's per-service engine is wired)
curl -X POST -H "X-API-Key: $AB0T_MESH_API_KEY" \
  "https://billing.service.ab0t.com/billing/quota/<your-service>/test-org/check/<your-resource-key>"
# Returns 404 with helpful message because no test-org has tier set yet — that's correct

# Authenticated endpoint via sandbox proxy
curl -H "Authorization: Bearer $USER_JWT" \
  http://localhost:8020/api/billing/balance
```

---

## Step 9: UJ tests

```bash
cd <your-service>/scripts/curl_tests/user_journeys
bash UJ-050_*.sh    # checkout flow
bash UJ-051_*.sh    # subscription
bash UJ-052_*.sh    # tier upgrade
bash UJ-053_*.sh    # invoice / payment methods

# Billing-side UJ tests
cd <billing-service>/scripts/curl_tests/user_journeys
bash UJ-030_quota_tier_lifecycle.sh
bash UJ-035_quota_override_lifecycle_with_tier_change.sh
bash UJ-037_quota_payment_webhook_tier_sync.sh
```

If a UJ test fails: check the logs of the failing service for stack traces,
file an issue with the failing UJ output.

---

## Production environment variables

### <your-service>/.env (production)

```bash
# The keys `authsetup connect billing|payment` prints (read first since 0.7.0);
# the billing/payment URLs default to production, nothing to set
BILLING_SERVICE_API_KEY=ab0t_sk_live_xxx
PAYMENT_SERVICE_API_KEY=ab0t_sk_live_xxx
# Shared last fallback for both keys; the one credential bridge mode reads
AB0T_MESH_API_KEY=ab0t_sk_live_xxx
AB0T_CONSUMER_ORG_ID=00000000-0000-0000-0000-000000000000

# Quota config
QUOTA_CONFIG_PATH=/app/quota-config.json
# QUOTA_REDIS_URL is one of the TWO declared sources (config storage.redis_url
# wins per the documented precedence). The generic REDIS_URL is never read (0.7).
QUOTA_REDIS_URL=redis://shared-redis:6379/4
QUOTA_STATE_TABLE=ab0t_quota_state

# Cost enforcement (sandbox-specific)
BILLING_ENFORCEMENT_ENABLED=true

# Auth
JWT_SECRET=<your secret>
# The service's OWN auth variable — ab0t-quota never reads the generic
# AUTH_SERVICE_URL (0.7; the library's auth URL is AB0T_AUTH_AUTH_URL / auth.url).
AUTH_SERVICE_URL=https://auth.service.ab0t.com

# AWS
AWS_REGION=us-east-1
SANDBOX_SUBNET_IDS=subnet-xxx
SANDBOX_SECURITY_GROUP=sg-xxx
```

That's the full required set. **Eight env vars.** Compare to pre-migration:
17+ env vars across BILLING_*, PAYMENT_*, SNS_*, AWS_*, JWT_*, etc.

### billing/.env

```bash
DATABASE_URL=postgresql://...
# Billing service's OWN variable — the quota library never reads the generic REDIS_URL (0.7).
REDIS_URL=redis://shared-redis:6379/1
CLICKHOUSE_URL=...
QUOTA_STATE_TABLE=ab0t_quota_state
QUOTA_DYNAMODB_ENDPOINT=                # blank in prod (uses default AWS endpoint)
SNS_ALERTS_TOPIC_ARN=arn:aws:sns:...
SQS_LIFECYCLE_QUEUE_URL=https://sqs.us-east-1.amazonaws.com/...
```

### payment/.env

```bash
STRIPE_SECRET_KEY=sk_live_...
# This is PAYMENT-SERVICE's own variable. ab0t-quota consumers use
# AB0T_QUOTA_STRIPE_WEBHOOK_SECRET — the library does not read the generic name (0.7).
STRIPE_WEBHOOK_SECRET=whsec_...
DATABASE_URL=postgresql://...
BILLING_SERVICE_URL=http://billing:8002    # internal-cluster reach
BILLING_SERVICE_API_KEY=<billing's mesh key>
```

(Payment is the ONLY service that still references billing's URL directly — it's a peer-to-peer mesh call from one provider service to another.)

---

## Local development overrides

For local docker-compose with LocalStack, set these in the appropriate `.env.local`:

```bash
# Overrides — local dev only (0.7.0 names; AB0T_MESH_{BILLING,PAYMENT}_URL still work, deprecated)
BILLING_SERVICE_URL=http://host.docker.internal:8002
PAYMENT_SERVICE_URL=http://host.docker.internal:8005
# Optional: without a topic, lifecycle events go to billing over HTTPS (0.7.0)
AB0T_MESH_SNS_LIFECYCLE_TOPIC_ARN=arn:aws:sns:us-east-1:000000000000:resource-lifecycle
AWS_ENDPOINT_URL=http://host.docker.internal:4566   # LocalStack
DYNAMODB_ENDPOINT=http://host.docker.internal:8000  # DynamoDB Local
QUOTA_DYNAMODB_ENDPOINT=http://host.docker.internal:8000
```

These are NOT documented in the consumer-facing API — ops sets them once
for local dev. Production uses library defaults (mesh DNS).

---

## Rollback procedure

If sandbox fails after deploy:

```bash
cd <your-service>

# Revert to the last known-good library version: pin the previous tag
# (for example @v0.7.3 back to @v0.7.2) in requirements.txt

# Rebuild and restart
docker compose build sandbox
docker compose up -d sandbox
```

`v0.1.0` is the pre-migration library — it doesn't have setup_quota.
Sandbox would also need its old `app/quota.py`, `app/events.py`, billing/payment routes restored from git history. So a real rollback is:

```bash
git revert <migration commit range>
docker compose build sandbox
docker compose up -d sandbox
```

Tag the commit BEFORE flipping production:

```bash
git tag pre-quota-migration-2026-04-25
```

---

## Health checks

| Service | Check | Expected |
|---|---|---|
| payment | `curl localhost:8005/health` | `{"status": "healthy"}` |
| billing | `curl localhost:8002/health` | `{"status": "healthy"}` |
| billing quota module | `docker logs billing | grep quota_module_initialized` | `quota_module_initialized table=ab0t_quota_state` |
| sandbox | `curl localhost:8020/api/health` | `{"status": "healthy"}` |
| sandbox quota | `docker logs sandbox | grep "quota setup complete"` | `quota setup complete: N resources, 4 tiers, 4 bundles, paid=True` |
| sandbox catalog publish | `docker logs sandbox | grep "catalog published"` | `catalog published service=<your-service> tiers=4 resources=N bundles=4` |
| Redis | `redis-cli -h shared-redis ping` | `PONG` |
| DynamoDB | `aws dynamodb describe-table --table-name ab0t_quota_state` | `TableStatus: ACTIVE` |

---

## Common failures

### "catalog publish failed status=403"

The mesh API key doesn't have `BillingAdmin` scope. Fix: re-run setup script (`setup run 07`) or have the platform admin grant the scope.

### "quota engine not initialized" in sandbox responses

Lifespan startup raised an exception before the engine was published. Check sandbox logs for the actual error — usually Redis unreachable or quota-config.json invalid JSON.

### Stripe webhook 400 "Missing Stripe-Signature"

Webhook URL points at your service's old route or the request didn't come from Stripe. Verify the URL in Stripe dashboard matches `https://sandbox.your-domain/api/webhooks/stripe`.

### Frontend pricing page is empty

`GET /api/payments/plans` returned `{"plans": []}`. Either:
- Stripe products not synced into payment service's local cache (run `<payment-service>/scripts/sync_plans.sh`)
- `consumer_org_id` mismatch between sandbox's env and payment service's product owner

### Tier change doesn't take effect

- Verify Stripe webhook delivered (Stripe dashboard → webhook deliveries)
- Verify payment service's `_sync_subscription_tier` ran (`docker logs payment | grep org_tier_set`)
- Verify billing's tier was actually written (`aws dynamodb get-item --table ab0t_quota_state --key '{"PK":{"S":"ORG#<org>"},"SK":{"S":"TIER"}}'`)
- Verify sandbox's tier cache is fresh (`redis-cli DEL quota:tier:<org>` to force refresh)

---

## After deploy

- Tag the production-good commit: `git tag prod-2026-04-25-quota-v2`
- Update the changelog with the migration summary
- Email mesh ops the new env-var requirements
