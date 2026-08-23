#!/usr/bin/env bash
set -euo pipefail

read_secret() {
  local secret_path="$1"
  local secret_value
  secret_value="$(tr -d '\r\n' < "$secret_path")"
  if [[ -z "$secret_value" ]]; then
    echo "required database role secret is empty" >&2
    return 1
  fi
  printf '%s' "$secret_value"
}

api_password="$(read_secret /run/secrets/api_db_password)"
runtime_password="$(read_secret /run/secrets/runtime_db_password)"
worker_password="$(read_secret /run/secrets/worker_db_password)"

psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  --set=api_password="$api_password" \
  --set=runtime_password="$runtime_password" \
  --set=worker_password="$worker_password" <<'SQL'
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='agent_poly_api') THEN
    CREATE ROLE agent_poly_api LOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='agent_poly_runtime') THEN
    CREATE ROLE agent_poly_runtime LOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='agent_poly_worker') THEN
    CREATE ROLE agent_poly_worker LOGIN;
  END IF;
END
$$;
ALTER ROLE agent_poly_api LOGIN PASSWORD :'api_password';
ALTER ROLE agent_poly_runtime LOGIN PASSWORD :'runtime_password';
ALTER ROLE agent_poly_worker LOGIN PASSWORD :'worker_password';
SQL

unset api_password runtime_password worker_password

