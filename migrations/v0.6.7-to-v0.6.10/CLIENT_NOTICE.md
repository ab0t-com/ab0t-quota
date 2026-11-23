# Client notice — ab0t-quota 0.6.10

*Copy/paste to any team whose service depends on `ab0t-quota`.*

---

**Subject: ab0t-quota 0.6.10: no code changes required; the billing/payment/bridge HTTP clients now fail fast on a full connection pool and no longer cut off a request when the caller is cancelled.**

**ab0t-quota 0.6.10** is the first tag since 0.6.7 (0.6.8 and 0.6.9 were never tagged; their changes ship here).
No signature, config key or call site changed. New features (`ResourceMeter`, typed reserve/commit/refund
results, billing funds events, `FakeBilling` for tests) are opt-in. What changes for an existing service is how
`PaymentServiceClient`, `BillingServiceClient` and `BridgeClient` behave:

| What | 0.6.7 | 0.6.10 |
|---|---|---|
| Longest wait for a free connection-pool slot | the full client timeout (15 s payment/billing, 5 s bridge) | **5 s**, then the same 504 "… service timeout" error |
| Caller cancelled mid-request (e.g. client disconnect) | the request is cancelled with it | the caller returns at once; **the request completes upstream** |
| `setup_quota(enable_paid=True)` shutdown | clients never closed | clients closed |
| A test that patches `httpx.AsyncClient` | intercepts these clients | **does not** |

Why: under a steady stream of client disconnects, httpcore could leave connection-pool slots busy forever, and
every billing/payment proxy call then failed with `httpx.PoolTimeout` until a restart. Upgrading httpx does not
fix it; 0.6.10 does.

## What to do

```bash
ab0t-quota @ git+https://github.com/ab0t-com/ab0t-quota.git@v0.6.10
```

- If your **tests** intercept these clients by patching `httpx.AsyncClient`, also patch
  `ab0t_quota.http_clients.CancellationSafeAsyncClient`. Tests that set `.client` / `._client` to a
  `MockTransport` client need no change.
- If you **mount `create_billing_router(...)` yourself**, optionally close `router.quota_http_clients` on shutdown.
- Otherwise nothing. Watch for the new `http_pool_exhausted` warning (logger `ab0t_quota.http`): it means the pool
  stayed full for 5 s (before 0.6.10 the same condition took up to the full client timeout to fail).

Full details: `CHANGELOG.md`, section 0.6.10 → "Upgrading from 0.6.7".
