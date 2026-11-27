# Client notice — ab0t-quota 0.7.1

*Copy/paste to any team whose service depends on `ab0t-quota`.*

---

**Subject: ab0t-quota 0.7.1: your declared prices reach billing (so billing can check every usage
event's rate); you can give your sign-up gift to people who join with an account they already have.**

**ab0t-quota 0.7.1** is a PATCH, additive release. No signature changed and nothing was removed.

| What | 0.7.0 | 0.7.1 |
|---|---|---|
| Your price list (`pricing.products`) | used only by `ResourceMeter` in your own process | also **sent to billing once at startup** (`PUT /billing/price-list/{service_name}`, your billing key), in the background — startup never waits for billing; billing down is retried (30 s, 60 s, 120 s, then every 300 s) |
| Someone joins your company with an account they already have | no sign-up gift (auth sends `auth.user.registered` only for a new account) | **opt in** and auth's `org.member.added` triggers your sign-up gift too — once per person |
| Where the sign-up gift lands | the org named in the event | the person's own workspace when the event names it (`data.workspace_org_id`), else as before |

## What to do

```bash
ab0t-quota @ git+https://github.com/ab0t-com/ab0t-quota.git@v0.7.1
```

1. **Nothing is required.** If you declare `pricing.products` and run with a billing key, your startup
   log shows `price list published service=<name> version=sha256:…` and
   `/quota/capabilities` → `price_list: "published(sha256:…)"`. A billing that does not have the
   price-list route yet answers 404: one warning, no retry, nothing else changes.
2. **To keep your prices out of billing**, add to `quota-config.json`:

   ```json
   {"billing_integration": {"price_list": false}}
   ```

3. **To give your sign-up gift to people who join with an existing account**, add:

   ```json
   {"auth_events": {"grant_on_member_joined": true}}
   ```

   and subscribe your auth webhook to `org.member.added` as well as `auth.user.registered` (if you use
   the library's auto-subscribe, it subscribes to both). The gift is your tier's sign-up grant
   (`credit_grant` with `"trigger": "signup"`), given **once per person per company**: a redelivery, a
   second join after a removal, a join on another tier, or a sign-up AND a join of the same person
   never give a second gift. Subscribe the webhook on the org your customers sign up into — every new
   membership there counts.

4. **Check your prices once.** Prices that break the rules `ResourceMeter` already applies (missing,
   more than 6 decimal places, a zero hourly rate, an unknown funding bucket) are not published — the
   startup log says `price list NOT published` with the reason.

5. **New startup warnings (no behaviour change in this library).** If your `quota-config.json` omits
   `enforcement.enabled` or a tier's `credit_grant.reset_on_downgrade`, the log names the key. This
   library uses `true` for both, as always. Since `ab0t-quota-go` v0.3.0 the Go library does too (it used
   `false`) — so if you also run Go services on the same config, their quotas are now ENFORCED unless
   the file says `"enforcement": {"enabled": false}`. Write both keys explicitly to silence the warning.

Questions: reply to this notice.
