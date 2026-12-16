#!/bin/sh
# Creates the Building Intelligence database roles on FIRST initialization of the Postgres
# volume (docker-entrypoint-initdb.d): bi_owner (schema owner, migrations) and bi_app
# (runtime, NOSUPERUSER NOBYPASSRLS). The SQL lives in backend/db/roles.sql, mounted at
# /opt/bi-db/roles.sql. Existing volumes are not touched: see docs/database.md.
set -eu

: "${BI_OWNER_PASSWORD:?BI_OWNER_PASSWORD must be set}"
: "${BI_APP_PASSWORD:?BI_APP_PASSWORD must be set}"

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    -v owner_role="${BI_OWNER_USER:-bi_owner}" \
    -v owner_password="$BI_OWNER_PASSWORD" \
    -v app_role="${BI_APP_USER:-bi_app}" \
    -v app_password="$BI_APP_PASSWORD" <<'EOSQL'
SELECT set_config('bi.owner_role', :'owner_role', false),
       set_config('bi.owner_password', :'owner_password', false),
       set_config('bi.app_role', :'app_role', false),
       set_config('bi.app_password', :'app_password', false) \g /dev/null
\i /opt/bi-db/roles.sql
EOSQL
