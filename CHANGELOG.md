# Changelog

All notable changes to this project will be documented in this file.

## [2.0.2] - 2026-12-09

Code audit hardening, subtle concurrency race fix, CI Node 24 upgrade, and visual polish.

### Fixed & Hardened
- **Reserve Units on Transient Post-Verify DB Error (`bridge/orders.py`)**: When an expired-order recovery callback returns `success` but the post-callback DB verification encounters a transient DB failure (`verified is None`), the bridge now immediately deducts `available -= units` for the remainder of that cycle so no sibling pending order of the same user can claim those in-flight units; added regression test (48 tests total).
- **Removed Dead Constant (`bridge/orders.py`)**: Removed unused `SUB2_GRACE_MINUTES` constant left over from v2.0.0.
- **Typed Config Validation (`bridge/config.py`)**: Numeric env vars (`WORK_INTERVAL_SECONDS`, `ORDER_TTL_HOURS`, `HTTP_TIMEOUT_SECONDS`, `SUB2_EXPIRED_GRACE_MINUTES`) now validate cleanly via `_env_float` and raise `ConfigError`.
- **SQLite Parent Dir Auto-Creation (`bridge/store.py`)**: Automatically creates parent directories for non-memory SQLite paths for smoother non-Docker runs.
- **Parameterized Shell Queries (`scripts/*.sh`)**: Hardened `init_postgres_role.sh`, `sandbox_new_order.sh`, and `sandbox_status.sh` with `psql -v` parameterization and strict numeric input guards.
- **GitHub Actions CI (`.github/workflows/ci.yml`)**: Upgraded to `actions/checkout@v7` and `actions/setup-python@v7` (eliminating Node 20 deprecation warnings) and added CLI `--version` smoke check.
- **Visual & Docs Polish**: Upgraded `docs/images/banner.png` to 3D frosted-glass hero design, synced `docs/images/architecture.png` with Sub2API v0.2.28+ expired recovery, and documented all env vars in `.env.example`.

## [2.0.1] - 2026-12-09

Verified compatibility with **Sub2API v0.2.28** and added automatic expired-order recovery with post-callback database double-verification.

### Added
- **Sub2API v0.2.28+ Expired Order Auto-Recovery (`SUB2_EXPIRED_GRACE_MINUTES`)**:
  - Defaults to `0` (unlimited recovery within `ORDER_TTL_HOURS`), aligning with Sub2API v0.2.28 (PR #9258) which recovers `EXPIRED` orders on verified EasyPay callbacks regardless of expiry age.
  - **Mandatory Post-Callback DB Verification (`_verify_sub2_credited`)**: After receiving `"success"` on an `EXPIRED` order callback, the bridge re-queries Sub2API PostgreSQL to verify the order actually moved to `PAID`/`RECHARGING`/`COMPLETED` before consuming WatchaPay quota. On legacy Sub2API (`< 0.2.28`) that swallows expired callbacks without crediting, quota stays intact and triggers an orphan alert instead.
  - Supports setting a positive `SUB2_EXPIRED_GRACE_MINUTES` (e.g. `5`) if strict pre-check gating is preferred.
- Added regression unit tests covering v0.2.28+ expired recovery, legacy Sub2API swallowed-callback protection, and strict pre-check gating (47 tests total).

## [2.0.0] - 2026-12-09

Open-source release with security hardening, operational upgrades, and enhanced email notifications.

### Added
- **Rich HTML + Plain-Text Email Notifications (`bridge/mailer.py`)**: Responsive HTML payment receipt cards (with plain-text multipart fallback and strict HTML escaping for all untrusted user fields), configurable via `SMTP_HTML`.
- **Orphan Paid Quota Alert Emails (`ADMIN_ALERT_ORPHAN`)**: Automatically alerts administrators (deduplicated) when paid WatchaPay quota has no matching open Sub2API order (e.g., buyer paid after order expiry).
- **Admin Operational Endpoints & CLI**:
  - `POST /admin/reconcile` — trigger single-flight reconciliation immediately.
  - `POST /admin/test-mail` — send a live SMTP verification email via HTTP.
  - `GET /admin/state` — now includes order `summary` counts, active `orphans`, and per-order `mail_status`.
  - `python -m bridge.main --check-config` and `--test-mail` CLI utilities.
- **Header-Based Admin Auth**: `/admin/*` now supports `Authorization: Bearer <token>` and `X-Admin-Token` headers (while retaining `?token=` fallback).
- **`SUB2_FORCE_NOTIFY_URL`**: Optional flag to always deliver webhooks to the internal Docker `SUB2_NOTIFY_URL` regardless of external `notify_url` form parameters.
- **Dynamic Frontend Tier Patcher (`scripts/patch_sub2_frontend.py`)**: Supports `--tiers`, `--from-bridge`, `--backup`, `--dry-run`, `--keep-subscription-tab`, `--keep-custom-amount`, and idempotent re-patching.
- **GitHub Actions CI**: Automated unit/HTTP/patch tests, script syntax check, and Docker image build check.

### Fixed & Hardened
- **Log Redaction (`bridge/server.py`)**: Fixed `BaseHTTPRequestHandler` DEBUG logging so query-string secrets (`key`, `pkey`, `token`, `sign`) are strictly scrubbed and never emitted.
- **Provider Toggle Matching (`scripts/toggle_provider.sh`)**: Fixed `sandbox` / `live` matching against Chinese provider names (`沙箱` / `正式`).
- **Single-Flight Reconciliation Lock (`bridge/orders.py`)**: Prevents concurrent race conditions between background polling and manual `/admin/reconcile`.
- **SQL-Safe PostgreSQL Role Init (`scripts/init_postgres_role.sh`)**: Uses `psql` variables with `format('%I' / '%L')` to safely handle special characters in passwords.
- **Standardized `Dockerfile` & `compose.yaml`**: Removed private offline wheelhouse dependency; added optional `PIP_INDEX_URL` build arg and env-driven network/container naming.
- **Constant-Time EasyPay Signing (`bridge/easypay.py`)**: Switched to `hmac.compare_digest` with case-insensitive hex verification.
