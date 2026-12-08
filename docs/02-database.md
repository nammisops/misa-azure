# Phase 2: Port the database layer

**Goal:** move MISA's order tables, state transition function and RLS policies from Supabase to Azure Database for PostgreSQL – Flexible Server. Along the way, find out which parts were real Postgres features and which were Supabase conveniences.

**Status:** 🚧 In progress (Steps 1–5 done)

## Steps so far

### 1. Postgres client tools

```bash
brew install postgresql@17
psql --version
```

This gives me `psql` (the client) and `pg_dump` (schema export). My local client ended up as v18, which works fine against a v17 server.

### 2. Matched the Postgres version

Supabase reports `PostgreSQL 17.6`, so the Azure server runs **Postgres 17** too, and the same SQL behaves identically.

### 3. Created the Flexible Server

```bash
export PGPASSWORD_ADMIN='***'   # single quotes, so zsh doesn't touch special characters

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

- **Burstable B1ms** is the smallest, cheapest size (1 vCPU, 2 GB RAM)
- `--public-access <my IP>` creates a firewall rule so only my connection can reach it
- This is the first resource in the project that costs money, so **I stop it after every session**:
  `az postgres flexible-server stop -g misa-rg -n misa-db-imman`

### 4. Created the `misa` database and connected

```bash
az postgres flexible-server db create --resource-group misa-rg --server-name misa-db-imman --name misa

psql "host=misa-db-imman.postgres.database.azure.com port=5432 dbname=misa user=misaadmin sslmode=require password=$PGPASSWORD_ADMIN"
```

The connection uses TLS 1.3 (`sslmode=require`). Azure won't accept unencrypted connections.

### 5. Created a separate role for the app

```sql
create role misa_app login;
\password misa_app          -- prompts for the password, so it isn't typed into the command
grant connect on database misa to misa_app;
grant usage on schema public to misa_app;
```

**Why:** `\du` shows that the Azure admin role bypasses RLS:

| Role | Attributes |
|---|---|
| `misaadmin` | Create role, Create DB, **Bypass RLS** |
| `misa_app` | *(none)* |

If the API connected as `misaadmin`, every RLS policy would be silently ignored. The API will connect as `misa_app`, which has no special privileges, so RLS applies fully. Table owners also skip RLS by default, which is another reason the app shouldn't use the account that owns the tables.

This replaces Supabase's built-in `authenticated` role.

## Problems I hit

| Problem | Cause | Fix |
|---|---|---|
| Terminal stuck at `dquote>` | In zsh, `!` inside double quotes triggers history expansion. A space after a line-continuation `\` also breaks the command | Put the password in a variable with **single quotes**. Make sure `\` is the very last character on each line |
| A second, much larger server appeared (`server929131922`, General Purpose D4ds_v5, 128 GiB) | A broken attempt at the create command ran without a working `--name`. The CLI generated a name and used its large default size | Deleted it straight away with `az postgres flexible-server delete`. **Lesson:** after any create command, list what's in the resource group |
| Password showed up in the CLI output | `az postgres flexible-server create` prints the full connection string, password included | Rotated the password. Redact output before sharing or committing it |
| `the following arguments are required: --name/-n` | Current CLI versions use `--name` for the database, not `--database-name` | Used `--name misa` |

## Next

- [ ] Step 6: export the schema from Supabase with `pg_dump --schema-only`
- [ ] Step 7: rewrite Supabase-specific parts (`auth.uid()`, `auth.users`, extensions) into `db/*.sql`
- [ ] Step 8: test RLS, transitions and row locking by hand
