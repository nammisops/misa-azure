# MISA on Azure

[![CI/CD](https://github.com/nammisops/misa-azure/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/nammisops/misa-azure/actions/workflows/ci-cd.yml)

Porting one part of **MISA**, its order state machine, from Supabase to Microsoft Azure. Then putting a containerized Python API in front of it and deploying it with GitHub Actions.

MISA itself is a team project. This repo is my own port of its order system, trimmed down and adapted for Azure.

The goal is hands-on practice with the stack that comes up in industry cloud roles: Python, Docker, Azure-hosted apps, CI/CD and PostgreSQL. A second goal is understanding which parts of my original app were real Postgres features and which were Supabase conveniences.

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
| 5 | Concurrency proof (50 parallel transitions) | ⏳ Next | |

## Run it locally

```bash
docker compose up --build -d                  # API on localhost:8000 + a local Postgres set up like Azure
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest                                        # 20 end-to-end tests
```

The same tests run on every pull request in GitHub Actions, and merging to `main` deploys to Azure: see [docs/04-cicd.md](docs/04-cicd.md).

Interactive API docs: http://localhost:8000/docs. Identity is a stand-in `X-User-Id` header for now, not real authentication: see [docs/03-api.md](docs/03-api.md).

## Tech

- **Cloud:** Microsoft Azure (Azure for Students subscription, region `eastasia`)
- **Database:** Azure Database for PostgreSQL – Flexible Server
- **API:** Python, FastAPI
- **Containers:** Docker, Azure Container Registry, Azure Container Apps
- **CI/CD:** GitHub Actions, OIDC federation to Azure

## Cost guardrails

- Monthly budget alert at $10 (emails at 50% / 80% / 100%)
- Everything lives in one resource group (`misa-rg`), so teardown is a single command
- Container Apps set to scale to zero; Postgres stopped between sessions
