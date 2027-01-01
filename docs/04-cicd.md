# Phase 4: CI/CD with GitHub Actions + OIDC

**Goal:** every pull request runs the end-to-end tests, and every push to `main` that passes them is deployed to Azure Container Apps, without storing any Azure password or key in GitHub.

**Status:** ✅ Done

**Result:** one workflow, [`.github/workflows/ci-cd.yml`](../.github/workflows/ci-cd.yml), with two jobs:

| Job | Runs on | What it does |
|---|---|---|
| `test` | every pull request and every push to `main` | Builds the API image, starts it with a throwaway Postgres via `docker compose`, waits for `/healthz`, runs the 20 end-to-end tests |
| `deploy` | push to `main` (or a manual run on `main`), only after `test` passes | Logs in to Azure with OIDC, pushes `misa-api:<commit sha>` to ACR, runs `az containerapp update`, waits until the new revision is ready and healthy |

```
pull request ──▶ test
push to main ──▶ test ──▶ deploy ──OIDC──▶ Azure
                                   ├─ docker push   → misaacrimman.azurecr.io/misa-api:<sha>
                                   └─ containerapp update → new revision of misa-api
```

Docs-only pushes to `main` (`docs/**`, `*.md`) skip the workflow: they don't need a new image.

## How OIDC login works

The old way is a "service principal secret": create a password for a robot account and paste it into GitHub secrets. It works, but it's a long-lived credential that can leak through logs or a malicious workflow, and it expires and needs rotating.

OIDC replaces it with trust between two identity systems:

