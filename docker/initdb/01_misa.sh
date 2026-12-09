#!/bin/sh
# Sets up the local database the same way as Azure. The postgres image runs
# this once, the first time the data volume is created. To run it again
# (for example after adding a migration): docker compose down -v
set -eu

# Same two roles as on Azure: misaadmin owns everything and bypasses RLS,
# misa_app is the API's role with no special attributes.
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<SQL
create role misaadmin login password '$LOCAL_ADMIN_PASSWORD' createrole createdb bypassrls;
create role misa_app  login password '$LOCAL_APP_PASSWORD';
alter database $POSTGRES_DB owner to misaadmin;
grant connect on database $POSTGRES_DB to misa_app;
grant usage on schema public to misa_app;
SQL

# Then the migrations, in order, as misaadmin, exactly as they ran on Azure.
for f in 001_tables.sql 002_functions.sql 003_rls.sql 004_error_codes.sql 005_lock_order.sql seed_dev.sql; do
  echo "loading $f"
  psql -v ON_ERROR_STOP=1 --single-transaction --quiet \
       --username misaadmin --dbname "$POSTGRES_DB" -f "/migrations/$f"
done
