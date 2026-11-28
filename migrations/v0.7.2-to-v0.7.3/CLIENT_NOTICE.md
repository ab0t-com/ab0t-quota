# Client notice — ab0t-quota 0.7.3

*Copy/paste to any team whose Python service depends on `ab0t-quota`.*

---

**Subject: ab0t-quota 0.7.3: your sign-up gift is wired again; the library tells you when money cannot
move the way your config says.**

**ab0t-quota 0.7.3** is a PATCH release. No signature changed and nothing you configured changes
meaning. Read the first row: a promised behaviour now happens.

| What | 0.7.2 | 0.7.3 | Who must act |
|---|---|---|---|
| **Sign-up gift through `setup_quota`** | the handler's wiring failed on an internal error, logged as "auth-event webhook setup failed": **no gift was granted** | the handler is registered on `auth.user.registered` (+ `org.member.added` when opted in); **gifts start arriving** | everyone with a sign-up gift: check the startup capability `credit_grant` (below) |
| `python -m ab0t_quota subscribe-events` | sent `auth.user.registered, auth.user.login` | sends `auth.user.registered` (+ `org.member.added` when the config opts in; `--config`, `--events`); an existing subscription lacking them exits 1 with the fix | re-run it once |
| Price list answered 403 | never retried; "check your key" | means billing has not bound your service name to your account yet; retried every 6 h (28 times at most) | run `authsetup status` (authsetup 0.5.31) and send its price-list request block, with its `PL-…` reference, to ab0t support |
| Capabilities | no `paid` / `credit_grant` | `paid` and `credit_grant` say ON / OFF with the cause; paid mode switching itself off while the config declares money is an ERROR | a health check can read them at `GET /quota/capabilities` |
| `billing_model` | the Go library's names were refused | `free_tier`, `enterprise` (→ `capacity_only`) and `metered_billing` (→ `metered`) load, with a warning naming the canonical name; `one_time_purchase` is experimental | optional: write the canonical name |
| `credit_grant.trigger: "scheduled_period_start"` | accepted silently | accepted, with a warning: no runtime fires it — that grant is never given | replace it |
| `tier_provider: "jwt"` | read `org_tier` only | still `org_tier`; with no `jwt_claim_key` a `tier` claim naming one of your tiers is read too (the Go library's old default); startup says tokens issued by the ab0t auth service carry no tier claim | for ab0t-issued tokens use `"mesh"` |

## What to do

```bash
pip install -U "ab0t-quota==0.7.3"
```

1. **Look at the startup line `AB0T_QUOTA CAPABILITIES`** (or `GET /quota/capabilities`):
   `credit_grant=on(auth.user.registered; subscribed <id>)` is the working state. `off(…)` names what
   is missing (a billing key, `AB0T_CONSUMER_ORG_ID`, `AB0T_AUTH_WEBHOOK_SECRET`, or an existing
   subscription that does not listen to `auth.user.registered`).
2. **If you granted the gift some other way because it never arrived, stop** — the library grants it
   now (once per person per company), and two paths mean two gifts.
3. **Re-subscribe once** if your subscription was made by the old CLI or by hand:
   `python -m ab0t_quota subscribe-events --endpoint https://<your service>/api/quotas/_webhooks/auth
   --config quota-config.json`.
4. **Check the money path once per environment:**
   `python -m ab0t_quota doctor --money --service-url https://<your service> --live --org <an org that pays>
   --expect-tier <its tier>`. Anything it could not see says `not_checked`; nothing unseen reads `good`.

## Erratum — the 0.7.1 notice

The 0.7.1 notice said a billing without the price-list route "answers 404: one warning, no retry". In
practice ab0t billing answers **403** until it binds your service name to your account (decision D-029),
and 0.7.1 / 0.7.2 logged it as "check the service's billing key and its permissions" — it is not a key
problem. 0.7.3 says so and retries; nothing else in that notice changes.

Questions: reply to this notice.
