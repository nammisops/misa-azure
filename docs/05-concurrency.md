# Phase 5: Concurrency proof

**Goal:** prove that the database's row locks hold up under real parallel load through the API: no stock deducted or released twice, no order with two outcomes, no overselling. First on `docker compose`, then on the deployed app in Azure.

**Status:** ✅ Done

**Result:** [`tests/test_concurrency.py`](../tests/test_concurrency.py) fires up to 50 requests at the same moment and then checks Postgres directly. Four scenarios (A–D) pass on compose and on Azure, and they run in CI on every pull request. Along the way, they found two real bugs:

| Bug | Symptom | Fix |
|---|---|---|
| **Deadlocks between transitions.** Confirm, reject and cancel locked an order's inventory rows in cart order | 31 of 50 transitions and 8 of 20 checkouts failed in scenario D | [`db/005_lock_order.sql`](../db/005_lock_order.sql): lock in `variant_id` order, like `create_order` already did. Now 0 of 50 |
| **Deadlocks reported as an outage** | `503` with "Database unavailable" in the log | [`app/errors.py`](../app/errors.py): `40P01` / `40001` get their own branch: still `503`, plus `Retry-After: 1`, a warning with the SQLSTATE, and nothing about the database being down |

A fifth scenario (E) removes the order row lock on purpose, on compose only, to show what it prevents: an order of one shirt took two shirts out of stock, and one order was **both rejected and confirmed**.

## Why status codes aren't enough

Confirm, reject and cancel are **idempotent**: repeating the action an order already has returns `200` and changes nothing. So 50 simultaneous confirms should give 50 × `200`, and a broken version that deducts stock twice *also* returns `200`. Status codes can't tell the two apart.

So every test also connects to Postgres as `misaadmin` (`ADMIN_DB_URL`) and checks the numbers that matter:

- **inventory:** `on_hand` and `reserved` must move by exactly one order's worth
- **the audit trail (`order_events`):** exactly one payment event per order, matching the action that won

**Bystander orders.** `inventory` has `CHECK (reserved >= 0)`, so a double release that drives `reserved` negative fails loudly anyway. A double release that only eats *another* order's reservation stays positive and slips through. That's exactly how the original MISA's double-release bug did its damage. So scenarios A and B keep a second order holding the same variant throughout, and compare exact numbers.

## The scenarios

| | What happens at once | Passes when |
|---|---|---|
| **A** | 50 identical requests (confirm, reject or cancel; run once for each) on one order | All `200`; stock moved exactly once; exactly one payment event; the bystander is untouched |
| **B** | 10 rounds of 30 requests: confirm, reject and cancel (10 each) on the same order; the order of the requests rotates each round | The database's final status names one winner; all 10 of its requests got `200`, all 20 others `409`; stock moved the way the winner moves it; one event |
| **C** | 50 checkouts for SHIRT-XL (5 in stock): half `[SHIRT-XL]`, half `[CAP, SHIRT-XL]` | Exactly 5 × `201`, 45 × `409` "Not enough stock"; SHIRT-XL ends at reserved = on_hand; CAP reservations grew only by the winning two-item carts; cancelling the winners restores stock |
| **D** | 5 rounds: reject/cancel on 10 orders, half `[SHIRT-M, CAP]` and half `[CAP, SHIRT-M]`, plus 4 new checkouts | All transitions `200`, checkouts `201` or `409`; stock ends where it started; one event per order |
| **E** | A and B again, with the order row lock removed (compose only) | Expected to **fail**. It's the contrast |

Two details make the races real:

- **`asyncio.gather` with `httpx.AsyncClient`** starts every request before waiting for any, so they reach the API within milliseconds of each other. I call it with `asyncio.run()` inside ordinary pytest tests, so no extra plugin is needed.
- **The pool is warmed up first.** The API's pool starts with one connection (`pool_min_size=1`) and only opens more while requests are waiting. A fixture first sends 40 cancels for order ids that don't exist (each a real transaction that ends in `404`), so the pool is at its full 10 before any race.

## What is being measured, and the limits

```
pytest (my Mac) ──50 requests──▶ uvicorn, 1 process, 1 replica
                                   │  FastAPI's thread pool runs the endpoints
                                   ▼
                                 psycopg pool: max 10 connections, 10 s wait
                                   │
                                   ▼
                                 Postgres (B1ms on Azure, ~50 connection slots)
```

