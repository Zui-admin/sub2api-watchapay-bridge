# Changelog

All notable changes to this project will be documented in this file.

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
