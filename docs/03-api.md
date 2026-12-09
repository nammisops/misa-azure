# Phase 3: Containerized FastAPI service

**Goal:** put a small Python API in front of the Phase 2 database, run it in Docker, and deploy it to Azure Container Apps.

**Status:** ✅ Done

**Result:** three endpoints, connected as `misa_app` through a connection pool, with database errors mapped to HTTP status codes. The same 20 end-to-end tests pass in three setups: Docker Compose with a local Postgres, the API on my Mac against Azure Postgres, and the deployed container app.

> **Identity is a stand-in.** There is no real authentication yet. Callers say who they are with an `X-User-Id` header, and the API believes them. The seed admin's id is in this public repo, so anyone who can reach the API can act as admin. That's why the deployed app only accepts requests from my IP (step 9). Real authentication (for example Microsoft Entra ID tokens) is future work.

## The API

| Method | Path | Who | What |
|---|---|---|---|
| `POST` | `/orders` | Anyone | Checkout. Calls `create_order()`. Returns `201` with the order id and number |
| `POST` | `/orders/{id}/transitions` | ADMIN, MERCH_OFFICER | `{"action": "confirm" \| "reject" \| "cancel" \| "set_fulfillment", ...}`. Returns the updated order |
| `GET` | `/orders/{id}` | Staff (incl. VIEWER) | The order, its items and its audit trail |
| `GET` | `/healthz` | Anyone | Liveness only. Doesn't touch the database |

FastAPI generates interactive docs at `/docs`.

```bash
curl -X POST localhost:8000/orders -H 'content-type: application/json' -d '{
  "customer_name": "Juan", "customer_email": "juan@example.com",
  "contact_no": "09170000000", "proof_ref": "GCASH-123",
  "items": [{"variant_id": "00000000-0000-0000-0000-0000000000c1", "quantity": 1}]}'

curl -X POST localhost:8000/orders/<order_id>/transitions \
  -H 'X-User-Id: 00000000-0000-0000-0000-00000000a002' \
  -H 'content-type: application/json' -d '{"action": "confirm"}'
```

### Error mapping

| Cause | SQLSTATE | HTTP |
|---|---|---|
| Not ADMIN / MERCH_OFFICER | `42501` | 403 |
| Order not found | `P0002` | 404 |
| Invalid transition, out of stock, inactive product | `55000` | 409 |
| Bad input: empty cart, missing reason, bad quantity, unknown variant | `22023` | 400 |
| No `X-User-Id` on a transition | (checked by the API) | 401 |
| Malformed request (bad uuid, unknown action) | (checked by FastAPI) | 422 |
| Database unreachable, or no free connection within 10 s | (connection error) | 503 |
| Transaction rolled back by a deadlock or serialization conflict (added in Phase 5) | `40P01`, `40001` | 503 + `Retry-After: 1` |

The last two rows share a status code, but the log and the body tell them apart. An outage logs `database unavailable`. A conflict logs a warning with its SQLSTATE and returns `"sqlstate"` in the body. A conflict is safe to retry: Postgres rolled the whole transaction back. In Phase 5 a deadlock first showed up as "database unavailable", because psycopg counts it as an `OperationalError`. See [05-concurrency.md](05-concurrency.md).

`GET /orders/{id}` returns **404, not 403**, when a non-staff caller asks for an order. RLS hides the row, so the API can't tell "doesn't exist" from "not allowed to see it", and a 404 for both doesn't reveal which order ids exist.

## Steps

### 1. Housekeeping

- Added a `.gitignore` **before** any secret existed (`.env`, `.env.*` except `.env.example`, `.venv/`, `__pycache__/`, `.DS_Store`). `.DS_Store` had been committed, so I also ran `git rm --cached .DS_Store`: `.gitignore` only affects files git isn't tracking yet.
- Started Docker through OrbStack and made a Python 3.12 virtual environment.

### 2. Gave each database error its own code

Every error the state machine raised came back as `P0001`, PL/pgSQL's catch-all code, except "Not authorised" (`42501`). The API could only have told them apart by matching message text. [`db/004_error_codes.sql`](../db/004_error_codes.sql) re-creates the five functions with `using errcode = ...` on each of the 18 `raise` statements.