- **At most 10 transactions reach Postgres at once.** The other 40 requests wait for a connection (up to 10 s, then `503`). That's still real contention: 10 transactions fighting over one order row or two inventory rows is exactly the case the locks exist for. But it isn't 50-way parallelism inside the database.
- **One replica** (`--max-replicas 1`). With more replicas there would be more pools, and so more concurrent transactions. The locks live in Postgres, so the correctness argument doesn't change, but the numbers would.
- **B1ms allows about 50 connections.** The API uses at most 10, and the test 1 more. Phase 2's direct race test ran out of slots; the pool is why this one doesn't.
- **On Azure, requests travel over the internet** from my Mac, so network jitter spreads them out more than on compose. The races are tighter locally, which is why compose came first. A bug that compose can't trigger is unlikely to show up on Azure, and none did.
- **This is a correctness test, not a load test.** It doesn't measure throughput or latency under sustained traffic.

## Steps

### 1. Scenario D first: hunting a suspected deadlock

Reading [`004_error_codes.sql`](../db/004_error_codes.sql), I noticed that `create_order` locks inventory rows sorted by `variant_id` (the Phase 2 deadlock fix), but the item loops in confirm, reject and cancel had no `ORDER BY`:

```sql
for item in
  select variant_id, quantity from order_items
   where order_id = p_order_id and variant_id is not null   -- cart order
loop
  perform release_variant(item.variant_id, item.quantity);  -- locks that inventory row
end loop;
```

So cancelling order A `[SHIRT-M, CAP]` and order B `[CAP, SHIRT-M]` at the same moment could deadlock:

```
cancel A: locks SHIRT-M ... waits for CAP
cancel B: locks CAP     ... waits for SHIRT-M      → neither can finish
```

Phase 2's race test didn't catch this because it only raced checkouts. Scenario D uses only reject and cancel, which release reservations, so it uses no stock and can run anywhere, any number of times. `confirm_payment` loops over items the same way, so the finding applies to it too.

First run on compose:

```
transitions by status: {503: 31, 200: 19}
checkouts by status:   {503: 8, 201: 10, 409: 2}
stock (on_hand, reserved) before (20, 0), (10, 0)  after (20, 0), (10, 0)
1 failed in 29.36s
```

And `docker compose logs api | grep -i deadlock` showed `database unavailable: deadlock detected`.

The stock numbers were still right. When Postgres detects a deadlock (after `deadlock_timeout`, 1 s by default), it kills one transaction with SQLSTATE `40P01` and rolls it back completely. **The bug cost availability, not correctness.** A staff member's click fails, but no stock is lost. Those 1 s waits are also why the run took 29 s.

### 2. The fix: one lock order everywhere

[`005_lock_order.sql`](../db/005_lock_order.sql) re-creates the three functions from 004 with one added line in each loop:

```sql
     order by variant_id                     -- same lock order as create_order
```

If every transaction that locks several inventory rows locks them in the same global order, a cycle of transactions each waiting on the next can't form. `CREATE OR REPLACE` keeps the owner and grants, and `docker/initdb/01_misa.sh` loads 005 for compose and CI.

```bash
docker compose down -v && docker compose up --build -d --wait   # re-runs the migrations
docker compose exec db psql -U misaadmin -d misa \
  -c "select proname from pg_proc where prosrc like '%order by variant_id%' order by proname"
# cancel_order, confirm_payment, create_order, reject_payment
```

Scenario D after the fix: `{200: 50}` transitions, `{201: 20}` checkouts, in **0.86 s**.

### 3. A deadlock isn't an outage

The deadlocks came back as **503 "Database unavailable"**, not the 500 I expected. In psycopg, `DeadlockDetected` (and `SerializationFailure`) are subclasses of `OperationalError`, the same class as "can't reach the server", and `errors.py` mapped that whole class to "database unavailable". Anyone reading that log would go and check whether Postgres was down.

[`app/errors.py`](../app/errors.py) now checks `RETRYABLE_ERRORS = (DeadlockDetected, SerializationFailure)` **before** the `OperationalError` branch:

