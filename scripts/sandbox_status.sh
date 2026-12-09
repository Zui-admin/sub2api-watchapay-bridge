#!/usr/bin/env bash
# Sandbox closed-loop test — Step 2:
# Inspect bridge state (via Authorization header), Sub2API order state, and balance.
# Usage: USER_ID=1 ./scripts/sandbox_status.sh [path/to/.env]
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
PG_CONTAINER="$(getenv SUB2_PG_CONTAINER sub2api-postgres)"
PG_USER="$(getenv SUB2_PG_USER sub2api)"
PG_DB="$(getenv SUB2_PG_DB sub2api)"
TOKEN="$(getenv ADMIN_TOKEN)"
USER_ID="${USER_ID:-1}"
OUT="$(cat "$ROOT_DIR/data/sandbox-order.txt" 2>/dev/null || true)"

if [ -n "$TOKEN" ]; then
  echo "==> Bridge status (/admin/state)"
  docker exec -e ADMIN_TOKEN="$TOKEN" "$BRIDGE_CONTAINER" python - <<'PY'
import json
import os
import urllib.request

req = urllib.request.Request(
    "http://127.0.0.1:8080/admin/state?limit=10",
    headers={"Authorization": f"Bearer {os.environ['ADMIN_TOKEN']}"},
)
data = json.load(urllib.request.urlopen(req, timeout=10))
print("summary:", data.get("summary"))
if data.get("orphans"):
    print("orphans:", data["orphans"])
for o in data.get("orders", []):
    print(
        o["out_trade_no"],
        o["mode"],
        o["user"],
        f"¥{o['amount_cny']}",
        o["status"],
        f"attempts={o['attempts']}",
        f"mail={o.get('mail_status') or '-'}",
        o["note"],
    )
PY
else
  echo "==> ADMIN_TOKEN is unset; skipping /admin/state"
fi

if [ -n "$OUT" ]; then
  echo "==> Sub2API order $OUT"
  docker exec -i "$PG_CONTAINER" psql -v ON_ERROR_STOP=1 -v out_no="$OUT" -U "$PG_USER" -d "$PG_DB" -At <<'SQL'
SELECT id, status, pay_amount, payment_trade_no,
       paid_at IS NOT NULL AS paid,
       completed_at IS NOT NULL AS completed,
       failed_reason
FROM payment_orders
WHERE out_trade_no = :'out_no';
SQL
fi

echo "==> Test user $USER_ID balance now"
docker exec -i "$PG_CONTAINER" psql -v ON_ERROR_STOP=1 -v uid="$USER_ID" -U "$PG_USER" -d "$PG_DB" -At <<'SQL'
SELECT id, email, balance FROM users WHERE id = :'uid'::bigint;
SQL

echo "==> Recent bridge logs"
docker logs --tail 20 "$BRIDGE_CONTAINER" 2>&1
