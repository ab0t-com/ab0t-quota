# Changelog

## [0.7.3] — 2026-11-28 — The library tells you on day one when your setup cannot move money the way your config says

A PATCH release: no signature changed, nothing was removed, no setting's meaning changed. Two fixes make
promised behaviour happen (the sign-up gift; a price list billing refused for a reason that clears
without a restart); everything else is a warning, a capability value or a new check. Same contract as the
Go `ab0t-quota-go` v0.3.2 (shared vectors `tests/billing_models_golden_20261128.json` and
`tests/money_safety_golden_20261128.json`). A copy-paste notice for your team:
`migrations/v0.7.2-to-v0.7.3/CLIENT_NOTICE.md`.

### Fixed

- **The default sign-up gift is wired again.** `setup_quota` built the gift's handler with a name that
  did not exist in that scope; the error was caught and logged as "auth-event webhook setup failed", so
  the handler was never registered and no sign-up gift was granted through `setup_quota`. It now uses
  the engine's tier provider. Once auth delivers `auth.user.registered` to your receiver, the gift
  arrives (once per person per company, as since 0.7.2).
- **A price list refused with 403 is retried, rarely, and the message says what it means.** A 403 means
  billing has not bound your service name to your account yet — not a key problem. The library retries
  every 6 hours, at most 28 times (one week), then stops until restart. The capability reads
  `refused(403: billing has not bound this service name to your account yet — not a key problem; run
  authsetup status and send its price-list request to ab0t support; retrying every 6h)`. Other refusals (401, 422, …)
  are unchanged: not retried, `refused(<status>)`.
- `python -m ab0t_quota subscribe-events` subscribes to the events the gift needs —
  `auth.user.registered`, plus `org.member.added` when the config sets
  `auth_events.grant_on_member_joined` (new `--events`, `--config`). It sent
  `auth.user.registered, auth.user.login` whatever the config said. An existing subscription for the
  same endpoint that lacks the gift's events now exits 1 with the fix, instead of 0.
- Auto-subscribe at startup asks only for event types auth delivers to webhooks (a handler on another
  type is named in a warning); an explicit `event_types` list is sent as given.

### Added

- **One `billing_model` name set with the Go library.** The Go names load here as aliases with the same
  meaning, and a startup warning naming the canonical one: `free_tier` and `enterprise` →
  `capacity_only` (limits only), `metered_billing` → `metered` (experimental). `one_time_purchase` is
  accepted as an experimental model (refused unless `AB0T_QUOTA_ALLOW_EXPERIMENTAL_BILLING_MODELS=true`,
  like the other experimental ones). A name that means nothing is still refused, now naming every
  accepted name.
- **Startup warnings in both libraries' words:** a `credit_grant` with trigger `scheduled_period_start`
  (accepted, never fired — no periodic refill happens); `tier_provider` `jwt` (tokens issued by the ab0t
  auth service carry no tier claim); `tier_provider` `mesh` with no billing key (every customer gets
  `default_tier`).
- **`tier_provider` `jwt` reads the Go library's old default claim too.** The default claim stays
  `org_tier`; with no `jwt_claim_key`, a token carrying only `tier` resolves to it when it names a tier
  in your config (one token, one tier, in both libraries). The first token without the claim logs one
  warning per process.
- **Honest capabilities.** `paid` (`ON (billing key set)` / `OFF — <cause>` / `OFF (enable_paid=False)`)
  and `credit_grant` (`on(<events>; subscribed <id>)` / `on(...; subscription: NOT verified …)` /
  `off(<cause>)`) in `app.state.quota_capabilities` and `GET /quota/capabilities`. Paid mode switching
  itself off while the config declares money (prices, a `credit_grant`, `pricing.products`) is now an
  ERROR naming the cause; a missing `AB0T_CONSUMER_ORG_ID` says that it also leaves the gift's receiver
  unmounted.
- **`python -m ab0t_quota doctor --money`** — the money-safety checklist: paid mode, the price list,
  the gift's events (and whether one arrived), the tier a paying org resolves to (`--org`,
  `--expect-tier`), billing models valid for this runtime, dev escapes in production, the negative-balance
  policy, and gifts that failed for good. Contacts nothing unless `--service-url` (reads the running
  service's `/quota/capabilities`) or `--live` (read-only: auth's subscription, billing's tier, the
  declared handler ledger). Anything it cannot see is `not_checked`, never `good`. `--json`,
  `--fail-on-risk`, `--environment`.
- `auth_events.DELIVERED_EVENT_TYPES`, `signup_gift_event_types(config)`,
  `undelivered_event_types(...)`; `providers.resolve_jwt_tier(...)`; `config_schema.billing_model_warnings`,
  `tier_provider_warnings`; `ab0t_quota.money_doctor`.

### Fixed (late, before the cut)

- **Auto-subscribe no longer calls an existing subscription "done" when it does not listen to the gift's events.**
  It logs an ERROR naming the missing types and the fix, and `credit_grant` reads
  `off(subscription <id> does not listen to …)`. The existing subscription is never changed (auth cannot edit
  one). New: `auth_events.subscribe_on_startup_report()` returns `(id, missing)`; `subscribe_on_startup()` is
  unchanged. Shared text: golden `existing_subscription_missing_events_template`.

### Docs

- `docs/cli.md` documents `doctor --money` and `subscribe-events --events/--config`.
- The 403 text and `doctor --money`'s fix name `authsetup status` (authsetup 0.5.31 prints the support
  reference to quote). The client notice carries an erratum for the 0.7.1 notice's 404 claim.

### Upgrading

Nothing is required. After the upgrade: run `python -m ab0t_quota doctor --money --live --org <an org
that pays> --expect-tier <its tier>` once per environment, and read the startup warnings.

## [0.7.2] — 2026-11-27 — Changing your sign-up rule no longer gives existing customers the gift again

A PATCH release: no signature changed, nothing was removed, no setting changed, and the request your
service sends to billing is byte-for-byte the same. Same contract as the Go `ab0t-quota-go` v0.3.1. A
copy-paste notice for your team: `migrations/v0.7.1-to-v0.7.2/CLIENT_NOTICE.md`.

### Fixed

- **Changing your sign-up rule no longer gives existing customers the gift again.** The sign-up gift's
  "already given" markers were derived from your rule (`credit_grant.dedup`) and, for the per-plan rules,
  from the person's plan. After a rule change (or a plan change under a per-plan rule) the new markers
  matched none of the old ones, so an existing customer whose sign-up was handled again (a redelivery, a
  replay, your own sign-up flow running again) got the gift a second time. The gift is now **once per
  person, per company, whatever the rule**: the library always checks and writes a once-per-person key
  (`member_joined_grant:{company_org_id}:{user_id}` — the key the member-joined gift already uses, so a
  sign-up and a join still share it), in the durable ledger and in your Redis (no expiry). Your rule can
  still make the gift rarer (for example `per_org_global`: one gift per org); it can no longer make it
  happen twice for one person.
- **People gifted by an earlier release are not gifted again.** A marker written before 0.7.2 still counts:
  the current rule's keys, and the keys a per-person rule (`per_user_per_tier`, `per_user_global`) wrote
  for that person. The key sent to billing is still the current rule's key, so billing's own records for
  those people keep matching.
- The ledger checks of the sign-up gift now **fail closed**: if the ledger cannot be read,
  `grant_initial_credit_for_user` raises (an auth-event delivery is retried) and nothing is granted. It
  used to log a warning and continue.

### Added