- **`503` with `Retry-After: 1`** and `{"detail": "Conflicting update, please retry", "sqlstate": "40P01"}`. Retrying is safe: the transaction was rolled back completely, and the transitions are idempotent.
- **A warning with the SQLSTATE in the log.** After 005 this should never fire, so if it does, it points at a lock-order bug rather than the server.

I deliberately didn't include every `40xxx` code: `40003` (statement completion unknown) means the change may or may not have been committed, so a blind retry isn't safe.

To prove the new branch works, I put the bug back on the running compose database for one run by re-loading 004 (whose loops have no `ORDER BY`):

```
transitions by status: {503: 33, 200: 17}
checkouts by status:   {201: 6, 503: 13, 409: 1}
1 failed in 37.25s

grep -c "rolled back by Postgres"   → 46   (= 33 + 13)
grep -c "database unavailable"      → 0
transaction rolled back by Postgres (sqlstate 40P01): deadlock detected
```

Then I re-loaded 005: `{200: 50}` again, in 0.74 s.

### 4. Scenarios A, B and C

All passed on compose straight away. With D, that's `6 passed`, and `pytest -q` (the 20 API tests plus these) gives `26 passed`, which is what CI runs.

### 5. Azure

```bash
az postgres flexible-server start -g misa-rg -n misa-db-imman
read -rs 'PGPASSWORD?misaadmin password: '    # libpq and psycopg read PGPASSWORD themselves,
export PGPASSWORD                              # so the URL below holds no password
export ADMIN_DB='postgresql://misaadmin@misa-db-imman.postgres.database.azure.com:5432/misa?sslmode=require'

psql "$ADMIN_DB" -v ON_ERROR_STOP=1 --single-transaction -f db/005_lock_order.sql
# CREATE FUNCTION ×3
```

Applying 005 before the API change was deployed is safe: it only adds an `ORDER BY`.

The stock check before the run turned up a surprise: **CAP showed `on_hand 10, reserved 10, free 0`**. Ten orders from the Phase 2 race test (`MISA-1002`…`MISA-1011`, "Racer 1"…"Racer 33") had been sitting in SUBMITTED since the day before, holding every cap. Scenarios C and D would have skipped. I listed them, confirmed they were test data, and cancelled them through the API as admin, so each got a proper `CANCELLED` event and released its stock exactly once:

```bash
for id in $(psql "$ADMIN_DB" -At -c "select id from orders where payment = 'SUBMITTED'"); do
  curl -s -o /dev/null -w '%{http_code}\n' -X POST "$BASE_URL/orders/$id/transitions" \
    -H 'X-User-Id: 00000000-0000-0000-0000-00000000a001' -H 'content-type: application/json' \
    -d '{"action": "cancel", "reason": "Phase 2 race test leftover"}'
done
# 200 ×10   →  CAP 10 / 0 / 10 free, SHIRT-M 996 / 0
```

That's a real-world problem in miniature: **an abandoned order keeps its stock reserved forever.** The caps were physically there but couldn't be sold. The schema has a `stale_after` column for this, but nothing in the port expires stale orders yet.

The list also showed `MISA-1004` (Racer 9) placed before `MISA-1003`. `created_at` defaults to `now()`, which in Postgres is when the *transaction started*, while the order number is taken at insert time. Racer 9's transaction started first but waited on the inventory lock: another small sign that those checkouts really were queuing.

Then the tests:

```bash
export BASE_URL='https://misa-api.salmonsky-5f1ec08a.eastasia.azurecontainerapps.io'
pytest tests/test_api.py -q                                   # 20 passed in 2.37s
ADMIN_DB_URL="$ADMIN_DB" pytest tests/test_concurrency.py -v -s   # run twice
az postgres flexible-server stop -g misa-rg -n misa-db-imman
unset PGPASSWORD ADMIN_DB BASE_URL
```

### 6. Scenario E: what the order row lock prevents

[`db/demo/no_row_lock.sql`](../db/demo/no_row_lock.sql) is 005 minus one thing: the `FOR UPDATE` on the order row in confirm, reject and cancel. It's not a migration. It has two guards: it refuses to run without `-v local_demo=1`, and it refuses any TCP connection (Azure, or even compose via `localhost:5433`), so it only runs from psql inside the compose db container:

```bash
docker compose exec db psql -U misaadmin -d misa -v local_demo=1 -f /migrations/demo/no_row_lock.sql
pytest tests/test_concurrency.py -v -s -k "same_action or mixed"     # A and B: expected to fail
pytest tests/test_concurrency.py -v -s -k "last_units or deadlock"   # C and D: still pass
docker compose exec db psql -U misaadmin -d misa -q -f /migrations/005_lock_order.sql   # undo
```

## Results

### Compose and Azure, with 005

| | Compose | Azure, run 1 | Azure, run 2 |
|---|---|---|---|
| A confirm / reject / cancel | 50 × `200` each, stock moved once | same | same |
| B winners (10 rounds) | all rounds correct | confirm 5, cancel 3, reject 2 | cancel 4, confirm 4, reject 2 |
| C | `201: 5, 409: 45` | `201: 5, 409: 45`; CAP `(10, 2)` while sold out | same |
| D | `200: 50`; checkouts `201: 20` | same | same |
| Whole file | 6 passed (with the 20 API tests: 26 in 2.2 s) | 6 passed in 20.6 s | 6 passed in 19.4 s |

On Azure, the slower runs are mostly setup orders placed one at a time over the internet. In C, CAP at `(10, 2)` shows all-or-nothing checkout at work: the losing two-item carts had reserved a CAP before finding no SHIRT-XL, and every one of those CAPs was given back.

The stock adds up exactly. SHIRT-M `on_hand` went 996 → 990 → 985: in each run, 1 for A's confirm plus one per round that confirm won in B (5, then 4). `reserved` ended at 0 both times, and SHIRT-XL and CAP ended where they started.

### Scenario D: the deadlock

| | Before 005 (run 1) | Before 005 (004 re-loaded) | After 005 |
|---|---|---|---|
| Transitions failed | 31 / 50 | 33 / 50 | **0 / 50** |
| Checkouts failed | 8 / 20 | 13 / 20 | **0 / 20** |
| Run time | 29.4 s | 37.3 s | **0.74–0.86 s** |
| Stock afterwards | correct | correct | correct |
| Log | `database unavailable` (wrong) | `rolled back by Postgres (sqlstate 40P01)` | nothing |

## What would break without row locks (scenario E)

Postgres runs at **READ COMMITTED** by default: each statement sees the data committed before it started. Without `FOR UPDATE` on the order row:

```
T1: select payment → SUBMITTED
T2: select payment → SUBMITTED        (T1 hasn't committed yet)
T1: deduct stock, set PAID, commit
T2: deduct stock again, set PAID again, commit
```

The inventory `UPDATE` does make T2 wait for T1. But when T1 commits, Postgres only re-checks *that UPDATE's own* `WHERE variant_id = ...`, which still matches, so T2 deducts again on top of T1's result. Nothing re-checks the order's status. Only locking the order row makes T2 read the status *after* T1 is done.

What scenario E showed (A and B with `no_row_lock.sql` loaded):

| | Statuses | SHIRT-M (on_hand, reserved) | Should be | Payment events |
|---|---|---|---|---|
| A confirm | 46 × `200`, 4 × `409` | (20, 2) → **(18, 0)** | (19, 1) | `CONFIRMED` ×2 |
| A reject | 44 × `200`, 6 × `409` | (18, 2) → **(18, 0)** | (18, 1) | `REJECTED` ×2 |
| A cancel | 48 × `200`, 2 × `409` | (18, 2) → **(18, 0)** | (18, 1) | `CANCELLED` ×2 |
| B round 0 | reject 1 × `200` **and** confirm 10 × `200` | (18, 2) → **(17, 0)** | (17, 1) | `REJECTED`, `CONFIRMED` |

- **One order of one shirt took two shirts out of stock.** The second unit was the bystander's reservation.
- **The `409`s came from the CHECK constraint** (`23514`). Once the bystander's unit was gone, `reserved` would have gone negative, so the remaining confirms were refused. **The constraint limited the damage to two deductions instead of fifty, but it didn't prevent the bug.** Without the bystander, it would have stopped the second deduction too, and the double effect would never have shown.
- **Reject and cancel released stock twice.** The bystander's order was left in SUBMITTED with no reservation behind it, so the shop could sell "its" shirt to someone else. Its cleanup cancel then failed the same constraint, so the order stays stuck. Nothing visible flags it: the inventory row looks perfectly valid.
- **B is the original MISA double-release bug, recreated on purpose.** One order was rejected *and* confirmed: its stock was released, then deducted, and it ended up PAID. Two staff members each got `200` for opposite decisions.
- **C and D still passed.** `create_order` doesn't use these functions, and D never sends two requests for the same order. That isolates the cause: the order row lock, and nothing else.

