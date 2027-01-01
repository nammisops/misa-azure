# Phase 1: Azure setup

**Goal:** get a working Azure environment with cost guardrails in place *before* creating anything that costs money.

**Cost so far:** $0. Resource groups and budgets are free.

## What I did

### 1. Azure for Students subscription

I signed up with my school email. This gives $100 of credit for 12 months, with no credit card. If the credit runs out, Azure disables resources instead of billing me.

### 2. Azure CLI

I installed it with Homebrew and logged in:

```bash
brew install azure-cli
az login
az account show -o table
```

### 3. Found my allowed regions

Azure for Students subscriptions have a locked system policy (`sys.regionrestriction`, shown as *Allowed resource deployment regions*) that limits deployments to a handful of regions. Deploying anywhere else fails with `RequestDisallowedByAzure`.

To find them: **Portal → Policy → Assignments → Allowed resource deployment regions → Parameters**.

My allowed regions: `indonesiacentral`, `malaysiawest`, `japaneast`, `koreacentral`, `eastasia`.

**I chose `eastasia` (Hong Kong).** It's the closest to Manila, and it's an established region that has every service this project needs (Container Apps, Container Registry, Postgres Flexible Server). Newer regions sometimes don't. My fallback is `japaneast`.

### 4. Registered resource providers

New subscriptions may need services registered before first use:

```bash
az provider register --namespace Microsoft.App
az provider register --namespace Microsoft.ContainerRegistry
az provider register --namespace Microsoft.DBforPostgreSQL
az provider register --namespace Microsoft.OperationalInsights
```

### 5. Resource group

```bash
az group create --name misa-rg --location eastasia
```

Every resource in this project goes in `misa-rg`. When I'm done, `az group delete --name misa-rg` removes everything at once.

### 6. Budget alert

I set this up in **Cost Management → Budgets**: `misa-budget`, $10/month, with email alerts at 50%, 80% and 100% of actual cost.

A budget **only warns**; it doesn't stop spending. Cost data can also lag by several hours, so it's an early warning, not a hard limit.

**Where the budget lives (checked after Phase 5):** `misa-budget` is scoped to the **billing account** (a Microsoft Customer Agreement), not to the subscription or to `misa-rg`, so it covers every charge on that billing account. That's why `az consumption budget list`, which looks at the subscription, returns `[]`. The budget only shows up when you ask the billing account:

```bash
az billing account list --query "[].name" -o tsv
az rest --method get --url "https://management.azure.com/providers/Microsoft.Billing/billingAccounts/<name>/providers/Microsoft.Consumption/budgets?api-version=2023-05-01" \
  --query "value[].{name:name, amount:properties.amount, grain:properties.timeGrain}"
```

## Problems I hit

| Problem | Cause | Fix |
|---|---|---|
| Opened "Assign policy" instead of the existing policy | The "Assign policy" button creates a *new* assignment | Use **Assignments** in the left menu |
| `The policy assignment id 'sys.regionrestriction' is invalid... must not start with 'sys.'` | System policies are read-only. Clicking *Edit assignment* triggers this | Only read the parameters, don't edit |
| macOS popup: *"_yaml.cpython-314-darwin.so can't be opened because it was not downloaded from the App Store"* | Gatekeeper quarantines files Homebrew downloads, and my Mac only allows App Store apps | Removed the quarantine flag from just the Azure CLI folder: `xattr -dr com.apple.quarantine "$(brew --caskroom)/azure-cli"`. I didn't disable Gatekeeper system-wide |

## What I learned

- **Set up cost controls before deploying anything.** A resource group makes teardown a single command, and a budget alert catches forgotten resources.
- **Subscriptions can come with governance policies** you don't control, like region restrictions. Check them first, or deployments fail later in confusing ways.
- **Fix security warnings narrowly.** Removing quarantine from one trusted folder is better than turning off a system-wide protection.
