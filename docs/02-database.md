# Phase 2: Port the database layer

**Goal:** move MISA's order tables, state machine and RLS from Supabase to Azure Database for PostgreSQL – Flexible Server, and work out which parts were real Postgres features and which were Supabase conveniences.

**Status:** ✅ Done

**Result:** [`db/`](../db) holds three migration files plus test data. They load cleanly on Azure, and every test in Step 8 passes when run as the app role.

## Steps

### 1. Postgres client tools

```bash
brew install postgresql@17
psql --version
```

This installs `psql` and `pg_dump`. My client ended up as v18, which works fine against a v17 server.

### 2. Matched the Postgres version

Supabase reports `PostgreSQL 17.6`, so the Azure server runs **Postgres 17** too.

### 3. Created the Flexible Server

```bash
export PGPASSWORD_ADMIN='***'   # single quotes, so zsh leaves special characters alone

az postgres flexible-server create \
  --resource-group misa-rg \
  --name misa-db-imman \
  --location eastasia \
  --tier Burstable \
  --sku-name Standard_B1ms \
  --storage-size 32 \
  --version 17 \
  --admin-user misaadmin \
  --admin-password "$PGPASSWORD_ADMIN" \
  --public-access "$(curl -s https://api.ipify.org)" \
  --yes
```

- **Burstable B1ms** is the smallest size (1 vCPU, 2 GB RAM)
- `--public-access <my IP>` adds a firewall rule so only my connection can reach the server
- This is the first resource in the project that costs money, so I stop it after every session:
  `az postgres flexible-server stop -g misa-rg -n misa-db-imman`

### 4. Created the `misa` database and connected

```bash
az postgres flexible-server db create --resource-group misa-rg --server-name misa-db-imman --name misa
psql "host=misa-db-imman.postgres.database.azure.com port=5432 dbname=misa user=misaadmin sslmode=require password=$PGPASSWORD_ADMIN"
```

The connection uses TLS 1.3, because Azure requires encrypted connections.

### 5. Created a separate role for the app

```sql
create role misa_app login;
\password misa_app
grant connect on database misa to misa_app;
grant usage on schema public to misa_app;
```

`\du` shows why this matters:

| Role | Attributes |
|---|---|
| `misaadmin` | Create role, Create DB, **Bypass RLS** |
| `misa_app` | *(none)* |

The admin role skips RLS entirely, and table owners skip it by default too. If the API connected as `misaadmin`, every policy would be silently ignored. The API connects as `misa_app`, so RLS applies.

### 6. Found the schema

The original MISA repo keeps its schema in `supabase/migrations/`, 47 files in all. There was no need to export anything from the live database. I read the migrations that touch orders and worked out the current version of each function from the latest migration that redefines it.

### 7. Ported a trimmed version

**What I kept:** users, admin roles, products, variants, inventory, orders, order items and the order audit trail. That covers the order state machine, stock reservation, row locking and RLS.

**What I left out:** bundles, pre-orders, on-site sales, emails, file storage, dashboards, and two older log tables that the audit trail had replaced. That took 47 migrations down to three files:

| File | Contents |
|---|---|
| [`001_tables.sql`](../db/001_tables.sql) | Types, tables, constraints, triggers |
| [`002_functions.sql`](../db/002_functions.sql) | Identity helpers, stock helpers, the state machine |
| [`003_rls.sql`](../db/003_rls.sql) | RLS policies and grants for `misa_app` |
| [`seed_dev.sql`](../db/seed_dev.sql) | Test users, products and stock (development only) |

Loaded with:

```bash
for f in db/001_tables.sql db/002_functions.sql db/003_rls.sql db/seed_dev.sql; do
  psql "$ADMIN_DB" -v ON_ERROR_STOP=1 --single-transaction -f "$f" || break
done
```

`--single-transaction` means a failed file leaves nothing half-created.

#### Supabase conveniences I had to replace

| Supabase | Plain Postgres replacement |
|---|---|
| `auth.uid()` | `current_app_user_id()`, which reads `current_setting('app.user_id', true)`. The API sets it with `SET LOCAL` in each transaction |
| `auth.users` table | My own `app_users` table |
| `anon` / `authenticated` roles | One app role, `misa_app` |
| Browsers query the database directly | The API is the only client. RLS becomes defence in depth instead of the front door |

#### Real Postgres features that carried over unchanged

`SELECT ... FOR UPDATE`, PL/pgSQL functions, `SECURITY DEFINER`, CHECK constraints, triggers, RLS itself.