- `auth_events.signup_gift_keys(policy, *, user_id, org_id, tier_id, company_org_id=None)` — pure: the
  once-key, the key billing receives, and every key that means "already gifted". Shared vectors with the Go
  library: `tests/signup_gift_key_golden_20261127.json`.
- `auth_events.compose_signup_billing_key(policy, *, user_id, org_id, tier_id)` — the billing key per rule
  (the shape is unchanged).

### Known limits

- The guard lives in your service's durable ledger and Redis. Billing still dedups on the current rule's
  key only, so if your service has lost both (an in-memory ledger after a restart AND a flushed Redis)
  and your rule has changed, a re-handled sign-up can still reach billing with a key it has not seen.
  Use a durable ledger (DynamoDB or Redis) — `setup_quota` picks one when it is available.
- A person gifted **before 0.7.2** under a per-ORG rule (`per_org_per_tier`, `per_org_global`), whose
  company then switches to a per-person rule, is not recognised by the library: per-org markers name an
  org, not a person, and reading them as "this person was gifted" would refuse the gift to new people of
  a shared org. Everyone gifted from 0.7.2 on carries the once-per-person key.

## [0.7.1] — 2026-11-27 — Your price list reaches billing; a person who joins your company with an existing account can get your sign-up gift

A PATCH release (house rule: additive changes are a patch; no default changed here), **additive**: no signature changed, nothing was removed, and both new behaviours are
safe for an existing service. Same contract as the Go `ab0t-quota-go` v0.3.0. A copy-paste notice
for your team: `migrations/v0.7.0-to-v0.7.1/CLIENT_NOTICE.md`.

### Upgrading from 0.7.0

| What | 0.7.0 | 0.7.1 | Who must act |
|---|---|---|---|
| Your price list | `pricing.products` was used only by `ResourceMeter` in your own process; billing priced each usage event by the rate the event carried and could not check it | at startup the library **sends your declared prices to billing once** (`PUT /billing/price-list/{service_name}`, your billing key), in the background — startup never waits; a billing outage is retried with capped backoff; a billing without the route answers 404 and is not retried | nobody. To keep your prices out of billing: `"billing_integration": {"price_list": false}` |
| Sign-up gift when someone **joins** your company with an account they already have | no gift (auth sends `auth.user.registered` only for a NEW account) | **opt in** with `"auth_events": {"grant_on_member_joined": true}`: auth's `org.member.added` also triggers your tier's sign-up grant, **once per person per company** (whichever of the two events arrives first) | only companies that want it; subscribe your webhook to `org.member.added` too |
| Where a sign-up gift lands | the org named in the event (`data.org_id`) | the person's **own workspace** when the event names it (`data.workspace_org_id`), else `data.org_id` as before | nobody — until the auth service sends the new field nothing changes |

### Added

- **`ab0t_quota.price_list`** — `build_price_list`, `canonical_products`, `price_list_version`,
  `publish_price_list`, `run_price_list_publisher`, `classify_status`. The body: `{"schema":
  "ab0t.price_list.v1", "service_name", "version", "products", "published_by"}`; money as canonical
  JSON strings (`format_money`); `version` = `"sha256:" +` the hash of the canonical products JSON
  (keys sorted, no whitespace), so the same prices always give the same version, from either
  library. Prices that break the meter's rules (missing, more than 6 decimal places, a zero hourly
  rate, an unknown funding bucket) are never published (logged). Outcome in the capability snapshot:
  `price_list` (`published(<version>)` / `retrying(attempt N)` / `unsupported(404: …)` /
  `refused(<status>)` / `off(…)`), plus `price_list_publish_attempts` / `price_list_publish_failures`.
- **Member-joined sign-up gift** — `auth_events.EVENT_MEMBER_JOINED` (`"org.member.added"`),
  `plan_member_joined_grant(event, enabled=…)` (pure; what the handler will do),
  `compose_member_joined_grant_key(company_org_id, user_id)`, `event_billing_org(data)`,
  `member_joined_grants_enabled(config)`. `setup_quota` registers the handler only when you opt in;
  the sign-up handler then shares its once-per-person key. The once-only check **fails closed**: an
  unreadable ledger raises (the delivery is retried), never a second gift.
