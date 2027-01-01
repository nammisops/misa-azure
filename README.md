# MISA on Azure

[![CI/CD](https://github.com/nammisops/misa-azure/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/nammisops/misa-azure/actions/workflows/ci-cd.yml)

Porting one part of **MISA**, its order state machine, from Supabase to Microsoft Azure. Then putting a containerized Python API in front of it, deploying it with GitHub Actions, and proving that it stays correct under parallel load.

MISA itself is a team project: a merch store for a student organization. This repo is my own port of its order system, trimmed down and adapted for Azure.

The goal is hands-on practice with the stack that comes up in industry cloud roles: Python, Docker, Azure-hosted apps, CI/CD and PostgreSQL. A second goal is understanding which parts of my original app were real Postgres features and which were Supabase conveniences.

## What it shows

- **Business rules live in the database.** Orders move through a state machine (`SUBMITTED → PAID | REJECTED | CANCELLED`) implemented as Postgres functions. The API's database role can only `SELECT` from tables and call those functions, so even a buggy endpoint can't put an order into an impossible state. Row-level security from Supabase is ported to plain Postgres roles. → [Phase 2](docs/02-database.md)
- **Concurrency is proven, not assumed.** Up to 50 simultaneous requests per scenario, with results checked directly in Postgres: stock is never deducted or released twice, never oversold, and every order has exactly one outcome. The tests found a real **deadlock** in the transitions (31 of 50 requests failing), which one `ORDER BY` per loop fixed (0 of 50). A deliberately broken version without row locks shows what they prevent: one order of one shirt took two shirts out of stock. → [Phase 5](docs/05-concurrency.md)
- **A small, honest API.** FastAPI with a psycopg 3 connection pool. Database errors are mapped to HTTP status codes by SQLSTATE, never by message text, and a deadlock is never reported as an outage. → [Phase 3](docs/03-api.md)
- **CI/CD with no stored secrets.** Every pull request runs the end-to-end and concurrency tests against a throwaway Postgres. Merging to `main` builds an image tagged with the commit, pushes it, and deploys it. GitHub logs in to Azure with OIDC, using a managed identity scoped to one registry and one app. → [Phase 4](docs/04-cicd.md)
- **Cost-aware from day one.** A $10/month budget alert, an app that scales to zero, and a database stopped between sessions. → [Phase 1](docs/01-setup.md)

## Architecture

```
GitHub repo ──(Actions + OIDC)──▶ Azure Container Registry
                                        │
                                        ▼
                         Azure Container Apps (FastAPI, scales to zero)
                                        │
                                        ▼
                  Azure Database for PostgreSQL – Flexible Server
                  (order state machine + row locking + ported RLS)
```

## Progress

| Phase | What | Status | Notes |
|---|---|---|---|
| 1 | Azure account, CLI, resource group, budget alert | ✅ Done | [docs/01-setup.md](docs/01-setup.md) |
| 2 | Port the database layer to Azure Postgres | ✅ Done | [docs/02-database.md](docs/02-database.md) |
| 3 | Containerized FastAPI service | ✅ Done | [docs/03-api.md](docs/03-api.md) |
| 4 | CI/CD with GitHub Actions + OIDC | ✅ Done | [docs/04-cicd.md](docs/04-cicd.md) |
| 5 | Concurrency proof: parallel requests, row locks, a deadlock found and fixed | ✅ Done | [docs/05-concurrency.md](docs/05-concurrency.md) |

Each phase doc has the real commands and their output, the problems I hit, and what I learned.

## Repository layout

```
app/                 FastAPI service: endpoints, connection pool, error mapping
db/                  migrations 001–005 and the dev seed, run in order
db/demo/             no_row_lock.sql: a deliberately broken version, local only
tests/test_api.py           20 end-to-end HTTP tests
tests/test_concurrency.py   parallel scenarios A–D, checked in Postgres
compose.yaml         the API plus a local Postgres 17 set up like Azure
docker/initdb/       creates the roles and runs the migrations for compose
.github/workflows/   CI/CD: test on every PR, deploy on merge to main
docs/                one write-up per phase
```

## Run it locally

Needs Docker and Python 3.12.

```bash
docker compose up --build -d --wait           # API on localhost:8000 + a local Postgres set up like Azure
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest                                        # 26 tests: 20 end-to-end + 6 concurrency
pytest tests/test_concurrency.py -v -s        # the concurrency scenarios, with their numbers
docker compose down -v                        # stop and delete the local data
```

The same tests run on every pull request in GitHub Actions, and merging to `main` deploys to Azure: see [docs/04-cicd.md](docs/04-cicd.md). Both test files can also run against the deployed app (`BASE_URL=...`): see [docs/05-concurrency.md](docs/05-concurrency.md).

`main` is protected by a ruleset ([.github/rulesets/protect-main.json](.github/rulesets/protect-main.json)): changes go in only through a pull request whose tests pass, squash merge only, no force pushes or branch deletion.

Interactive API docs: http://localhost:8000/docs. Read more about the endpoints, the identity header and the error codes in [docs/03-api.md](docs/03-api.md).

## Known limitations

These are deliberate trade-offs for a practice project, each explained in its phase doc:

- **No real authentication.** Callers say who they are with an `X-User-Id` header. To make that safe, the app only accepts traffic from my IP address. → [Phase 3](docs/03-api.md)
- **The database firewall allows all Azure services** (`0.0.0.0`), because the Container Apps environment shares about 170 outgoing IPs. Private networking would remove that rule, at extra cost. → [Phase 3](docs/03-api.md)
- **The deploy identity has Contributor on the app**, not a custom role with only the update action. → [Phase 4](docs/04-cicd.md)
- **Abandoned orders hold their stock forever.** The schema has a `stale_after` column, but nothing expires stale orders yet. → [Phase 5](docs/05-concurrency.md)
- **One replica, and a pool of 10 connections.** The concurrency tests prove correctness at that scale, not throughput. → [Phase 5](docs/05-concurrency.md)

## Tech

- **Cloud:** Microsoft Azure (Azure for Students subscription, region `eastasia`)
- **Database:** Azure Database for PostgreSQL – Flexible Server (Postgres 17)
- **API:** Python 3.12, FastAPI, psycopg 3 with a connection pool
- **Containers:** Docker, Azure Container Registry, Azure Container Apps
- **CI/CD:** GitHub Actions, OIDC federation to Azure
- **Tests:** pytest, httpx (sync for end-to-end, async for the concurrency races)

## Cost guardrails

- Monthly budget alert at $10 (emails at 50% / 80% / 100%)
- Everything lives in one resource group (`misa-rg`), so teardown is a single command
- Container Apps set to scale to zero; Postgres stopped between sessions
