#!/usr/bin/env bash
# Sandbox closed-loop test — Step 1:
# Insert a PENDING Sub2API balance order for the test user, then ask the
# watchapay-bridge to create the matching WatchaPay sandbox checkout.
# Usage: USER_ID=1 AMOUNT=1.00 ./scripts/sandbox_new_order.sh [path/to/.env]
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

NET="$(getenv SUB2_DOCKER_NETWORK sub2api_default)"
PG_CONTAINER="$(getenv SUB2_PG_CONTAINER sub2api-postgres)"
PG_USER="$(getenv SUB2_PG_USER sub2api)"
PG_DB="$(getenv SUB2_PG_DB sub2api)"
NOTIFY_URL="$(getenv SUB2_NOTIFY_URL http://sub2api:8080/api/v1/payment/webhook/easypay)"
RETURN_URL="$(getenv RETURN_URL https://your-sub2api-domain.example.com/payment/result)"
SB_PID="$(getenv WP_SANDBOX_PID)"
SB_PKEY="$(getenv WP_SANDBOX_PKEY)"

if [ -z "$SB_PID" ] || [ -z "$SB_PKEY" ]; then
  echo "Error: WP_SANDBOX_PID and WP_SANDBOX_PKEY must be configured in $ENV_FILE" >&2
  exit 1
fi

USER_ID="${USER_ID:-1}"
AMOUNT="${AMOUNT:-1.00}"
if [[ ! "$USER_ID" =~ ^[0-9]+$ ]]; then
  echo "Error: USER_ID must be a positive integer (got '$USER_ID')" >&2
  exit 1
fi
if [[ ! "$AMOUNT" =~ ^[0-9]+(\.[0-9]{1,2})?$ ]]; then
  echo "Error: AMOUNT must be a valid decimal amount (got '$AMOUNT')" >&2
  exit 1
fi
OUT="sub2_wptest_$(date +%Y%m%d%H%M%S)"
STATE_FILE="$ROOT_DIR/data/sandbox-order.txt"
mkdir -p "$ROOT_DIR/data"

PROVIDER_INSTANCE_ID="${PROVIDER_INSTANCE_ID:-}"
if [ -z "$PROVIDER_INSTANCE_ID" ]; then
  PROVIDER_INSTANCE_ID="$(docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d "$PG_DB" -Atc \
    "SELECT id FROM payment_provider_instances WHERE provider_key='easypay' AND (name ILIKE '%沙箱%' OR name ILIKE '%sandbox%') ORDER BY id DESC LIMIT 1" 2>/dev/null || true)"
  PROVIDER_INSTANCE_ID="${PROVIDER_INSTANCE_ID:-1}"
fi

echo "==> Test user $USER_ID balance before:"
docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d "$PG_DB" -Atc \
  "SELECT id, email, balance FROM users WHERE id = $USER_ID;"

echo "==> Inserting PENDING test order $OUT (provider_instance_id=$PROVIDER_INSTANCE_ID)"
docker exec "$PG_CONTAINER" psql -U "$PG_USER" -d "$PG_DB" -v ON_ERROR_STOP=1 -Atc "
INSERT INTO payment_orders
  (user_id, user_email, user_name, amount, pay_amount, payment_type, order_type,
   provider_instance_id, provider_key, status, expires_at, client_ip, out_trade_no)
SELECT id, email, coalesce(username, ''), $AMOUNT, $AMOUNT, 'alipay', 'balance',
   '$PROVIDER_INSTANCE_ID', 'easypay', 'PENDING', now() + interval '30 minutes', '127.0.0.1', '$OUT'
FROM users WHERE id = $USER_ID
RETURNING id, out_trade_no, status, pay_amount;"

echo "$OUT" > "$STATE_FILE"

echo "==> Requesting checkout via watchapay-bridge (/mapi.php)"
docker run --rm -i --network "$NET" \
  -e PID="$SB_PID" -e PKEY="$SB_PKEY" \
  -e OUT="$OUT" -e AMOUNT="$AMOUNT" \
  -e NOTIFY_URL="$NOTIFY_URL" -e RETURN_URL="$RETURN_URL" \
  python:3.12-slim python - <<'PY'
import hashlib
import json
import os
import urllib.parse
import urllib.request

params = {
    "pid": os.environ["PID"],
    "type": "alipay",
    "out_trade_no": os.environ["OUT"],
    "notify_url": os.environ["NOTIFY_URL"],
    "return_url": os.environ["RETURN_URL"],
    "name": "余额充值（沙箱测试）",
    "money": os.environ["AMOUNT"],
    "clientip": "127.0.0.1",
}
base = "&".join(f"{k}={params[k]}" for k in sorted(params) if params[k] != "")
params["sign"] = hashlib.md5((base + os.environ["PKEY"]).encode()).hexdigest()
params["sign_type"] = "MD5"
data = urllib.parse.urlencode(params).encode()
req = urllib.request.Request("http://watchapay-bridge:8080/mapi.php", data=data, method="POST")
resp = json.load(urllib.request.urlopen(req, timeout=30))
print("code:", resp.get("code"), "msg:", resp.get("msg"))
print("trade_no:", resp.get("trade_no"))
print("PAYURL:", resp.get("payurl"))
print("QRCODE:", resp.get("qrcode"))
PY

echo
echo "下一步：在爱猹收沙箱环境中打开上面的 PAYURL（或扫描 QRCODE）完成模拟支付，然后运行 ./scripts/sandbox_status.sh 查看自动入账结果。"