- **`ResourceMeter` adds `metadata.service`** (the billing client's `service_name`) next to `product` /
  `variant` on the reserve and on every lifecycle event, so billing can find the price list the event
  belongs to (the SNS path carries no service header). Not added for the `"default"` tool id. A
  billing that does not check prices ignores the key.
- Price-list rules billing also enforces, checked before publishing: no `#` in a product or variant
  id, at most 500 variants. Billing recomputes `version` from `products` and refuses a mismatch.
- `grant_initial_credit_for_user(..., once_key=None)` — one more durable "already done" key.
- `_build_default_credit_grant_handler(..., trigger=…, member_joined_enabled=False)`.
- Config checks: `auth_events` may hold only `grant_on_member_joined` (a boolean); a non-boolean
  `billing_integration.price_list` is refused at load (QUOTA-CFG-006).

### Changed

- The sign-up gift lands on `data.workspace_org_id` when the event carries it (above). Without the
  field the handler behaves exactly as in 0.7.0.
- **A startup warning for two keys the Go library used to default differently** — no behaviour change
  in this library: when `enforcement.enabled` or a tier's `credit_grant.reset_on_downgrade` is omitted,
  this library uses `true` (as always) and `setup_quota` logs one WARNING per omitted key, with the same
  text the Go library prints (`config_schema.default_divergence_warnings`). Since `ab0t-quota-go` v0.3.0
  the Go library defaults both to `true` too (it used `false`). Set both keys explicitly to silence the
  warning.

### Shared vectors (Python ↔ Go)

- `tests/price_list_golden_20261127.json` (canonical bytes, versions, invalid prices, HTTP outcomes),
  `tests/member_joined_golden_20261127.json` (the plan for each event) and
  `tests/config_default_warnings_golden_20261127.json` (the two default warnings and the values both
  libraries run with) are byte-identical in both repositories and read by both test suites.

## [0.7.0] — 2026-11-27 — No built-in tiers; one env-name family; lifecycle events over HTTPS, wired automatically; money is never a float

A MINOR release: one default changed (the retired `DEFAULT_TIERS`) and three behaviours changed for
some services — read **Upgrading from 0.6.10** first. No method signature changed incompatibly;
every new parameter is optional and omitted means the 0.6.10 request. A copy-paste notice for your
team: `migrations/v0.6.10-to-v0.7.0/CLIENT_NOTICE.md`.

### Upgrading from 0.6.10

| What | 0.6.10 | 0.7.0 | Who must act |
|---|---|---|---|
| `ab0t_quota.tiers.DEFAULT_TIERS` | a built-in four-tier catalog written for one particular service | still imports; **any use raises `QuotaConfigError` (QUOTA-CFG-004)** naming the fix; `QuotaEngine(tiers=DEFAULT_TIERS)` refuses at construction | anyone who imports `DEFAULT_TIERS` (a service, or its tests) |
| Billing / payment env names | `AB0T_MESH_BILLING_API_KEY` / `AB0T_MESH_PAYMENT_API_KEY` / `AB0T_MESH_{BILLING,PAYMENT}_URL`, then `AB0T_MESH_API_KEY` | the names `authsetup connect` prints come **first**: `BILLING_SERVICE_API_KEY`, `PAYMENT_SERVICE_API_KEY`, `BILLING_SERVICE_URL`, `PAYMENT_SERVICE_URL`; the old names still work (one deprecation warning per process each); `AB0T_MESH_API_KEY` stays the last fallback | anyone whose environment sets a canonical name to a DIFFERENT value than the old one (the canonical one now wins; a warning says so) |
| Lifecycle emitter (`app.state.quota_emitter`) | built only when `billing_integration.cost_resource_key` is set | built whenever `enable_paid=True` and a billing API key is set; `cost_resource_key` only turns on the cost auto-record. Off switch: `"billing_integration": {"lifecycle": false}` | services with a billing key and no `cost_resource_key`: at startup the library now resolves a durable outbox store for it (DynamoDB table `ab0t_quota_outbox`, or a durable Redis). If none is available the service still starts, lifecycle billing is OFF and an ERROR names the fix |
| Lifecycle transport with no SNS topic | money events could only settle late through `/settle`; heartbeats and starts were voided | events go to billing over HTTPS (`POST /billing/{org_id}/lifecycle-events`, same key as reserve) when the emitter has a billing client (setup_quota always gives it one when a billing key is set). `LifecycleEmitter(transport="sns")` restores 0.6.10 exactly | nothing, unless you relied on topic-less events NOT reaching billing |
| `outbox.sns_topic_arn` in quota-config.json | resolved into the startup plan but not passed to the emitter `setup_quota` built (only the env var reached it) | passed to the emitter | services that declare the topic only in config: events now publish to it |
| Money values | several money parameters were typed `float` and sent as JSON numbers (top-up, promotional credit, credit grant, the signup and subscription-invoice grants); the lifecycle cost record used float time | **every amount is an exact `Decimal`** and goes on the wire as a JSON **string**; pass `Decimal`, `str` or `int`. A `float` still works (converted via `str(value)`, never `Decimal(value)`) with ONE `DeprecationWarning` per process. Amounts the library COMPUTES (rate × time, the meter's hold estimate) **round UP to 6 decimal places** (away from zero — at most one micro-unit, $0.000001), the same rule billing uses, so the library's number equals billing's | anyone passing floats as money (works, warns); anyone whose `pricing.products` declares a price with **more than 6 decimal places** (now refused at startup) |

What to do:
- **`DEFAULT_TIERS` users:** declare your tiers in your own `quota-config.json` and use
  `load_tiers(config)`. To keep the exact 0.6.10 values, export them once (command in the client
  notice). Tests: build a `dict[str, TierConfig]` with the limits the test needs.
- **Env:** rename `AB0T_MESH_BILLING_API_KEY` → `BILLING_SERVICE_API_KEY`,
  `AB0T_MESH_PAYMENT_API_KEY` → `PAYMENT_SERVICE_API_KEY`, `AB0T_MESH_BILLING_URL` →
  `BILLING_SERVICE_URL`, `AB0T_MESH_PAYMENT_URL` → `PAYMENT_SERVICE_URL` when convenient. If both
  are set, make them equal (or remove the old one).
- **Lifecycle:** nothing, if you meter resources (it now just works without a topic). If you do not
  meter anything and do not want the outbox at all, set `"billing_integration": {"lifecycle": false}`.
- **Money:** pass amounts as `Decimal("12.50")` or `"12.50"` (or an `int`), not `12.5`. A float
  keeps working with a deprecation warning; a float that carries binary noise (e.g. `0.1 + 0.2` =
  `0.30000000000000004`) is sent as that text and billing may refuse it. Write prices in
  `pricing.products` with at most 6 decimal places (a string is always exact; a JSON number must
  have at most 15 significant digits).

### Changed
- **`DEFAULT_TIERS` retired (the library carries no client's tiers).** `ab0t_quota/tiers.py` now
  holds a placeholder that refuses every read with QUOTA-CFG-004 and a remedy; `repr()` is safe.
  Nothing in the library used the old catalog (a missing `tiers` array was already a startup
  error); the refusal protects services that imported it explicitly. Chosen over shipping a smaller
  "generic" catalog, which would have silently changed those services' limits.
- **One env-name family for billing / payment** (new module `ab0t_quota.mesh_env`). Precedence:
  `<SVC>_SERVICE_API_KEY` > `AB0T_MESH_<SVC>_API_KEY` (deprecated) > `AB0T_MESH_API_KEY`;
  `<SVC>_SERVICE_URL` > `AB0T_MESH_<SVC>_URL` (deprecated) > the built-in default. Used by the paid
  surface, the tier provider, the catalog publish and the default signup-credit handler. Bridge
  mode still reads `AB0T_MESH_API_KEY` (unchanged).
- **The lifecycle emitter is wired whenever billing is configured** (see the table). With no
  transport at all (no topic and no billing key) the startup log says so at ERROR with the fix.
- **`ResourceMeter` accepts an emitter that reaches billing over HTTPS.** The construction refusal
  is now for an emitter with no transport (neither a topic nor a billing client); custom emitters
  without `transport_configured` are judged on `topic_configured` as before.

- **Money is exact end to end.** One rule, shared with the Go library and billing: an amount is an
  exact decimal with at most 6 decimal places (0.000001); rounding happens only where a cost is
  COMPUTED (price × time), and it is **ROUND_UP to 6 places** — away from zero, so a genuine
  remainder beyond the 6th place adds at most one micro-unit ($0.000001) and an exact result is
  never changed; this is billing's rule, so a cost the library computes equals the cost billing
  computes. No amount is computed with or sent as a binary float.
  - Request bodies carry money as JSON strings: `PaymentServiceClient.create_topup_session`,
    `BillingServiceClient.apply_promotional_credit` / `apply_credit_grant` (`amount`,
    `rollover_max`), the reserve `estimated_cost`, the commit `hourly_rate` / `allocation_fee`,
    `record_resource_usage` `cost` / `platform_fee`, the default signup-credit handler and the
    subscription-invoice credit grant (both used to send JSON numbers). A `Decimal` / `str` is sent
    exactly as given (`Decimal("0.10")` → `"0.10"`).
  - The lifecycle emitter's monthly-cost auto-record is exact (rate × elapsed time in integers,
    ROUND_UP, plus the fee); it used to go through float seconds. The quota counter it feeds
    is unchanged.
  - `ResourceMeter`: the hold estimate (`allocation_fee + hourly_rate × hold_hours`) rounds
    ROUND_UP to 6 places; an explicit `hourly_rate` / `allocation_fee` / `estimated_cost`
    with more than 6 decimal places is refused (`MeterConfigError`) before any money moves.
  - Prices in `pricing.products` with more than 6 decimal places — or a JSON number with more than
    15 significant digits, which a double cannot carry exactly — are refused at config load
    (QUOTA-CFG-006), by `ResourceMeter` (`strict_price_book`) and by `BudgetChecker`.
  - The top-up route (`POST {prefix}/payments/topup`) reads `amount` as an exact decimal (a JSON
    string or number); more than 6 decimal places is a 422.
  - `FakeBilling` balances and holds are exact the same way.
  - Lifecycle events: a float rate/fee is sent as its text (deprecated); any other value is sent
    exactly as before — an event that settles a hold is never refused locally.

### Fixed — edge cases (money text, event ids, webhook signatures)
- **Money on the wire is always fixed-point**: `money_text` (every request body) and the lifecycle
  events' money fields never send an exponent or `-0` — `Decimal("1E+3")` → `"1000"`, float `1e-07` →
  `"0.0000001"`, `Decimal("-0.00")` → `"0.00"` (they sent `"1E+3"`, `"1E-7"`, `"-0.00"`). Same values.
- **Absurd amounts are refused at once**: `to_money` refuses |x| ≥ 1e31 (`range`) and nonzero digits
  past the 100th decimal place (`precision`); a zero with such an exponent is 0. Before,
  `"1e999999999"` was accepted and writing it out allocated ~1 GB. `parse_money` judges a huge text
  from its digit count (a 5000-digit amount raised `ValueError` instead of `MoneyError`).
- **A pre-0.7 outbox intent without an `event_id` gets ONE stable id for every event type**
  (`evt_` + uuid5 of `"{key}:{emitted_at}"`, the Go library's rule): a one-shot intent without a
  reservation id got a new random id on every retry. Shared golden table with the Go library.
- **`X-Event-Signature` parsing matches the Go receiver**: only the `sha256=` label is stripped (another
  label was accepted), hex is case-insensitive (UPPERCASE was refused), a non-hex value is refused (a
  non-ASCII header raised a 500).

- **One auth event → at most one sign-up gift, under any dedup rule** (money): the default handler
  keys the gift on the source event too (`compose_source_event_grant_key`, a durable ledger row written
  on success; `grant_initial_credit_for_user(..., source_event_id=)`). A company that changes
  `credit_grant.dedup` and re-handles an already-granted event no longer grants it twice; new events
  follow the new rule; the billing request is unchanged. The default handler also uses the receiver's
  durable ledger (it used the in-process fallback, lost on restart).

### Added — webhook verification (edge cases)
- **Standard Webhooks verification** in the auth-event receiver: when a delivery carries
  `webhook-id` / `webhook-timestamp` / `webhook-signature` (the auth service sends them, with one
  token per secret during a rotation), all three must be present and verify — the timestamp within
  300 s of now, either side (exactly 300 s is accepted) — else **401, even if `X-Event-Signature` is
  valid**: a stale timestamp is a replay. Without them, `X-Event-Signature` decides as before.
  `auth_events.check_standard_webhook`, `standard_webhook_key`, `verify_hmac_any`;
  `make_router(..., previous_secrets=, standard_tolerance_seconds=300, clock=)`.
- **Secret rotation**: `AB0T_AUTH_WEBHOOK_SECRET_PREVIOUS` (comma-separated, the Go library's name) —
  deliveries signed with a previous secret are accepted during a rotation (Python accepted only one
  secret).

### Fixed — packaging
- **`[billing]` now installs `boto3`** (`boto3>=1.28`, also in `[all]`). In 0.6.10 the SNS lifecycle
  transport's client came only with `[dynamo]` / `[all]`, so a service that installed
  `ab0t-quota[billing]` and metered over SNS lost every lifecycle event — each one failed with only a
  WARNING (`heartbeat emit failed … No module named 'boto3'`). Reinstall with the extra.
- **The emitter refuses at construction instead of dropping events**: `LifecycleEmitter` (and so
  `setup_quota` and `ResourceMeter`, which need one) raises `LifecycleDependencyError` (new, exported
  from `ab0t_quota.billing`) when an SNS topic is configured and `boto3` cannot be imported; the
  message names the fix. Not affected: no topic (events go over HTTPS), or `transport="https"`.
- **`httpx` is a core dependency.** `import ab0t_quota` always imports it; 0.6.10 declared it only in
  extras, so a plain install could not be imported.
- A packaging test checks `pyproject.toml` against the source: everything `import ab0t_quota` imports
  is a core dependency; everything `ab0t_quota.billing` and the SNS transport import is core or in
  `[billing]`.
- **Release gate**: publishing a tag now builds the wheel and installs it into a fresh venv per
  install shape (no extra, `[billing]`, `[all]`), then imports and constructs what each shape promises
  (`scripts/packaging-gate.sh`, check 10 of `scripts/pre-publish.sh`; see `RELEASE.md`).

### Added — all opt-in or automatic; omitted = the 0.6.10 request
- **`ab0t_quota.money`** (also re-exported from `ab0t_quota.billing`): `to_money` (the boundary
  converter), `parse_money` (strict: at most 6 decimal places, |amount| ≤ 9,007,199,254.740991),
  `exact_money`, `format_money` (canonical text), `money_from_micros` / `money_to_micros`,
  `cost_for(rate, duration)` (hourly rate × time, ROUND_UP to 6 places, computed in integers),
  `round_money` (ROUND_UP to 6 places), `MoneyError`; `MONEY_ROUNDING` is `decimal.ROUND_UP`.
  The behaviour is pinned by a golden file of cases shared with the Go library (tie and non-tie
  rows where ROUND_UP differs from HALF_EVEN and HALF_UP, and negative rates, which round away
  from zero).
- `PlanPrice.amount_decimal` / `SubscriptionItem.amount_decimal` — the exact `Decimal` of an
  upstream amount. `amount` stays a float so response shapes do not change.
- **HTTPS lifecycle transport** in `LifecycleEmitter`: new keyword-only `lifecycle_client=`
  (default: `settlement_client`), `transport="auto"|"sns"|"https"`, `https_retries=2`,
  `https_backoff_seconds=0.5`; read-only `transport` / `transport_configured`. 200
  `{"accepted": true}` = delivered; 503/502/504/408/429/transport errors = retried in-call, then
  PENDING in the durable outbox for the drain (the drain stops a pass at the first unanswered POST);
  other 4xx = the pre-0.7 undeliverable path (a terminal event settles via `/settle`, others are
  voided + alerted; reason `publish_refused`, the same string as the Go library). Every event now carries an `event_id` fixed at emit time and kept across
  retries (intents written by an older process get a stable derived id).
- **`BillingServiceClient.post_lifecycle_event(org_id, event)`.**
- **Funding sources per product**: `pricing.products.<product>.funding_sources` (any of `balance`,
  `subscription_credit`, `credit_balance`; absent = every bucket). `ResourceMeter` and
  `BudgetChecker` send it on every reserve for that product; `reserve_funds_result(...,
  funding_sources=)` / `reserve_funds(..., funding_sources=)` take it explicitly;
  `ReserveResult.funding_sources` carries billing's echo when it sends one. Validated at config load
  (QUOTA-CFG-006), at `ResourceMeter` construction and before any request. Needs a billing that
  supports the option.
- **Tier money caps**: `tiers[].default_limits` (`daily_limit` / `monthly_limit`, USD, each > 0 or
  `null` to clear) → sent as billing's `default_limits` whenever the library sets an org's tier
  (checkout completion, webhook fallback). `BillingServiceClient.set_tier(..., default_limits=)`.
  `0`, unknown keys and non-numbers are refused at config load (QUOTA-CFG-006).
- `FakeBilling.reserve_funds_result` / `reserve_funds` accept `funding_sources` (recorded in
  `reserve_calls` only when sent; `FakeReservation.funding_sources`).
- New pure module `ab0t_quota.billing_options` (`FUNDING_SOURCES`, `validate_funding_sources`,
  `validate_default_limits`), re-exported from `ab0t_quota.billing.clients`.
- **Org-level `billing.funds_low`** (same as the Go library): billing may send `funds_low` with
  `trigger="balance_threshold"` and no `reservation_id` when an ORG's available funds fall to its
  low-balance threshold. `FundsEvent.threshold` (exact `Decimal`, appended last — positional
  construction unchanged), `FundsEvent.is_org_level`, `funds_events.TRIGGER_BALANCE_THRESHOLD`. It
  reaches `on_low` / `on_funds_low` like any funds_low (a `ResourceMeter` hook gets `run=None`) and
  dedups per org. `FakeBilling.org_funds_low_payload(org_id, **fields)` /
  `trigger_org_funds_low(org_id, **fields)` send it in tests.
- **`enforcement.allow_unknown_tier`** (default `false`; the Go library's key, same meaning): with
  `true`, a tier provider that FAILS (or returns no tier) at `check()` / `acquire()` is admitted
  without a limit — decision `UNLIMITED`, reason `tier_unresolved`, a WARNING each time — instead of
  the default fail-closed error (the middleware's 503). A resolved tier id that is not in your config
  is still `tier_not_in_config` (denied). Leave it off wherever admitted work costs money.

### Deprecated
- `BillingServiceClient.commit_reservation()` — without `actual_usage` (its default) billing cannot
  accept the request and the method returns `False`, indistinguishable from "not found" or "billing
  down". Use `commit_reservation_result()`. Behaviour unchanged.
- `AB0T_MESH_BILLING_API_KEY`, `AB0T_MESH_PAYMENT_API_KEY`, `AB0T_MESH_BILLING_URL`,
  `AB0T_MESH_PAYMENT_URL` — see above. Still read in 0.7.x.
- **A `float` as money**, anywhere the library takes an amount (client methods, `ResourceMeter`,
  `LifecycleEmitter`, `FakeBilling`, the legacy `initial_credits` dict). Still accepted in 0.7.x:
  converted via `str(value)`, one `DeprecationWarning` per process. Pass `Decimal`, `str` or `int`.

## [0.6.10] — 2026-11-23 — Drop-in metered resources, typed billing answers, cancellation-safe HTTP clients

**This is the first tag since 0.6.7.** 0.6.8 and 0.6.9 (below) were never tagged; their changes ship
in this release. Coming from 0.6.7 you get all three sections.

**Do you need to do anything?** No signature, config key or call site changed, and nothing new is
wired into `setup_quota` automatically. But two behaviours of the library's long-lived HTTP clients
changed (from 0.6.9) — read **Upgrading from 0.6.7** below; it matters if your tests patch
`httpx.AsyncClient`, or if you relied on a caller waiting the full client timeout for a free
connection. A copy-paste notice for your team: `migrations/v0.6.7-to-v0.6.10/CLIENT_NOTICE.md`.

### Upgrading from 0.6.7

Applies to `PaymentServiceClient`, `BillingServiceClient` (the paid router's proxy clients and the
outbox settlement client) and `BridgeClient`:

| What | 0.6.7 | 0.6.10 |
|---|---|---|
| Longest wait for a free connection-pool slot (then `PoolTimeout` → the existing 504 "… service timeout") | the full client timeout (default 15 s for payment/billing, 5 s for bridge) | **5 s**, never more than the client timeout (bridge default unchanged) |
| Caller cancelled mid-request (e.g. starlette cancels the endpoint on a client disconnect) | the request is cancelled with it (and could leak a pool slot) | the caller gets `CancelledError` at once; **the request still runs to completion upstream** and frees its slot |
| `setup_quota(enable_paid=True)` at shutdown | these clients were never closed | closed in the existing lifespan teardown |
| A test that patches `httpx.AsyncClient` | intercepts these clients | **no longer intercepts them** |

What to do:
- **Tests** that intercept these clients by patching `httpx.AsyncClient`: also patch
  `ab0t_quota.http_clients.CancellationSafeAsyncClient` (it is looked up at construction time so
  this works). Tests that replace `.client` / `._client` with a `MockTransport` client need nothing.
- **Pool wait:** nothing, unless your service deliberately queued callers behind a full pool for
  longer than 5 s — they now fail fast with the same 504 error and an `http_pool_exhausted` log line
  (logger `ab0t_quota.http`). There is no setting to lengthen it.
- **Cancellation:** nothing for reads. A cancelled write (e.g. a checkout or top-up session) now
  completes upstream instead of being cut off at an arbitrary point. If your flow assumed a
  disconnect aborts the upstream call, it no longer does.
- **Mounting `create_billing_router(...)` yourself** (not via `setup_quota`): optionally
  `await c.close()` for each client in `router.quota_http_clients` on shutdown.

### Added — all opt-in, nothing to do unless you use them

Same contract as the Go runtime's `meter` package (`ab0t-quota-go` v0.1.12).

- **`ResourceMeter` (`ab0t_quota.billing.meter`)** — reserve → started → heartbeats → stop/refund in one
  helper, with the right behaviour by default:
  - every heartbeat carries `hourly_rate`, `allocation_fee` and `started_at`, so billing's funded hold
    (hold tracks running cost; `billing.funds_low` / `billing.funds_exhausted`) is ON for meter users —
    a heartbeat without them is silently a TTL-only extension;
  - heartbeats are scheduled (default 300 s); `run.state()` + `meter.resume(state)` or
    `meter.heartbeat(state)` survive a process restart / run from a sweeper;
  - `async with meter.session(...)` stops the run on exit (billing commits what ran) or refunds it if it
    never started; `run.close()` does the same for long-lived resources; `abort()` refuses to refund a
    running resource;
  - reserve sends a fresh billing `request_id` per launch and retries once with the same id on
    502/503/504; refusals are typed (`InsufficientFundsError` with the existing `budget_exceeded` body
    via `.to_api_error()`, `ReservationLimitedError`);
  - prices come from `pricing.products` (`ResourceMeter(pricing=load_pricing(path))`, then
    `product=` / `variant=`); incomplete pricing (a variant missing `price_per_hour` /
    `allocation_price`, or several variants and no single `default: true`) is refused, never guessed;
    product/variant ride every lifecycle event's `metadata`;
  - funds events reach `on_funds_low` / `on_funds_exhausted(event, run)` via
    `meter.handle_billing_event(message)`; with no hook they are logged loudly and recorded on
    `run.funds_state` (the library never stops anything — policy is yours);
  - construction refuses a missing billing client or emitter, an emitter with no SNS lifecycle topic
    (`allow_missing_topic=True` to accept knowingly) and lifecycle billing OFF.
  The meter prices nothing (billing owns the cost law); commit is the lifecycle stop event, never
  HTTP `/commit`.
- **Typed funds events (`ab0t_quota.billing.funds_events`)** — `parse_funds_event()` (SQS message, SNS
  envelope, JSON or dict; non-funds events → `None`), `FundsEvent` (money as `Decimal` or `None`,
  `is_running_resource`, `is_debt`, `dedup_key`), `FundsEventDispatcher` (hooks, windowed dedup on
  billing's `(reservation_id, event_type, trigger)` key, claim released when a hook raises, loud
  `NO_HOOK`), `InMemoryEventDedup`.
- **`ab0t_quota.billing.testing.FakeBilling`** — an in-process billing client + lifecycle emitter for
  client tests: reserve (balance, request-id idempotency, 402/429), typed refund, balance, every event
  recorded, `unpriced_heartbeats()`, and `trigger_funds_low/exhausted()` delivering billing's exact wire
  payload to an attached meter or dispatcher. It prices nothing.
- **`BillingServiceClient.reserve_funds_result()` → `ReserveResult`** (`ReserveOutcome.RESERVED` /
  `INSUFFICIENT_FUNDS` with billing's `available_balance` / `required_topup` / `LIMITED` with billing's
  reason; anything else raises). `reserve_funds()` gains an optional `request_id` (omitted = the body is
  exactly as before).
- **`BillingServiceError.body`** — optional parsed JSON error body (default `None`); constructor stays
  `BillingServiceError(status, detail)`-compatible.
- **`LifecycleEmitter.topic_configured`** — read-only property.
- **`BillingServiceClient.commit_reservation_result()` → `CommitResult`** — a commit that says what
  happened, and lets you choose what billing does when usage overran the hold. `CommitOutcome`: `COMMITTED`,
  `RECORDED_DEBT` (with `unfunded_overrun`), `INSUFFICIENT_FUNDS` (402 — nothing charged, hold still live),
  `ALREADY_SETTLED`, `NOT_ACTIVE`, `NOT_FOUND`, `CONFLICT`, `UNAVAILABLE` (5xx / connect / timeout /
  transport — answer unknown, retry is safe), `FAILED`; helpers `accounted` / `hold_may_remain` /
  `retryable`. Sends billing-priced inputs (`started_at` / `stopped_at` / `hourly_rate` / `allocation_fee`)
  and the optional `on_insufficient_funds="refuse" | "record_debt"` (your policy for an unaffordable
  overrun; `record_debt` needs the billing-priced form and needs a billing with the option — an older
  billing ignores it, and `CommitResult.commit_mode` stays `None`). Never raises for a billing answer;
  `ValueError` for a request billing would refuse. `commit_reservation()` (bool) is unchanged.
  `FakeBilling.commit_reservation_result()` with `commit_outcomes` / `commit_calls`.

## [0.6.9] — not tagged; shipped in 0.6.10 — Paid-tier HTTP clients can no longer jam their connection pool

No config or call-site change is required, but two client behaviours changed (pool wait, cancellation)
— see **Upgrading from 0.6.7** under 0.6.10.

- **Cancellation-safe long-lived clients.** httpcore 1.0.9 (the current release; also reproduced
  with httpx 0.28.1 + anyio 4.16) can leave a connection-pool slot busy forever when a caller's
  cancellation lands at the wrong instant inside a request. `PaymentServiceClient`,
  `BillingServiceClient` (the paid router's proxy clients and the outbox settlement client) and
  `BridgeClient` live for the whole process and are used inside requests, where starlette's
  `BaseHTTPMiddleware` cancels the endpoint on every client disconnect; over time every proxy call
  failed with `httpx.PoolTimeout` until a restart. Upgrading httpx does not fix it. Their `.client` /
  `._client` is now `ab0t_quota.http_clients.CancellationSafeAsyncClient` (an `httpx.AsyncClient`
  subclass): the cancelled caller returns at once while the request finishes and frees its slot.
  Trade-off: a request whose caller was cancelled still completes upstream. Streaming is unchanged.
- **Exhausted pools fail fast.** The pool wait is capped at 5 s (never above the client timeout)
  instead of the full 15 s; `PoolTimeout` still maps to the existing 504 "… service timeout" error
  and now logs `http_pool_exhausted` (logger `ab0t_quota.http`) with the pool's counts.
- **Closed at shutdown.** `setup_quota(enable_paid=True)` now closes the paid router's payment and
  billing clients and the settlement client in its existing lifespan teardown (they were never
  closed). `create_billing_router(...)` exposes them as `router.quota_http_clients` for consumers
  that mount the router themselves.
- New module `ab0t_quota.http_clients` (`CancellationSafeAsyncClient`, `bounded_timeout`,
  `pool_stats`). Attribute names are unchanged, so tests that replace `.client` / `._client` with a
  `MockTransport` client keep working. A test that patches `httpx.AsyncClient` to intercept these
  clients must also patch `ab0t_quota.http_clients.CancellationSafeAsyncClient` (the class is looked
  up at construction time for exactly this).

## [0.6.8] — not tagged; shipped in 0.6.10 — Typed reservation-refund outcome (answer "is a hold stranded?")

Non-breaking, additive. Nothing to do unless you adopt the new method.

- **`BillingServiceClient.refund_reservation_outcome()` → `RefundOutcome`** (`REFUNDED`,
  `ALREADY_TERMINAL`, `ALREADY_SETTLED`, `NOT_FOUND`, `FAILED`; `.hold_may_remain`). Classified
  only from billing's stable error `code` (409 `RESERVATION_NOT_ACTIVE` / `RESERVATION_ALREADY_SETTLED`,
  404 `RESERVATION_NOT_FOUND`); anything unrecognised is `FAILED`. Lets a consumer page only when a
  hold may actually remain (previously a 409 on an already-refunded reservation was indistinguishable
  from a failed refund, so consumers alarmed "hold stranded" when nothing was held).
- **`BillingServiceError.code`** — optional (default `None`), filled from the response body's
  top-level `code`. Constructor stays `BillingServiceError(status, detail)`-compatible.
- `refund_reservation()` unchanged: `True` only on 2xx, `False` otherwise.

## [0.6.7] — Sustained tier-failure detection + durable catalog publish

Non-breaking, additive; parity target for `ab0t-quota-go` v0.1.9.

- **Sustained tier-lookup-failure detection.** The tier provider tracks a
  per-org consecutive fetch-failure streak and escalates to an ERROR-level
  `tier_lookup_failing_sustained` signal at a threshold (default 5, tunable via
  `SUSTAINED_FAILURE_THRESHOLD`), plus a `consecutive_failures(org_id)` accessor; a
  success resets the streak. **Detection-only — serving is unchanged** (last-known-good
  still applies), so a dark billing dependency pages instead of silently degrading.
- **Durable tier-catalog publish.** A failed catalog publish now schedules a
  background retry-until-acked loop with capped backoff and republishes on every
  startup, instead of best-effort-once. The catalog is derived state (a pure function
  of this consumer's config), so process-lifetime retry + republish-on-startup is the
  durable contract; the capability snapshot reports catalog state.

## [0.6.6] — Tier resolution never downgrades a paying org on a billing hiccup

### A transient billing failure can no longer silently drop you to "free"

The tier provider used to swallow any billing fetch error and return — **and cache** —
the default (`free`) tier, so a paying org could be enforced as free for the whole
cache window on any billing blip. Now:

- On a billing fetch failure the provider serves the **last-known-good** tier (the last
  value a successful fetch returned), never a cached fallback. Only an explicit,
  successful downgrade moves a paid org off its tier.
- A genuinely-unknown org (never successfully fetched) still defaults to `free` — correct
  for a new org — and that default is **not** written to the cache.
- New optional `lkg_ttl` on `AuthServiceTierProvider`; last-known-good defaults to
  never-expire for the strongest never-downgrade guarantee.

Also adds `docs/COUNTER_TYPES.md` — the canonical reference for the `counter_type` setting
(gauge / accumulator / rate: what each means, its source of truth, and how to choose).

Non-breaking + additive: no config or call-site change is required to upgrade from 0.6.x.

## [0.6.5] — Recount-before-deny, read-repair, and one-call recalculate

### Your quota can no longer show — or enforce — a wrong number

The fast counter is now treated as a cache of a per-type derived truth, and the
library repairs it before it can ever harm a user:

- **Recount-before-deny.** When the cached counter would deny a request, the
  engine first recomputes the true usage from the resource's *type* source of
  truth — a **gauge** from your live-count callback (`observed_usage_provider`),
  a **meter/accumulator** by re-summing your durable period ledger
  (`accumulator_usage_provider`) — and only denies if the truth is really at the
  limit. A stale-high gauge (the "shows 5 with 0 running" class) now self-heals
  and allows.
- **Type-aware fail direction on a truth-source outage** (money-safety). A
  **gauge** fails *open* (a stale gauge must never block a user; over-admission
  is bounded and healed). A **meter** does *not* — it keeps the last-known
  ledger-backed decision, so a ledger-source outage can never let spend blow past
  the cap. Both still alert.
- **`reconcile_org(org_id, resource_key=None)`** — recompute every resource from
  its type truth, repair the counter, and get a structured before→after back.
  Idempotent and safe to call anytime; it powers a user-facing "Recalculate
  usage" button.
- **Read-repair.** A usage read opportunistically recomputes and repairs a
  drifted counter (throttled, best-effort).
- **Detection.** `quota.drift_detected` now carries a `type` label and fires on
  recount-repair and `reconcile_org`, not only the periodic reconciler.

Non-breaking and purely additive: wire `observed_usage_provider` /
`accumulator_usage_provider` (both optional) into `setup_quota` to opt in; a
service that wires neither behaves exactly as before.

## [0.6.4] — Drift observability + idempotency-key contract guard

### Your quota gauges now report when they drift

The reconciler emits a `quota.drift_detected` metric every time it corrects a
gauge back to live truth, plus a sustained-drift alert — so a slow counter leak
shows up on a dashboard instead of as a surprised customer.

### A guard rail on idempotency keys

The counter API now warns when a decrement idempotency key looks like a
recyclable resource id — the shape that could cause a missed decrement to be
silently dropped. It stays a warning by default; set
`AB0T_QUOTA_STRICT_IDEMPOTENCY_KEYS=1` to make it a hard error. Keys built from a
unique per-lifecycle-event id are unaffected.

Non-breaking: no config or call-site change is required to upgrade from 0.6.x.

## [0.6.3] — DECLARED, NOT DISCOVERED

### Getting started is now self-serve

Registering for a mesh credential no longer requires contacting us. Signup is
open, and the quickstart shows the whole path:

```sh
curl -fsSL https://raw.githubusercontent.com/ab0t-com/clientsetup/main/install.sh | sh
setup run 07
```

The installer is POSIX sh, HTTPS-only, verifies a published sha256, keeps the
previous binary for one-step rollback, and is idempotent — **re-run the same
command to update**. Pin a version with `REF=vX.Y.Z`, relocate with `PREFIX=`.

**One thing to watch:** the onboarding client prints your credential as
`BILLING_SERVICE_API_KEY`; this library reads `AB0T_MESH_API_KEY`. Same value,
different name. `docs/quickstart.md` and `docs/deployment.md` both show the
one-line export that bridges them — without it you get `QUOTA-CFG-007`.

Onboarding reference: <https://github.com/ab0t-com/clientsetup>

### Clearer configuration errors

* **An empty configuration value is treated as unset, not as a declaration.**
  If you write `"redis_url": "${QUOTA_REDIS_URL}"` and that variable is not set
  in some environment, you now get `QUOTA-CFG-001` naming `storage.redis_url`
  and the variable to set — instead of a low-level URL-parsing error from the
  Redis client. Resolution still falls through to the namespaced environment
  variable first. Applies to text values only; an explicitly empty list or
  object remains a valid declaration.

* **A password inside your Redis URL counts as declared.** `redis://:pw@host:6379/4`
  is the conventional form, and using it no longer produces a startup error
  telling you to rename a `REDIS_PASSWORD` variable the library is not reading.
  The underlying protection is unchanged: if your URL carries no password and a
  generic variable is set, you are still told.

### Documentation

Onboarding and deployment docs are now written for any service, using
placeholders (`<your-service>`, `<billing-service>`) rather than one
deployment's directory layout. Applies across `docs/` and the bundled Skills.

### THE CONFIG IS KING — end-customer messages are config-driven

**Behaviour change, no action required.**

* `messages.py` no longer carries **any** consumer's vocabulary. The two
  lookup tables are DELETED: `ACTION_HINTS` (copy keyed on one deployment's
  resource keys) and `UPGRADE_TIER_MAP` (a fixed free → Starter → Pro →
  Enterprise ladder). A consumer whose plans are `free`/`pro` was previously
  told to *"upgrade to Starter"* — a plan that does not exist in their product
  — and got a dangling *"Or"* when no ladder row matched.
* The upgrade prompt now names **the next tier in YOUR OWN `tiers[]`**, found
  by `sort_order` and printed as its `display_name`, and only when that tier
  genuinely grants more of the resource in question. No higher tier ⇒ **the
  clause is omitted entirely**; the sentence reads correctly with and without
  it. The tier's own `upgrade_url` is rendered as the CTA.
* **New optional resource field `action_hint`** — end-customer remediation
  copy shown in 429 responses ("Archive a project to free up a slot."),
  distinct from `description` (admin-facing prose). Absent ⇒ the sentence is
  omitted rather than invented.
* Units **pluralise**: `1 widget` / `2 widgets` (was `1 widgets`). Declare
  `unit` in its plural form; the library prints the singular at exactly one.
* **Thresholds are config everywhere**: `QuotaState.severity` and the warning
  wording now read the configured `warning_threshold`/`critical_threshold`,
  the same values the enforcement path already used. A consumer with custom
  thresholds previously got correct enforcement beside a wrong severity.
* Copy lives in an overridable `Templates` dataclass (the shape the Go runtime
  had from day one). There is deliberately **no `messages` config section**
  config supplies the facts, the library owns the sentence.
* `quota-config.example.json` is rebuilt around **neutral generic-SaaS
  vocabulary** with a populated, annotated `resources[]` section (every
  `counter_type` demonstrated once), plus `engine_mode`, `shadow_mode`, burst,
  thresholds and per-user sub-quotas shown doing real work. It previously
  declared **zero resources** while its tier limits referenced resource keys
  keys it never defined — it only "worked" because the library had been taught
  that one consumer's vocabulary.
* **Permanent control:** the key/const census now forbids any
  consumer-specific identifier — resource key, tier name, service name — from
  library LOGIC (`tests/test_declared_not_discovered_20260721.py`).


**⚠️ Breaking, action-required — shipped as a PATCH.**
This file's own stated policy ("a change that requires you to do something to
keep working is at least a MINOR") would make this release `0.7.0`; it was
published as a patch bump, consistent with standing practice for this
library. **The version number is therefore NOT a reliable signal of breakage
for this release; the migration note is.**
**Read `docs/migrating-from-ambient-resolution.md`
before upgrading** and run the new `python -m ab0t_quota preflight` in CI —
it reproduces every startup verdict read-only, before any deploy.

* The library resolves every dependency from **declared sources only**
  (config / namespaced `QUOTA_*`/`AB0T_*` env). Generic `REDIS_URL`,
  `REDIS_PASSWORD`, `STRIPE_WEBHOOK_SECRET`, `AUTH_SERVICE_URL` are **never
  read**; a leftover generic name logs a startup ERROR naming the
  replacement. No value is ever invented (no `redis://localhost:6379/0`, no
  default region, no default tier catalog).
* Missing `quota-config.json`, missing `tiers`, undeclared
  `storage.redis_url` (local/byo_redis): **fatal, typed errors**
  (QUOTA-CFG-001…006) naming the fix and what pre-0.7 would have used.
* Config is schema-validated before any I/O; `null` ≠ absent ≠ invalid;
  unknown/mistyped storage keys are errors; custom `storage.redis_key_prefix`
  is refused (announced in 0.6.x; was silently ignored).
* **Table creation is opt-in**: `storage.auto_create_tables` (default false).
  Existing environments unaffected; fresh deploys pre-create or opt in. All
  self-created tables are tagged. Pre-0.7 self-created handler-ledger tables
  must add `gsi1`/`gsi2` online before upgrading (they now refuse boot).
* Startup logs the RESOLVED DEPENDENCIES plan (with provenance, secrets
  redacted) and the OUTBOUND TARGETS inventory before contacting anything;
  `AB0T_QUOTA_OFFLINE=true` boots contacting nothing (dev/CI).
* The Stripe webhook route mounts/verifies only with
  `AB0T_QUOTA_STRIPE_WEBHOOK_SECRET`; unset ⇒ loud refusal (was: silently
  used the generic name — a co-deployed service's secret 400s every webhook
  and credit grants never land).
* Bridge mode hard-requires `AB0T_MESH_API_KEY` + `service_name`
  (QUOTA-CFG-007/008). Bridge tier/usage reads never invent `"free"`: a
  billing outage raises a typed `BridgeUnavailableError` (default,
  fail-closed) or reports tier UNKNOWN under `AB0T_QUOTA_BRIDGE_FAIL_OPEN`.
* The 2026-07-21 incident's fix: an unreachable or unauthenticated Redis now
  refuses with a typed reachability error naming the credential/network cause
  and WHICH declared source supplied the URL — never a Redis Cluster topology
  verdict (the misdiagnosis that opened the incident is structurally
  impossible; no `*_confirmed_*` assertion masks it). Transient boot blips are
  absorbed by a bounded retry (`storage.connect_retry_seconds`, default 30s,
  0 = immediate); auth failures never consume the budget. Topology is now
  probed primarily on the DATA PLANE (a multi-key op in the library's own
  keyspace), so a least-privilege ACL user needs no `INFO`/`CLUSTER`/`CONFIG`
  privileges — see docs/requirements.md for the minimal ACL.
* New: `python -m ab0t_quota preflight` (`check` alias) — schema, resolved
  plan + provenance, every startup gate read-only, exit codes separating
  config (2) / gate refusal (1) / unreachable-or-credentials (3).
  `--check-mesh` is opt-in and read-only; the only server-visible write is
  the counter's SCRIPT LOAD (skippable).
* New operator assertions: `storage.redis_scripting_confirmed` (the hatch
  for an unrunnable SCRIPT probe — never overrides a rejected script);
  documented provider notes for CONFIG-less managed Redis.
* New CLI verbs (names are contract, shared with Go's `quotactl`;
  `docs/cli.md`): **`doctor`** — grades production POSTURE (persistence
  behind assertions, PITR asserted-not-observed, eviction facts, ACL/IAM
  breadth, encryption, retention) over the same evaluators boot uses,
  reports what it could not check as `not_checked`, `--json` extends
  `preflight-report/v1` with a posture section; **`provision`** — emits
  conforming infra artifacts (`--emit compose|terraform|acl|iam`) generated
  from the enforcing gate registry, or `--local` for one verified local dev
  Redis. Never creates cloud resources.
* New `storage` keys (schema-strict, all optional): `connect_retry_seconds`
  (boot-retry budget, default 30); `keyspace_version` /
  `keyspace_dual_write` — counter key shape v1/v2 + migration dual-write.
  **Defaults are v1 / no-dual: an existing consumer changing nothing is
  unaffected.** Declaring v2/dual is refused by `setup_quota` until the
  setup wiring lands (`docs/keyspace.md`); boot guards QUOTA-CFG-011/012
  protect a migrated keyspace either way.
* `QUOTA-CFG-nnn` is now ONE registry shared byte-identically with the Go
  runtime (`conformance/quota-cfg-registry.json`); every code is
  documented with its remedy in `docs/error-codes.md`.
* Billing mesh API: tier-limit reads and per-org overrides accept
  `?service=` — an override can bind to one mesh service; omitted stays
  org-wide (pre-existing overrides keep their org-wide meaning). See
  `docs/mesh-quota-api.md`.
* New docs: `docs/requirements.md` (the prerequisites contract),
  `docs/migrating-from-ambient-resolution.md` (self-audit + renames),
  `docs/cli.md`, `docs/error-codes.md`, `docs/keyspace.md`.

## [0.6.2] — 2026-07-13

### ⚠️ Breaking (bridge mode) — bridge now FAILS CLOSED by default
In **bridge mode**, when the mesh
billing service is unreachable or errors, the quota gate previously **failed OPEN**
(`decision: "allow"`) — which, during a billing outage, admits usage that can't be
recorded = **lost revenue**. It now **fails CLOSED** (`decision: "deny"`, the guard
returns 429) by default, so a billing outage can never admit unbilled usage.

**Action:** a consumer that prefers *availability over billing* (let traffic through
during a billing outage, accepting some unbilled usage) must now **opt in** by setting
`AB0T_QUOTA_BRIDGE_FAIL_OPEN=true`. Every outage fallback is logged loudly with the
policy in effect. Matches the middleware default (`fail_open=False`). Engine-local mode
is unaffected (only bridge mode had the fail-open fallback).

All notable changes to `ab0t-quota`. This project follows semantic versioning:
a change that requires you to do something to keep working is at least a MINOR.

## [0.6.1] — 2026-07-12

**Theme: the library now refuses to lose your money silently — it fails loud
instead of failing quiet. You write *less* integrity code, not more.**

The library now owns idempotency, generation counters, TTL windows,
reconciliation, event ordering, outbox delivery, drift detection, and crash
recovery. If your service hand-built any of these, you can delete them.

### ⚠️ Action required (money-safety) — a mis-configured service now refuses to start

These are new. Each fails **loudly at startup** rather than coming up and quietly
mis-billing. If you take money, the library will not let you do it on storage
that can silently drop an event.

1. **Paid billing needs a durable store.** With `enable_paid` set and no durable
   outbox store, the service **refuses to start**. Use DynamoDB (the default), or
   Redis confirmed durable (below).
2. **Redis used for the outbox must be durable and non-evicting.** At startup the
   library checks persistence + eviction policy and refuses if pending billing
   events could be evicted. On ElastiCache (where `CONFIG` is disabled) set
   `outbox.redis_durability_confirmed: true` to assert you've checked.
   *Recommended: use DynamoDB and skip this.*
3. **Custom Redis key prefixes are no longer allowed.** `storage.redis_key_prefix`
   must be the default — a custom value forks the keyspace and breaks cross-runtime
   sharing.
4. **Operator, once per environment (~30s): confirm your Redis is not clustered.**
   The atomic counter uses multi-key Lua; on a clustered Redis those fail
   (`CROSSSLOT`) without a keyspace migration. Single-node Redis is unaffected.

### The one thing you still reason about

If you register an **auth-event handler with a side effect** (sends email, calls a
third party) **and give it no business idempotency key**, a crash-recovery replay
could run that side effect twice. The built-in credit-grant handler is safe. **If
you write a custom handler with side effects, pass a `key`.**

### Compatibility

- Requires the billing service to expose the activation-settlement endpoint
  (`/settle`) and an inputs-aware commit. **Confirm your billing deployment
  supports these before adopting this version.**
- Config surface: one `quota-config.json` + (if your usage lives in your own
  tables) one `observed_usage_provider` callback answering "what is live right
  now?" — the only domain knowledge the library cannot have.

### Migration checklist

- [ ] Point the outbox at DynamoDB (or a confirmed-durable Redis).
- [ ] Remove any custom `redis_key_prefix`.
- [ ] Confirm Redis is single-node (or migrate keyspace for cluster).
- [ ] Add a `key` to any custom side-effecting auth-event handler.
- [ ] Confirm billing is deployed with `/settle` before you adopt.

See `docs/quickstart.md` and `docs/deployment.md` for the full setup.