1. The deploy job has `permissions: id-token: write`, so it can ask GitHub for a short-lived **OIDC token**. GitHub signs it, and it says *which repo, which branch, which workflow* is asking.
2. `azure/login` sends that token to Microsoft Entra ID.
3. Entra checks it against the **federated credential** on my managed identity `misa-gh-deployer`: right issuer (`https://token.actions.githubusercontent.com`), right audience (`api://AzureADTokenExchange`), right **subject** (this repo's `main` branch). If all match, it returns an Azure access token that's valid for about an hour.

Nothing reusable is stored anywhere. The three values in GitHub (`AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`) are **repository variables, not secrets**: they say *who* to log in as, but without a token signed by GitHub for this exact repo and branch they can't log in to anything.

The repo is public, so the subject matters. A pull request, including one from somebody's fork, gets a different subject (`...:pull_request`) and can't log in. That's also why only the `test` job runs on pull requests.

## Steps

### 1. An identity for GitHub

```bash
az identity create -g misa-rg -n misa-gh-deployer -l eastasia
```

A **user-assigned managed identity**, not an app registration. Both can have federated credentials, but a managed identity is just a resource in `misa-rg`: no client secret can ever be created for it, and deleting the resource group deletes it.

### 2. The federated credential

```bash
gh api repos/nammisops/misa-azure/actions/oidc/customization/sub
# {"use_default":true,"use_immutable_subject":true,
#  "sub_claim_prefix":"repo:nammisops@197096144/misa-azure@1488591334"}

az identity federated-credential create -g misa-rg --identity-name misa-gh-deployer \
  -n github-main \
  --issuer https://token.actions.githubusercontent.com \
  --subject 'repo:nammisops@197096144/misa-azure@1488591334:ref:refs/heads/main' \
  --audiences api://AzureADTokenExchange
```

The subject has to match GitHub's token **exactly**. Most tutorials show `repo:<owner>/<repo>:ref:refs/heads/main`, but this repository uses GitHub's newer *immutable* subject format, which adds the numeric owner and repo IDs. The `gh api` call above shows the real prefix. The IDs mean that if someone later takes over the name `nammisops/misa-azure` (after a rename or deletion), their tokens still won't match.

### 3. Least-privilege roles

```bash
PRINCIPAL_ID=$(az identity show -g misa-rg -n misa-gh-deployer --query principalId -o tsv)

az role assignment create --assignee-object-id "$PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role AcrPush --scope "$(az acr show -n misaacrimman --query id -o tsv)"

az role assignment create --assignee-object-id "$PRINCIPAL_ID" --assignee-principal-type ServicePrincipal \
  --role Contributor --scope "$(az containerapp show -g misa-rg -n misa-api --query id -o tsv)"
```

| Role | Scope | Why |
|---|---|---|
| `AcrPush` | the registry | push the new image (includes pull) |
| `Contributor` | the `misa-api` container app only | create a new revision |

The identity can't see the database, the resource group or anything else in the subscription. **Trade-off:** Contributor on the app can also change its ingress rules and secrets. A custom role with only the update action would be tighter; Contributor scoped to one resource is a common middle ground.

`--assignee-principal-type ServicePrincipal` skips a directory lookup that can fail for a minute after an identity is created ("principal does not exist").

### 4. GitHub variables

```bash
gh variable set AZURE_CLIENT_ID       --body "$(az identity show -g misa-rg -n misa-gh-deployer --query clientId -o tsv)"
gh variable set AZURE_TENANT_ID       --body "$(az account show --query tenantId -o tsv)"
gh variable set AZURE_SUBSCRIPTION_ID --body "$(az account show --query id -o tsv)"
```

### 5. The workflow

Decisions in [`ci-cd.yml`](../.github/workflows/ci-cd.yml):

- **Tests run against the same `compose.yaml` I use locally.** The runner builds the API image and starts Postgres 17 with the migrations and seed data. It never touches the Azure database, so CI works while `misa-db-imman` is stopped, and the tests' throwaway orders never land in Azure.
- **`docker compose up --wait`, then poll `/healthz`.** `--wait` only knows the container is running, not that uvicorn is listening.
- **Image tag = commit SHA.** Every revision traces back to the exact commit it was built from. No more hand-picked tags like `phase3-1`.
- **No `--platform`.** GitHub's `ubuntu-latest` runners are amd64, the same as Container Apps, so a plain `docker build` is right. (On my arm64 Mac it isn't: see Phase 3.)
- **Deploys never overlap and are never cancelled halfway** (`concurrency: deploy-production`, `cancel-in-progress: false`). Test runs on a PR *are* cancelled by a newer push, but never on `main`, where a cancelled test job would also skip the deploy.
- **Post-deploy check without calling the app.** Ingress only accepts my IP, so the runner can't reach `/healthz`. Instead the job asks Azure whether the latest revision runs this commit's image, is provisioned, and is `Healthy`, and fails if it's `Failed`/`Unhealthy` or not ready within 5 minutes. A container that crashes on start fails the deploy.
- **Workflow permissions are `contents: read` by default.** Only the deploy job gets `id-token: write`.

### 6. Results

| Run | Trigger | Test job | Deploy job |
|---|---|---|---|
| PR #1 | pull request | ✅ 20/20 tests in 0.21 s | skipped (pull requests never deploy) |
| merge of PR #1 | push to `main` | ✅ 20/20, job took 36 s | ✅ 1 min 28 s: OIDC login, push, rollout |

The first deploy created revision `misa-api--0000002`, running an image tagged with that merge's commit SHA. (I later combined the Phase 4 commits into one, so that SHA is no longer in `main`'s history; the app now runs the image tagged with the combined commit.) The check step had to wait: for the first ~20 s the new revision reported `health=None` and the old one was still the "ready" one, then it switched. Without that loop the job would have finished green before Azure knew whether the container started.

Then, from my Mac (the only IP the app accepts), against the deployed app with the database started: `/healthz` → `200`, and the 20 end-to-end tests pass in 2.1 s. The database was stopped again afterwards.

### 7. Rollback drill and branch protection (after Phase 5)

I tested a rollback with the same command as in Day-to-day below (`az containerapp update --image misaacrimman.azurecr.io/misa-api:<sha>`):

