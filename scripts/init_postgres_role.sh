#!/usr/bin/env bash
# Create or update the least-privilege PostgreSQL read-only role used by the
# bridge to inspect Sub2API `payment_orders`.
# Usage: ./scripts/init_postgres_role.sh [path/to/.env]
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${1:-$ROOT_DIR/.env}"

if [ ! -f "$ENV_FILE" ]; then
  echo "Error: env file not found: $ENV_FILE" >&2
  echo "Hint: cp .env.example .env && chmod 600 .env" >&2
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

PG_CONTAINER="$(getenv SUB2_PG_CONTAINER sub2api-postgres)"
PG_USER="$(getenv SUB2_PG_USER sub2api)"
PG_DB="$(getenv SUB2_PG_DB sub2api)"
DSN="$(getenv SUB2_DSN)"

if [ -z "$DSN" ]; then
  echo "Error: SUB2_DSN is empty in $ENV_FILE" >&2
  exit 1
fi

read -r ROLE_NAME ROLE_PW < <(python3 - "$DSN" <<'PY'
import sys, urllib.parse
u = urllib.parse.urlparse(sys.argv[1])
user = urllib.parse.unquote(u.username or "")
pw = urllib.parse.unquote(u.password or "")
if not user or not pw:
    sys.exit("Error: SUB2_DSN must include both username and password")
print(f"{user}\t{pw}")
PY
)

echo "==> Configuring read-only PostgreSQL role '$ROLE_NAME' on container '$PG_CONTAINER' (db=$PG_DB)"
docker exec -i "$PG_CONTAINER" psql -v ON_ERROR_STOP=1 \
  -v role_name="$ROLE_NAME" \
  -v role_pw="$ROLE_PW" \
  -U "$PG_USER" -d "$PG_DB" >/dev/null <<'SQL'
SELECT format(
  'CREATE ROLE %I LOGIN CONNECTION LIMIT 6',
  :'role_name'
)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'role_name')
\gexec

SELECT format('ALTER ROLE %I WITH PASSWORD %L', :'role_name', :'role_pw')
\gexec

SELECT format('REVOKE ALL ON ALL TABLES IN SCHEMA public FROM %I', :'role_name')
\gexec

SELECT format('GRANT SELECT ON TABLE payment_orders TO %I', :'role_name')
\gexec
SQL

echo "==> Verifying least-privilege grants (expected: t|f)"
docker exec -i "$PG_CONTAINER" psql -v ON_ERROR_STOP=1 -v role_name="$ROLE_NAME" -U "$PG_USER" -d "$PG_DB" -At <<'SQL'
SELECT has_table_privilege(:'role_name', 'payment_orders', 'SELECT'),
       has_table_privilege(:'role_name', 'users', 'SELECT');
SQL
echo "Done."
