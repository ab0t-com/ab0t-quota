# Releasing `ab0t-quota`

This is a public library — customers drop it into their services to get billing/quota/payments. Releases go through `scripts/push.sh` which gates on gitleaks, live-secret patterns, pytest, version consistency, internal-only phrases, and customer-name leakage.

## Which number to bump

| Bump | When |
|---|---|
| **patch** (`0.7.0` → `0.7.1`) | the default: bug fixes and **additive** features (new options, new functions, new config keys) with every existing default unchanged. When in doubt, PATCH. |
| **minor** (`0.7.0` → `0.8.0`) | only a breaking change (something a caller depends on changes or goes away) or a **changed default** (an unchanged config behaves differently). Ship a migration kit. |

Releases are cut once, after all the current work is in and verified — not in between.

## TL;DR

```bash
# 1. Bump version (both files MUST match)
#    pyproject.toml         version = "X.Y.Z"
#    ab0t_quota/__init__.py __version__ = "X.Y.Z"

# 2. Commit
git add -A && git commit -m "vX.Y.Z: <one-line change summary>"

# 3. Dry-run to validate gates (no push)
DRY_RUN=1 bash scripts/push.sh vX.Y.Z

# 4. Real push (creates annotated tag, pushes branch + tag)
bash scripts/push.sh vX.Y.Z
```

The script is idempotent — re-running after a partial failure picks up where it left off.

## Env vars / flags

| Var | Effect |
|---|---|
| `DRY_RUN=1` | Run every gate; do not push. Use this first. |
| `AUTO_CONFIRM=1` | Skip the `y/N` prompt. CI only. |
| `SKIP_CHECK=1` | Bypass `pre-publish.sh`. **Don't.** The git pre-push hook fires regardless and it's the safety net for a public repo. |

Tag format is mandatory `vMAJOR.MINOR.PATCH` (or `vX.Y.Z-rcN`). The script aborts if the tag doesn't match `pyproject.toml`.

## What the pre-publish gate checks

1. **Gitleaks scan** — full repo. Install `gitleaks` first (`brew install gitleaks` or see [releases](https://github.com/gitleaks/gitleaks/releases)). Failures = real secrets in tracked files.
2. **Live-secret pattern scan** — only files changed since the last tag. Catches `sk_live_…`, `pk_live_…`, `whsec_…`, `AKIA…`, `gh[oprs]_…`, `xox[baprs]-…`, `ab0t_sk_live_…`.
3. **Pytest** — `pytest -q --tb=line` against your venv (or system `python3`). All tests must pass.
4. **Version consistency** — `pyproject.toml` `version =` and `ab0t_quota/__init__.py` `__version__ =` must match, and the tag must be `v<that version>`.
5. **Tag readiness** — tag doesn't exist remotely (or exists at HEAD = idempotent retry).
6. **Internal-only content** — warns on new files under `dev/` or containing `CONFIDENTIAL`, `INTERNAL ONLY`, `DO NOT DISTRIBUTE`, `PROPRIETARY`, `Customer:`, `Revenue:`, `MRR:`, `ARR:`.
7. **Customer name leakage** — fails on names from the allowlist in `scripts/pre-publish.sh:243`. Add real customer names as you sign them.
8. **.gitignore sanity** — `.env`, `*.pem`, `*.key`, `credentials.json`, `secrets.json` are all ignored AND not tracked.
9. **Tracked-but-ignored** — no tracked file is matched by `.gitignore`.
10. **Packaging gate** — `scripts/packaging-gate.sh`, when a tag is published (`push.sh` sets `PRE_PUBLISH_TAG`) or with `PACKAGING_GATE=1`: builds the wheel from `HEAD`, installs it into a FRESH venv per install shape (no extra, `[billing]`, `[all]`) and runs `scripts/packaging_probe.py` in each — import the package and construct a `QuotaEngine`; for `[billing]` / `[all]` a `ResourceMeter` on an SNS `LifecycleEmitter` (needs `boto3`) and the billing router's dependencies; for `[all]` `aioboto3`; with no extra, an SNS topic must be refused at construction. It needs your package index (it installs the dependencies). This is the only check that sees what a client's install has — 0.6.10 passed every test in a full dev venv while `httpx` (core) and `boto3` (`[billing]`) were undeclared. Run it alone: `bash scripts/packaging-gate.sh`.

A failure exits non-zero with the offending file/line — fix and re-run.

## After the push lands

1. Check the tag landed: `https://github.com/ab0t-com/ab0t-quota/releases/tag/vX.Y.Z`
2. Bump consumer `requirements.txt` pins from the previous `@vA.B.C` to `@vX.Y.Z`. Do not leave a consumer on `@main`: a floating ref picks up the next breaking release untested.
3. If breaking: post in `#mesh-platform` and tag the change with `BREAKING:` in the commit summary.
4. Last step, every release: regenerate the SDK catalog (`gen_sdk_catalog.py`), run the library pin check (`check_library_pins.py`), and bump every consumer it lists (service pins, docs, skills, website install lines) until it passes.

## Recovery from a half-pushed state

The script's idempotency rules (see top of `push.sh`):
- Tag exists locally at HEAD, missing on remote → re-run, it'll push the tag.
- Tag exists remotely at HEAD → re-run, it'll say "nothing to do".
- Tag exists somewhere OTHER than HEAD → that version is burned. Bump to next patch and re-run.
- Stale local tag (different SHA) → `git tag -d vX.Y.Z` then re-run.

## When NOT to release

- Tests are skipping silently because `pytest` couldn't find a venv. Make sure `pytest -q` actually runs N tests.
- You're adding a required parameter to a function or endpoint. That's a breaking change — bump the MINOR, not just the PATCH, and post `BREAKING:` in `#mesh-platform`. (See 0.2.7 → 0.2.8 retrospective: payment-service added `verification_token` as required on `/verify` without coordinating a lib release — caused a prod outage.)
- Your changes touch files in a customer's directory that shouldn't be in this repo. The lib is public; private content goes in the consumer's repo.

## Files involved

| File | Purpose |
|---|---|
| `scripts/push.sh` | The single command users run |
| `scripts/pre-publish.sh` | The gate — runs the checks above |
| `scripts/packaging-gate.sh` + `scripts/packaging_probe.py` | Check 10: wheel → fresh venv per install shape → probe |
| `scripts/install-hooks.sh` | Installs `.git/hooks/pre-push` so the gate also fires on plain `git push` |
| `pyproject.toml` | Authoritative version |
| `ab0t_quota/__init__.py` | Mirror version (must match pyproject) |
| `.gitleaksignore` | Allowlist for the gitleaks scan (use sparingly) |