- A **new migration** instead of editing 002: 002 had already run on Azure, and a fresh database gets the same result by running 001 → 004 in order.
- `create or replace function` keeps each function's owner and grants. I checked that with `has_function_privilege()`, as in Phase 2.
- I used condition names (`no_data_found`) instead of raw codes (`P0002`). They're easier to read and match the psycopg exception classes the API catches (`NoDataFound`).

Before and after, as `misa_app` on Azure (`psql "$APP_DB" -v VERBOSITY=verbose`):

```
-- before
ERROR:  P0001: Order befdbda3-... not found
-- after
ERROR:  P0002: Order 08e48604-... not found
ERROR:  55000: Only orders awaiting review can be cancelled (this one is PAID)
ERROR:  22023: Cart is empty
ERROR:  42501: Not authorised
```

### 3. Project skeleton and settings

[`app/config.py`](../app/config.py) reads settings from environment variables with `pydantic-settings`; `.env` is only a local convenience.

- **Separate `DB_*` fields instead of one URL.** A password in a URL has to be percent-encoded if it contains `@`, `:`, `/` or `#`. Separate fields also fit Azure, where only the password needs to be a secret.
- **`SecretStr`** prints the password as `**********`, so it can't leak into logs by accident.
- **Fail fast.** Without `DB_HOST` or `DB_PASSWORD` the app refuses to start and names what's missing.
- Dependency versions are pinned in `requirements.txt`, so my laptop, the image and Azure all run the same code.

### 4. Database layer

[`app/db.py`](../app/db.py):

- **One connection pool** (`psycopg_pool`, at most 10 connections). In Phase 2's race test, B1ms (about 50 connection slots) turned connections away. The pool caps this app's share and reuses connections instead of paying for a TLS handshake on every request. It checks each connection before lending it out, because Azure drops idle ones.
- **One transaction per request:** borrow a connection, `BEGIN`, set the identity, call the function, `COMMIT` (or `ROLLBACK` on error), give the connection back.
- **Identity with `set_config('app.user_id', %s, true)` instead of `SET LOCAL`.** `SET` can't take a query parameter, and pasting the id into the SQL string invites injection. `set_config(..., true)` does exactly the same thing ("local to this transaction") and takes parameters. Because it ends with the transaction, the next request on the same pooled connection can't inherit the identity. I tested this with 20 alternating admin/anonymous requests: 200, 404, 200, 404, …
- **The pool opens without waiting** (`open(wait=False)`). When the database is stopped, the API still starts and answers `503`, instead of crashing over and over.

### 5. Endpoints and error mapping

[`app/main.py`](../app/main.py), [`app/models.py`](../app/models.py), [`app/errors.py`](../app/errors.py). The endpoints stay thin: the database functions keep all the business rules (stock, valid moves, roles, audit trail), and the API translates between HTTP and SQL. One exception handler maps `psycopg` errors to status codes by **class** (that is, by SQLSTATE), never by message.

### 6. Docker and Compose

- [`Dockerfile`](../Dockerfile): `python:3.12-slim` (same Python as my venv), installs the dependencies before copying the code so code changes don't reinstall packages, and runs as a non-root user.
- [`.dockerignore`](../.dockerignore) keeps `.env` out of the image. Without it, `COPY` could bake the real password into an image pushed to a registry.
- [`compose.yaml`](../compose.yaml) runs the API plus a local Postgres 17 set up like Azure. [`docker/initdb/01_misa.sh`](../docker/initdb/01_misa.sh) creates `misaadmin` (`BYPASSRLS`, owns everything) and `misa_app`, then loads 001–004 and the seed data. Local development costs nothing and doesn't need the Azure server running.

```bash
docker compose up --build -d
docker compose down          # keeps the data
docker compose down -v       # deletes it; the migrations run again next time
```

### 7. Tests

