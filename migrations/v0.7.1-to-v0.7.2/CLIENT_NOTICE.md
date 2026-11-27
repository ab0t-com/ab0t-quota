# Client notice — ab0t-quota 0.7.2

*Copy/paste to any team whose service depends on `ab0t-quota`.*

---

**Subject: ab0t-quota 0.7.2: changing your sign-up rule no longer gives existing customers your sign-up
gift again.**

**ab0t-quota 0.7.2** is a PATCH release. No signature changed, nothing was removed, no setting changed,
and the request your service sends to billing is byte-for-byte the same.

| What | 0.7.1 | 0.7.2 |
|---|---|---|
| You change `credit_grant.dedup` (or a person's plan changes under a per-plan rule), then an existing customer's sign-up is handled again (a redelivery, a replay, your own sign-up flow running again) | the new rule's keys matched none of the old markers: **a second gift** | **no second gift** — the gift is once per person, per company, whatever the rule |
| Customers gifted before you upgrade | — | still recognised: a marker an earlier release wrote under your current rule, or under a per-person rule (`per_user_per_tier`, `per_user_global`), counts as "already gifted" |
| The key sent to billing | the current rule's key | **unchanged** (the current rule's key) |
| Your ledger cannot be read while a sign-up gift is checked | a warning, and the grant went ahead | the grant **stops**: `grant_initial_credit_for_user` raises and an auth-event delivery is retried; nothing is granted twice |

## What to do

```bash
ab0t-quota @ git+https://github.com/ab0t-com/ab0t-quota.git@v0.7.2
```

1. **Nothing is required.** Your rule still works as before for new people; it can make the gift rarer
   (`per_org_global`: one gift per org) but can no longer make it happen twice for one person.
2. **If you call `grant_initial_credit_for_user` yourself** (your own sign-up flow), it can now raise when
   your ledger store cannot be read. Let the error propagate and retry later — do not catch it and grant
   another way.
3. **Use a durable ledger** (DynamoDB or Redis; `setup_quota` picks one when it is available). The
   once-per-person guard lives in your ledger and your Redis; billing still dedups only on the current
   rule's key.
4. **Known limit:** a person gifted before 0.7.2 under a per-ORG rule (`per_org_per_tier`,
   `per_org_global`), whose sign-up is handled again after you switch to a per-person rule, is not
   recognised — per-org markers name an org, not a person. Everyone gifted from 0.7.2 on is.

New helper (optional): `auth_events.signup_gift_keys(policy, user_id=…, org_id=…, tier_id=…,
company_org_id=…)` returns the once-key, the key billing receives, and every key that means "already
gifted".

Questions: reply to this notice.