After re-loading 005: `26 passed`.

## Runs in CI or stays manual?

| | Where | Why |
|---|---|---|
| A–D | **every pull request and push to `main`** (the workflow's plain `pytest -v` picks the file up) | CI builds a fresh database on every run, so the stock A and B use up doesn't matter; the tests check results, not timing, so a failure means a real bug |
| A–D on Azure | manual, during a session with the database started | it's the real database: A and B use up about 1 + 4 SHIRT-M per run (at most 11), and each test skips itself if stock is short |
| E | manual, compose only | it breaks the database on purpose |

## Day-to-day

```bash
# Compose (BASE_URL unset; ADMIN_DB_URL defaults to the compose database)
docker compose up -d --wait
pytest tests/test_concurrency.py -v -s

# Azure (the database must be started; see step 5 for PGPASSWORD and ADMIN_DB)
BASE_URL='https://misa-api.salmonsky-5f1ec08a.eastasia.azurecontainerapps.io' \
  ADMIN_DB_URL="$ADMIN_DB" pytest tests/test_concurrency.py -v -s

# Any deadlocks or serialization conflicts in the API's log?
docker compose logs api | grep "rolled back by Postgres"

# Orders that are holding stock (look for old ones)
psql "$ADMIN_DB" -c "select order_no, created_at::date, customer_name from orders where payment = 'SUBMITTED' order by created_at"
```

## Cost

Nothing new. The only Azure cost was the database's running time during the test session, and it was stopped afterwards. The dev data lost 11 SHIRT-M across two runs: confirming is a sale, and tests can't undo it.

## Problems I hit

| Problem | Cause | Fix |
|---|---|---|
| 31 of 50 transitions failed in scenario D | The item loops in confirm, reject and cancel locked inventory rows in cart order; opposite carts deadlocked | `005_lock_order.sql`: `order by variant_id`, the same lock order as `create_order` |
| Deadlocks logged as `database unavailable` | psycopg's `DeadlockDetected` is a subclass of `OperationalError`, which `errors.py` treated as "can't reach the database" | Check `DeadlockDetected` / `SerializationFailure` first; return `503` + `Retry-After` and log a warning with the SQLSTATE |
| On Azure, C and D would have skipped (CAP: 0 free) | 10 orders from the Phase 2 race test were never cancelled and still held every cap | Listed them, then cancelled them through the API with a reason |
| Every test failed on compose with "set ADMIN_DB_URL" | `BASE_URL` was still exported from the Azure session, and the guard refused to check one database while testing another | `unset BASE_URL ADMIN_DB PGPASSWORD`; the message now says so. (Without that guard, `test_api.py` would have quietly run against Azure.) |
| `-k "test_c or test_d"` selected all 6 tests | `-k` matches the whole test id, and the file name `test_concurrency` contains `test_c` | Select by words in the test names: `-k "last_units or deadlock"` |

## What I learned

- **Idempotent endpoints hide bugs from status codes.** "50 × 200" means nothing until you check the side effects. Concurrency tests have to check the database, not just the responses.
- **A constraint is a backstop, not a lock.** `reserved >= 0` caught the double release only when nothing else was reserved. With one other order in the way it limited the damage, but it didn't stop it. Testing with a bystander is what makes that visible.
- **"Lock in a consistent order" has to hold everywhere.** Phase 2 applied it to checkout and wrote it down as a lesson. Three functions in the same file still broke it. One `ORDER BY` per loop fixed it.
- **A deadlock is a failure of availability, not of correctness.** Postgres rolled every victim back completely, and the stock was right in every broken run. The damage was failed clicks and 1 s stalls.
- **Classify errors by meaning, not by library hierarchy.** "Deadlock" and "server down" share a base class in psycopg but call for opposite responses: retry now, or page someone.
- **Lock before you check.** Without `FOR UPDATE`, every transaction checked the status before any of them changed it. Under READ COMMITTED, reading a value doesn't protect it.
- **Test data needs cleanup too.** Ten abandoned orders from a test the day before quietly made a product unsellable. A real store would need `stale_after` to actually expire them.