[`tests/test_api.py`](../tests/test_api.py) has 20 end-to-end tests over real HTTP: RLS visibility, roles, every transition, idempotency, the double-release fix, and each error mapping. `BASE_URL` picks the target:

```bash
pip install -r requirements-dev.txt
pytest                                                    # docker compose (localhost:8000)
BASE_URL=https://<app>.azurecontainerapps.io pytest       # the deployed app
```

Each test cancels the orders it placed. A run permanently uses up one SHIRT-M (the confirmed order), so the dev stock lasts.

### 8. Container registry and image

```bash
az acr create -g misa-rg -n misaacrimman -l eastasia --sku Basic
docker buildx build --platform linux/amd64 -t misaacrimman.azurecr.io/misa-api:phase3-1 --load .
az acr login -n misaacrimman
docker push misaacrimman.azurecr.io/misa-api:phase3-1
```

My Mac is Apple Silicon (arm64), and Container Apps runs amd64. A plain `docker build` produces an image that dies with `exec format error`. `--platform linux/amd64` builds the right one; OrbStack emulates amd64 to do it. The registry's admin user stays off, so there's no registry password to leak.

### 9. Container Apps

```bash
az containerapp env create -g misa-rg -n misa-env -l eastasia \
  --environment-mode WorkloadProfiles --logs-destination none

az containerapp create -g misa-rg -n misa-api --environment misa-env \
  --workload-profile-name Consumption \
  --image misaacrimman.azurecr.io/misa-api:phase3-1 \
  --registry-server misaacrimman.azurecr.io --registry-identity system \
  --ingress external --target-port 8000 \
  --min-replicas 0 --max-replicas 1 --cpu 0.25 --memory 0.5Gi \
  --secrets "db-password=$PW" \
  --env-vars DB_HOST=misa-db-imman.postgres.database.azure.com DB_NAME=misa \
             DB_USER=misa_app DB_SSLMODE=require DB_PASSWORD=secretref:db-password

az containerapp ingress access-restriction set -g misa-rg -n misa-api \
  --rule-name my-ip --ip-address "$(curl -s https://api.ipify.org)/32" --action Allow

az postgres flexible-server firewall-rule create -g misa-rg --server-name misa-db-imman \
  --name AllowAllAzureServices --start-ip-address 0.0.0.0 --end-ip-address 0.0.0.0
```

What each piece does:

- **Scale to zero** (`--min-replicas 0`): no traffic, no running container. The first request after a quiet spell waits a few seconds while a container starts.
- **Managed identity for the registry** (`--registry-identity system`): Azure gives the app an identity and the `AcrPull` role, so no registry password exists anywhere.
- **The database password is a Container Apps secret.** The app sees it as `DB_PASSWORD` through `secretref:`. It isn't in the image, the repo or the command history (I read it from `.env` into a shell variable).
- **No Log Analytics** (`--logs-destination none`) avoids an ingestion bill. Live logs still work: `az containerapp logs show -g misa-rg -n misa-api --follow`.
- **Ingress only from my IP**, because the identity header means anyone else could act as admin. When my home IP changes, run the `access-restriction set` command again.
- **Database firewall: a trade-off.** I wanted to allow only the app's outgoing IPs, but a consumption environment has no fixed outgoing IP: Azure listed **170** addresses, the pool shared by every customer in the region. That's more than a firewall can list, and no narrower than Azure's built-in "allow Azure services" rule (`0.0.0.0`), so I used that. It means any Azure-hosted machine can reach port 5432. What still protects the database: a strong password, required TLS, and `misa_app` can only read and call five functions. The proper fix is private networking (a VNet-integrated environment plus a private endpoint on Postgres), at about $8/month more.

### 10. Results

| Where the API ran | Database | Tests |
|---|---|---|
| Docker Compose on my Mac | Local Postgres 17 | ✅ 20/20 (0.3 s) |
| `uvicorn` on my Mac | Azure Postgres | ✅ 20/20 (9.4 s: every query crosses to East Asia) |
| Azure Container Apps | Azure Postgres | ✅ 20/20 (2.4 s: same region) |