| Step | Revision | Image | Result |
|---|---|---|---|
| Before | `misa-api--0000006` | `76e2b30` | Healthy, 100% of traffic |
| Roll back | `misa-api--0000007` | `44c1602` | command returned in 17 s, old revision fully replaced after 66 s, Healthy, `/healthz` 200 |
| Roll forward | `misa-api--0000008` | `76e2b30` | 17 s / 71 s, Healthy, `/healthz` 200 |

The database stayed stopped: `/healthz` doesn't touch it. A rollback like this is a manual change outside CI, so I rolled forward straight away. The app should always run the image of `main`'s latest commit.

`main` is now protected by a repository ruleset, `protect-main` ([`.github/rulesets/protect-main.json`](../.github/rulesets/protect-main.json), created with `gh api repos/nammisops/misa-azure/rulesets --method POST --input <file>`). Changes only go in through a pull request, the `Test (compose + pytest)` check must pass, merges are squash only, and force pushes and deleting `main` are blocked, with no bypass. A direct push to `main` is rejected:

```
remote: error: GH013: Repository rule violations found for refs/heads/main.
remote: - Changes must be made through a pull request.
remote: - Required status check "Test (compose + pytest)" is expected.
```

PR #4 couldn't be merged until its check had passed. "Never a red or cancelled run on `main`" (see Problems I hit) is now enforced, not just a habit. The cost: rewriting `main`'s history, as I did in this phase, now means disabling the ruleset first.

## Day-to-day

```bash
# Ship a change: open a PR, let the tests pass, merge. That's the deploy.
gh pr create --fill
gh pr checks --watch
gh pr merge --squash --delete-branch

# Redeploy main without a code change
gh workflow run ci-cd.yml --ref main

# Which commit is running?
az containerapp show -g misa-rg -n misa-api --query "properties.template.containers[0].image" -o tsv

# Roll back: point the app at an earlier commit's image
az containerapp update -g misa-rg -n misa-api --image misaacrimman.azurecr.io/misa-api:<older sha>
```

## Cost

Nothing new to pay for. GitHub Actions is free for public repositories, and the managed identity, federated credential and role assignments cost nothing. Each deploy adds a tag to the registry, but the registry stores layers only once: the Python base and the installed packages are shared by every tag, so a code-only deploy adds just the small layer with `app/`. The Basic tier includes 10 GB, so pruning old tags is occasional housekeeping, not a cost issue:

```bash
az acr repository show-tags -n misaacrimman --repository misa-api --orderby time_asc -o tsv
az acr repository delete -n misaacrimman --image misa-api:<old tag> --yes
```

## Problems I hit

| Problem | Cause | Fix |
|---|---|---|
| The federated credential subject from tutorials would never have matched | This repo uses GitHub's immutable OIDC subject, `repo:<owner>@<owner id>/<repo>@<repo id>:...` | Read the real prefix with `gh api repos/<owner>/<repo>/actions/oidc/customization/sub` and used it |
| Commit on `main` got a red ✗: test job "cancelled after 18s", deploy skipped | I started a manual run (`gh workflow run`) 16 s after my push. Both runs shared the concurrency group `test-refs/heads/main` with `cancel-in-progress: true`, so the newer run cancelled the older one, and a deploy that `needs: test` skips when its tests don't finish | `cancel-in-progress: ${{ github.event_name == 'pull_request' }}`: superseded runs are cancelled on pull requests only, never on `main`. (The manual run itself passed and deployed, so nothing was broken.) |

## What I learned

- **OIDC replaces a stored secret with a trust rule.** Azure trusts *GitHub's signature plus a specific subject* instead of a password. There's nothing to rotate or leak, and the token is useless outside the run that got it.
- **The subject is the whole security boundary.** In a public repo, it decides whether a fork's pull request can deploy. Check the exact format GitHub sends; don't copy it from a tutorial.
- **Scope roles to resources, not resource groups.** The deploy identity can change one app and push to one registry, nothing else.
- **Tag images with the commit.** It makes "what's running?" and "roll back" one-line answers.
- **CI should test the same thing I test locally.** Reusing `compose.yaml` means a green check means the same as a green run on my Mac.