#### Changes I made while porting

- **The state machine refuses invalid moves.** `reject_payment` and `cancel_order` only act on `SUBMITTED` orders. Otherwise an order could be rejected and then cancelled, releasing its stock twice. `set_fulfillment` only allows forward moves (`READY_FOR_PICKUP → COMPLETED`).
- **Stock helpers fail loudly.** Releasing a reservation no longer clamps with `greatest(0, ...)`, which would hide a double release. The `reserved >= 0` check raises an error instead.
- **Viewers are read-only.** Order actions require ADMIN or MERCH_OFFICER, not just any staff account.
- **No direct writes.** `misa_app` has SELECT only. Every change goes through a function, so state, stock and the audit trail always change together.
- **Functions are locked down by default.** Postgres lets every role run a new function unless told otherwise. I turned that off before creating anything, and granted each function on purpose.

### 8. Tested on Azure as `misa_app`

| Test | Result |
|---|---|
| A shopper sees only active products (2 of 3) | ✅ |
| A shopper can place an order but can't see any orders, including their own | ✅ |
| An admin sees the order; the total is computed from database prices | ✅ |
| A VIEWER trying to confirm a payment gets `Not authorised` | ✅ |
| An admin running `UPDATE orders` directly gets `permission denied` | ✅ |
| Calling the internal `release_variant()` gets `permission denied` | ✅ |
| Confirming moves the order to PAID / READY_FOR_PICKUP and deducts stock | ✅ |
| Confirming twice changes nothing | ✅ |
| Cancelling a paid order is refused | ✅ |
| `COMPLETED → READY_FOR_PICKUP` is refused | ✅ |
| Every action writes an audit row | ✅ |
| **Row lock:** a cancel waits for an uncommitted confirm, then is refused because the order is now PAID | ✅ |
| **Race:** 40 simultaneous checkouts for 10 caps, with carts in mixed item order | ✅ 10 placed, 0 deadlocks, never oversold |

The race also turned 5 connections away at the door (`remaining connection slots are reserved...`). The B1ms tier allows about 50 connections and keeps some for Azure's own use. Those requests never reached the database, so this isn't a correctness problem, but it's why the API in Phase 3 will use a **connection pool** instead of opening a connection per request.

#### How the race stays deadlock-free

Two carts with the same items in opposite order (shirt + cap vs. cap + shirt) can each lock their first item, then wait forever for the other's. `create_order()` prevents this by locking every inventory row in the cart **up front, sorted by variant id**. With one global lock order, that kind of waiting cycle can't form.

## Problems I hit

| Problem | Cause | Fix |
|---|---|---|
| Terminal stuck at `dquote>` | In zsh, `!` inside double quotes triggers history expansion. There was also a space after a line-continuation `\` | Put the password in a variable with **single quotes**, and make `\` the last character on the line |
| A second, much larger server appeared (General Purpose D4ds_v5, 128 GiB) | A broken create command ran without a working `--name`, so the CLI picked a name and its default size | Deleted it straight away. **Lesson:** list the resource group after any create command |
| Password showed up in the CLI output | `az postgres flexible-server create` prints the connection string, password included | Rotated it, and now redact output before sharing it |
| `the following arguments are required: --name/-n` | The current CLI uses `--name` for the database, not `--database-name` | `--name misa` |
| `pg_dump` couldn't resolve `db.<project>.supabase.co` | Supabase's direct connection address only works over IPv6 | Didn't need it: the migrations folder already held the schema |
| An internal function was still executable by `misa_app` | `alter default privileges IN SCHEMA public revoke ... from public` does nothing: per-schema defaults can only add privileges, never remove the built-in ones | Dropped `IN SCHEMA`, then confirmed with `has_function_privilege()` |
| `password authentication failed for user "misa_app"` | I used a placeholder password | Used the real one |

## What I learned

- **Know what your platform does for you.** Supabase quietly handled identity, roles and the fact that browsers talk to the database directly. Moving to plain Postgres meant rebuilding the first two and rethinking the third.
- **Check which roles bypass RLS.** On Azure, the admin role does. An app connected as the wrong role would make every policy silently useless.
- **Let functions be the only way to change state.** With SELECT-only grants, even a buggy API endpoint can't put an order into an impossible state.
- **Lock in a consistent order** to avoid deadlocks, and **lock before you check** to avoid double-processing.
- **Verify security settings instead of assuming them.** The default-privileges revoke looked right and did nothing. A one-line `has_function_privilege()` query caught it.