Also checked: with the database stopped, order requests return `503` after the 10-second pool timeout, `/healthz` stays `200`, and the API recovers by itself when the database comes back.

## Day-to-day

```bash
# Start / stop the database (stop it after every session)
az postgres flexible-server start -g misa-rg -n misa-db-imman
az postgres flexible-server stop  -g misa-rg -n misa-db-imman

# Ship a new version by hand (since Phase 4, merging to main does this: docs/04-cicd.md)
docker buildx build --platform linux/amd64 -t misaacrimman.azurecr.io/misa-api:<tag> --load .
docker push misaacrimman.azurecr.io/misa-api:<tag>
az containerapp update -g misa-rg -n misa-api --image misaacrimman.azurecr.io/misa-api:<tag>
```

## Cost

| Resource | Cost |
|---|---|
| Container Registry, Basic | about $5/month, billed daily even when idle |
| Container Apps, consumption, scale to zero | inside the monthly free grant at this usage |
| Postgres B1ms | billed only while running |

## Problems I hit

| Problem | Cause | Fix |
|---|---|---|
| `unrecognized value "verbosesetapp.user_id=..." for "VERBOSITY"` | A pasted block arrived as one line, and psql's `\set` reads to the end of the line and glues its arguments together. It swallowed the SQL after it | Set it from the shell instead: `psql "$APP_DB" -v VERBOSITY=verbose`. Paste only plain SQL |
| Prompt stuck at `misa->`, nothing happening | I typed shell commands (`sed`, `grep`) into psql. `misa->` means psql is waiting for the rest of a SQL statement | `\r` clears the buffer, `\q` quits. `%` is zsh, `misa=>` is psql |
| `password authentication failed` (again) | I pasted the placeholder password. Also, zsh expands `$PGPASSWORD_APP` when `export APP_DB=...` runs, so fixing the password alone didn't fix the connection string | Type passwords at a hidden prompt (`read -rs 'VAR?prompt: '`), then export the connection strings again |
| `connection to server on socket "/tmp/.s.PGSQL.5432" failed` | I ran psql in a different terminal, where `$ADMIN_DB` didn't exist. Empty settings make psql look for a Postgres on my own Mac | Environment variables live only in the shell that exported them |
| Admin password not accepted | I didn't have the current one after rotating it in Phase 2 | `az postgres flexible-server update --admin-password ...` resets it through my Azure login. Saved it in a password manager |
| `__pycache__` ended up in the image | `.dockerignore` patterns without `**/` only match at the top level | `**/__pycache__`, `**/*.pyc` |
| Tests failed with "Not enough stock" on the third run | Every SUBMITTED order holds its stock until staff act, and the tests never cleaned up | Each test cancels its own orders |
| `ExpressRegistrySystemIdentityNotSupported` | This CLI version created the environment in the preview "Express" mode by default | Deleted it and recreated it with `--environment-mode WorkloadProfiles` |
| 170 outgoing IPs, too many for the database firewall | Consumption environments share a regional pool of outgoing addresses | The "allow Azure services" rule, documented above as a trade-off |
| `unrecognized arguments: --rule-name` | The Postgres firewall command uses `--server-name` for the server and `--name` for the rule | Checked `--help` |

## What I learned

- **Map errors by code, not by message.** Giving each failure its own SQLSTATE made the API's error handling a lookup table, and messages can now change freely.
- **`SET` can't take parameters, `set_config()` can.** Same effect, no string building, no injection risk.
- **A connection pool is also a limit.** It protects a small database from the app as much as it speeds the app up.
- **Health checks should only check the process.** A check that touches the database would get a healthy container restarted every time I stop the database.
- **Secrets have many ways out:** git (`.gitignore`), the image (`.dockerignore`), logs (`SecretStr`), shell history (`read -rs`), CLI output (`--query`). Each needed its own guard.
- **Platform defaults change.** The CLI picked a preview environment mode without asking. Reading the error and inspecting the resource (`environmentMode: Express`) found it quickly.
- **Network isolation costs money.** Locking the database to one app needs private networking. On a student budget, I accepted a documented trade-off instead of pretending the firewall does more than it does.
