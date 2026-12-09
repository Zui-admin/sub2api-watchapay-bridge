#!/usr/bin/env bash
# Create or update the Sub2API EasyPay provider instances pointing at the
# local watchapay-bridge container. Existing enabled/disabled states are
# preserved (new instances default to disabled for safety).
# Usage: ./scripts/configure_sub2.sh [path/to/.env]
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${1:-$ROOT_DIR/.env}"

if [ ! -f "$ENV_FILE" ]; then
  echo "Error: env file not found: $ENV_FILE" >&2
  exit 1
fi

getenv() {
  python3 - "$ENV_FILE" "$1" "${2:-}" <<'PY'
import sys
path, key, default = sys.argv[1], sys.argv[2], sys.argv[3]
val = default
with open(path, encoding="utf-8") as fh:
    for line in fh:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            val = v.strip().strip('"').strip("'")
            break
print(val)
PY
}

BRIDGE_CONTAINER="$(getenv BRIDGE_CONTAINER sub2api-watchapay-bridge)"
SUB2_CONTAINER="$(getenv SUB2_CONTAINER sub2api)"
NET="$(getenv SUB2_DOCKER_NETWORK sub2api_default)"
SB_PID="$(getenv WP_SANDBOX_PID)"
SB_PKEY="$(getenv WP_SANDBOX_PKEY)"
LV_PID="$(getenv WP_LIVE_PID)"
LV_PKEY="$(getenv WP_LIVE_PKEY)"
RETURN_URL="${RETURN_URL:-$(getenv RETURN_URL https://your-sub2api-domain.example.com/payment/result)}"
NOTIFY_URL="$(getenv SUB2_NOTIFY_URL http://sub2api:8080/api/v1/payment/webhook/easypay)"

AE="${SUB2_ADMIN_EMAIL:-$(docker exec "$SUB2_CONTAINER" printenv ADMIN_EMAIL 2>/dev/null || true)}"
AP="${SUB2_ADMIN_PASSWORD:-$(docker exec "$SUB2_CONTAINER" printenv ADMIN_PASSWORD 2>/dev/null || true)}"

if [ -z "$AE" ] || [ -z "$AP" ]; then
  echo "Error: unable to obtain Sub2API admin credentials." >&2
  echo "Please export SUB2_ADMIN_EMAIL and SUB2_ADMIN_PASSWORD before running this script." >&2
  exit 1
fi

TIERS_JSON="$(docker exec "$BRIDGE_CONTAINER" python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/tiers', timeout=5).read().decode())")"

docker run --rm -i --network "$NET" \
  -e AE="$AE" -e AP="$AP" \
  -e SB_PID="$SB_PID" -e SB_PKEY="$SB_PKEY" \
  -e LV_PID="$LV_PID" -e LV_PKEY="$LV_PKEY" \
  -e TIERS_JSON="$TIERS_JSON" \
  -e NOTIFY_URL="$NOTIFY_URL" \
  -e RETURN_URL="$RETURN_URL" \
  -e SUB2_API_BASE="${SUB2_API_BASE:-http://sub2api:8080}" \
  -e BRIDGE_API_BASE="${BRIDGE_API_BASE:-http://watchapay-bridge:8080}" \
  python:3.12-slim python - <<'PY'
import json
import os
import urllib.error
import urllib.request

BASE = os.environ["SUB2_API_BASE"].rstrip("/")
BRIDGE_BASE = os.environ["BRIDGE_API_BASE"].rstrip("/")
tiers_data = json.loads(os.environ["TIERS_JSON"])["modes"]


def call(method, path, payload=None, token=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        return e.code, {"raw": body[:400]}


status, payload = call("POST", "/api/v1/auth/login", {"email": os.environ["AE"], "password": os.environ["AP"]})
token = (payload.get("data") or {}).get("access_token") or payload.get("access_token")
if status != 200 or not token:
    print("Sub2API admin login failed:", status, str(payload)[:200])
    raise SystemExit(1)

status, current = call("GET", "/api/v1/admin/payment/providers", token=token)
items = current.get("data") or current.get("providers") or []
if isinstance(items, dict):
    items = items.get("items", [])
existing = {i.get("name"): i for i in items if isinstance(i, dict)}


def tier_bounds(mode_name, fallback_min, fallback_max):
    arr = (tiers_data.get(mode_name) or {}).get("tiers_cny") or []
    if not arr:
        return fallback_min, fallback_max
    return min(arr), max(arr)


def build_instance(name, pid, pkey, tmin, tmax, enabled=False):
    return {
        "provider_key": "easypay",
        "name": name,
        "config": {
            "pid": pid,
            "pkey": pkey,
            "apiBase": BRIDGE_BASE,
            "notifyUrl": os.environ["NOTIFY_URL"],
            "returnUrl": os.environ["RETURN_URL"],
            "refundSuccessCode": "1",
        },
        "supported_types": ["alipay"],
        "enabled": enabled,
        "payment_mode": "qrcode",
        "sort_order": 0,
        "limits": json.dumps({"alipay": {"singleMin": tmin, "singleMax": tmax}}, separators=(",", ":")),
        "refund_enabled": False,
        "allow_user_refund": False,
    }


plan = []
if os.environ.get("SB_PID"):
    tmin, tmax = tier_bounds("sandbox", 1, 100)
    prev = existing.get("爱猹收（沙箱·支付宝）")
    plan.append(
        build_instance(
            "爱猹收（沙箱·支付宝）",
            os.environ["SB_PID"],
            os.environ["SB_PKEY"],
            tmin,
            tmax,
            enabled=bool(prev and prev.get("enabled")),
        )
    )
if os.environ.get("LV_PID"):
    tmin, tmax = tier_bounds("live", 1, 100)
    prev = existing.get("爱猹收（正式·支付宝）")
    plan.append(
        build_instance(
            "爱猹收（正式·支付宝）",
            os.environ["LV_PID"],
            os.environ["LV_PKEY"],
            tmin,
            tmax,
            enabled=bool(prev and prev.get("enabled")),
        )
    )

for spec in plan:
    if spec["name"] in existing:
        iid = existing[spec["name"]]["id"]
        status, resp = call("PUT", f"/api/v1/admin/payment/providers/{iid}", spec, token)
        print(f"updated {spec['name']} id={iid} -> HTTP {status}")
    else:
        status, resp = call("POST", "/api/v1/admin/payment/providers", spec, token)
        print(f"created {spec['name']} -> HTTP {status}")
    if status not in (200, 201):
        print("  error:", str(resp)[:300])

status, current = call("GET", "/api/v1/admin/payment/providers", token=token)
items = current.get("data") or current.get("providers") or []
if isinstance(items, dict):
    items = items.get("items", [])
for i in items:
    cfg = i.get("config") or {}
    print(
        "instance",
        i.get("id"),
        i.get("name"),
        "enabled=",
        i.get("enabled"),
        "mode=",
        i.get("payment_mode"),
        "types=",
        i.get("supported_types"),
        "limits=",
        i.get("limits"),
        "returnUrl=",
        cfg.get("returnUrl"),
    )
PY
