#!/usr/bin/env bash
# Enable or disable a Sub2API WatchaPay provider instance.
# Usage: ./scripts/toggle_provider.sh <sandbox|live|name-substring> <on|off> [path/to/.env]
set -euo pipefail

which="${1:?Usage: toggle_provider.sh <sandbox|live> <on|off> [.env]}"
state="${2:?Usage: toggle_provider.sh <sandbox|live> <on|off> [.env]}"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${3:-$ROOT_DIR/.env}"

if [ "$state" != "on" ] && [ "$state" != "off" ]; then
  echo "Error: state must be 'on' or 'off' (got '$state')" >&2
  exit 1
fi

getenv() {
  [ -f "$ENV_FILE" ] || { echo "${2:-}"; return; }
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

SUB2_CONTAINER="$(getenv SUB2_CONTAINER sub2api)"
NET="$(getenv SUB2_DOCKER_NETWORK sub2api_default)"
AE="${SUB2_ADMIN_EMAIL:-$(docker exec "$SUB2_CONTAINER" printenv ADMIN_EMAIL 2>/dev/null || true)}"
AP="${SUB2_ADMIN_PASSWORD:-$(docker exec "$SUB2_CONTAINER" printenv ADMIN_PASSWORD 2>/dev/null || true)}"

if [ -z "$AE" ] || [ -z "$AP" ]; then
  echo "Error: export SUB2_ADMIN_EMAIL and SUB2_ADMIN_PASSWORD if not present in container env." >&2
  exit 1
fi

docker run --rm -i --network "$NET" \
  -e AE="$AE" -e AP="$AP" \
  -e WHICH="$which" -e STATE="$state" \
  -e SUB2_API_BASE="${SUB2_API_BASE:-http://sub2api:8080}" \
  python:3.12-slim python - <<'PY'
import json
import os
import urllib.error
import urllib.request

BASE = os.environ["SUB2_API_BASE"].rstrip("/")
ALIASES = {
    "sandbox": ("sandbox", "沙箱"),
    "live": ("live", "正式"),
}


def call(method, path, payload=None, token=None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, {"raw": e.read().decode("utf-8", "replace")[:400]}


status, payload = call("POST", "/api/v1/auth/login", {"email": os.environ["AE"], "password": os.environ["AP"]})
token = (payload.get("data") or {}).get("access_token") or payload.get("access_token")
if status != 200 or not token:
    raise SystemExit(f"Sub2API admin login failed: HTTP {status}")

status, payload = call("GET", "/api/v1/admin/payment/providers", token=token)
items = payload.get("data") or payload.get("providers") or []
if isinstance(items, dict):
    items = items.get("items", [])

want = os.environ["WHICH"].strip()
needles = ALIASES.get(want.lower(), (want,))


def matches(item):
    name = (item.get("name") or "").lower()
    return any(n.lower() in name for n in needles)


target = next((i for i in items if matches(i)), None)
if not target:
    avail = [i.get("name") for i in items]
    raise SystemExit(f"provider instance not found for {want!r}; available={avail}")

enable = os.environ["STATE"] == "on"
status, resp = call("PUT", f"/api/v1/admin/payment/providers/{target['id']}", {"enabled": enable}, token)
print("update", target["name"], "-> HTTP", status, ("" if status == 200 else str(resp)[:300]))

status, payload = call("GET", "/api/v1/admin/payment/providers", token=token)
items = payload.get("data") or payload.get("providers") or []
if isinstance(items, dict):
    items = items.get("items", [])
for i in items:
    print(
        "instance",
        i.get("id"),
        i.get("name"),
        "enabled=",
        i.get("enabled"),
        "limits=",
        i.get("limits"),
        "types=",
        i.get("supported_types"),
    )
PY
