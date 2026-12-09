"""Concurrency tests: many requests at the same moment, then check Postgres directly.

    pytest tests/test_concurrency.py -v -s            (docker compose)
    BASE_URL=https://<app>.azurecontainerapps.io ADMIN_DB_URL='postgresql://...' \
        pytest tests/test_concurrency.py -v -s

The HTTP status codes alone can't prove the locking works: confirm, reject and
cancel are idempotent, so a broken run and a correct run can both return 200.
So each test also connects to the database as misaadmin (ADMIN_DB_URL) and
checks the numbers that matter: inventory, and the order_events audit trail.

With BASE_URL left at localhost, ADMIN_DB_URL defaults to the compose
database. Against Azure it must be set, so a test can never check the wrong
database by accident.

Stock used per run (confirming moves stock out of on_hand for good):
  A  1 SHIRT-M (the confirm case)
  B  1 SHIRT-M per round that confirm wins: about 3 of 10, at most 10
  C  none (the winners are cancelled afterwards)
  D  none (reject and cancel only)
On compose and in CI the database is fresh, so this only matters on Azure.
Each test skips itself if there isn't enough stock free.

Scenario E isn't a test of its own: db/demo/no_row_lock.sql removes the
order row lock on a local compose database, so you can watch A and B catch
what that lock prevents. See that file's header.
"""

import asyncio
import os
import uuid
from collections import Counter

import httpx
import psycopg
import pytest
from psycopg.rows import dict_row

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000")
# The password compose.yaml gives the local database. Only valid there.
LOCAL_ADMIN_DB_URL = "postgresql://misaadmin:local-dev-only@localhost:5433/misa"

OFFICER = "00000000-0000-0000-0000-00000000a002"
STAFF = {"X-User-Id": OFFICER}

SHIRT_M = "00000000-0000-0000-0000-0000000000c1"   # 20 in the seed
SHIRT_XL = "00000000-0000-0000-0000-0000000000c2"  # 5 in the seed; only scenario C uses it
CAP = "00000000-0000-0000-0000-0000000000c3"       # 10 in the seed

ACTIONS = ["confirm", "reject", "cancel"]
EVENT_FOR_ACTION = {"confirm": "CONFIRMED", "reject": "REJECTED", "cancel": "CANCELLED"}
PAYMENT_AFTER = {"PAID": "confirm", "REJECTED": "reject", "CANCELLED": "cancel"}


# --- Fixtures and helpers -----------------------------------------------------


@pytest.fixture(scope="module")
def db():
    """A connection as misaadmin: owner, bypasses RLS, sees every row."""
    url = os.environ.get("ADMIN_DB_URL")
    if url is None:
        if not BASE_URL.startswith(("http://localhost", "http://127.0.0.1")):
            pytest.fail(f"BASE_URL is {BASE_URL}: set ADMIN_DB_URL to the database behind it,"
                        " or `unset BASE_URL` to test docker compose")
        url = LOCAL_ADMIN_DB_URL
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        yield conn


@pytest.fixture(scope="module")
def api():
    with httpx.Client(base_url=BASE_URL, timeout=60) as client:
        yield client


@pytest.fixture
def placed(api):
    """Orders a test places; any still SUBMITTED at the end are cancelled."""
    ids: list[str] = []
    yield ids
    cancel_all(api, ids)


def cancel_all(api, order_ids) -> None:
    # One at a time, on purpose: cleanup must not race. Cancelling an order
    # that's already CANCELLED is a no-op, and REJECTED or PAID gives a 409.
    for oid in order_ids:
        api.post(f"/orders/{oid}/transitions",
                 json={"action": "cancel", "reason": "concurrency test cleanup"},
                 headers=STAFF)


def cart(variant_ids: list[str]) -> dict:
    """A checkout body with one of each variant, in the order given."""
    return {
        "customer_name": "Concurrency Test",
        "customer_email": "race@example.com",
        "contact_no": "09170000000",
        "proof_ref": f"RACE-{uuid.uuid4().hex[:8]}",
        "items": [{"variant_id": v, "quantity": 1} for v in variant_ids],
    }


def stock(db, variant_ids=(SHIRT_M, CAP)) -> dict[str, tuple[int, int]]:
    """(on_hand, reserved) per variant."""
    rows = db.execute(
        "select variant_id::text as variant_id, on_hand, reserved from inventory"
        " where variant_id = any(%s::uuid[])",
        [list(variant_ids)],
    ).fetchall()
    return {r["variant_id"]: (r["on_hand"], r["reserved"]) for r in rows}


def free(on_hand_reserved: tuple[int, int]) -> int:
    on_hand, reserved = on_hand_reserved
    return on_hand - reserved


def need(db, variant_id: str, units: int) -> None:
    """Skip the test if fewer than `units` of this variant are free."""
    available = free(stock(db, [variant_id])[variant_id])
    if available < units:
        pytest.skip(f"needs {units} free units of {variant_id}, only {available} free")


def expected_stock(before: tuple[int, int], action: str, qty: int = 1) -> tuple[int, int]:
    """Stock after `action` on one order holding `qty` units, done exactly once.

    confirm turns the reservation into a sale (both numbers drop);
    reject and cancel only give the reservation back.
    """
    on_hand, reserved = before
    if action == "confirm":
        return on_hand - qty, reserved - qty
    return on_hand, reserved - qty


def place(api, placed: list[str], variant_ids: list[str]) -> str:
    """Check out one cart, one request at a time (setup, not part of a race)."""
    r = api.post("/orders", json=cart(variant_ids))
    assert r.status_code == 201, r.text
    placed.append(r.json()["order_id"])
    return r.json()["order_id"]


def payment_of(db, order_id: str) -> str:
    return db.execute("select payment::text as payment from orders where id = %s",
                      [order_id]).fetchone()["payment"]


def transition(order_id: str, action: str) -> tuple[str, dict, dict]:
    """One staff action as a (path, body, headers) request for send_all."""
    return (f"/orders/{order_id}/transitions",
            {"action": action, "reason": "concurrency test", "note": "concurrency test"},
            STAFF)


def payment_events(db, order_ids: list[str]) -> dict[str, list[str]]:
    """Payment events (CONFIRMED / REJECTED / CANCELLED) per order, oldest first."""
    rows = db.execute(
        """
        select order_id::text as order_id, array_agg(event_type::text order by id) as types
          from order_events
         where order_id = any(%s::uuid[])
           and event_type::text = any(%s)
         group by order_id
        """,
        [order_ids, list(EVENT_FOR_ACTION.values())],
    ).fetchall()
    return {r["order_id"]: r["types"] for r in rows}


async def send_all(requests: list[tuple[str, dict, dict]]) -> list[httpx.Response]:
    """POST every (path, body, headers) at once; responses come back in the same order.

    asyncio.gather starts every request before waiting for any of them, so
    they all reach the API within a few milliseconds of each other.
    """
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=60) as client:
        return await asyncio.gather(
            *(client.post(path, json=body, headers=headers) for path, body, headers in requests)
        )


def warm_up_pool() -> None:
    """Grow the API's connection pool to full size before racing.

    The pool starts with 1 connection (pool_min_size) and only opens more when
    requests are waiting. Without this, the first round would mostly run one
    transaction at a time and prove nothing. Cancelling an order that doesn't
    exist opens a real transaction and returns 404, changing nothing.
    """
    missing = [(f"/orders/{uuid.uuid4()}/transitions",
                {"action": "cancel", "reason": "warm-up"}, STAFF) for _ in range(20)]
    for _ in range(2):
        asyncio.run(send_all(missing))


@pytest.fixture(scope="module")
def warm():
    """Warm the pool once for the whole file. It stays grown between tests:
    psycopg_pool only closes idle connections after 10 minutes."""
    warm_up_pool()


# --- A: the same action, many times at once -----------------------------------

SAME_ACTION_REQUESTS = 50


@pytest.mark.parametrize("action", ACTIONS)
def test_a_same_action_at_once_takes_effect_once(api, db, placed, warm, action):
    """50 identical requests on one order, e.g. a staff member hammering "Confirm".

    All 50 should get 200: the actions are idempotent, so the first one does
    the work and the other 49, once they get the order's row lock, see it's
    already done and change nothing. The status codes therefore can't show
    whether the work happened once or 50 times. The database can:

      - stock moved by exactly one order's worth
      - exactly one payment event for the order

    A bystander order holds a SHIRT-M the whole time. Without it, a double
    release would drive `reserved` below zero and the table's CHECK constraint
    would catch it. With it, `reserved` stays positive, so only this test's
    exact comparison can catch a double release. It also checks the
    bystander's reservation survives.
    """
    need(db, SHIRT_M, 2)
    bystander = place(api, placed, [SHIRT_M])
    target = place(api, placed, [SHIRT_M])
    before = stock(db, [SHIRT_M])[SHIRT_M]

    responses = asyncio.run(send_all([transition(target, action)] * SAME_ACTION_REQUESTS))

    statuses = Counter(r.status_code for r in responses)
    after = stock(db, [SHIRT_M])[SHIRT_M]
    events = payment_events(db, [target]).get(target, [])
    print(f"\nA ({action}): {SAME_ACTION_REQUESTS} requests -> {dict(statuses)};"
          f" SHIRT-M (on_hand, reserved) {before} -> {after}; events {events}")

    assert after == expected_stock(before, action), "stock didn't move exactly once"
    assert events == [EVENT_FOR_ACTION[action]], "expected exactly one payment event"
    assert payment_of(db, bystander) == "SUBMITTED"
    assert statuses == {200: SAME_ACTION_REQUESTS}


# --- B: confirm, reject and cancel race on one order --------------------------

MIXED_ROUNDS = 10
MIXED_PER_ACTION = 10     # 30 requests per round


def test_b_mixed_actions_exactly_one_wins(api, db, placed, warm):
    """Confirm, reject and cancel on the same order, all at once, 10 rounds.

    The double-release bug in the original MISA: reject and cancel both
    released stock, and neither refused an order the other had already
    handled. Here whichever action gets the order's row lock first wins.
    Every later request either repeats the winner (a no-op, 200) or is a
    different action on an order no longer SUBMITTED (refused, 409).

    Per round, the database decides who won (the order's final payment
    status), and the test checks against that:
      - stock moved exactly once, the way the winning action moves it
      - exactly one payment event, the winner's
      - all 10 of the winner's requests got 200, all 20 others 409

    The order of the requests rotates each round, so no action is always sent
    first. The same bystander as in A holds a SHIRT-M throughout.
    """
    need(db, SHIRT_M, MIXED_ROUNDS + 1)
    bystander = place(api, placed, [SHIRT_M])
    winners: Counter = Counter()

    for round_no in range(MIXED_ROUNDS):
        target = place(api, placed, [SHIRT_M])
        before = stock(db, [SHIRT_M])[SHIRT_M]

        # confirm, reject, cancel, confirm, ... starting one later each round
        first = round_no % len(ACTIONS)
        actions = (ACTIONS[first:] + ACTIONS[:first]) * MIXED_PER_ACTION
        responses = asyncio.run(send_all([transition(target, a) for a in actions]))

        by_action = {a: Counter() for a in ACTIONS}
        for action, r in zip(actions, responses):
            by_action[action][r.status_code] += 1

        winner = PAYMENT_AFTER.get(payment_of(db, target))
        after = stock(db, [SHIRT_M])[SHIRT_M]
        events = payment_events(db, [target]).get(target, [])
        winners[winner] += 1
        where = f"round {round_no}: winner {winner}, statuses {by_action}, events {events}"

        assert winner is not None, f"order still SUBMITTED; {where}"
        assert after == expected_stock(before, winner), f"stock {before} -> {after}; {where}"
        assert events == [EVENT_FOR_ACTION[winner]], where
        for action, statuses in by_action.items():
            expected = {200: MIXED_PER_ACTION} if action == winner else {409: MIXED_PER_ACTION}
            assert statuses == expected, where

    print(f"\nB: {MIXED_ROUNDS} rounds x {len(ACTIONS) * MIXED_PER_ACTION} requests;"
          f" winners {dict(winners)}")
    assert payment_of(db, bystander) == "SUBMITTED"


# --- C: checkouts racing for the last units -----------------------------------

LAST_UNITS_CHECKOUTS = 50


def test_c_last_units_are_never_oversold(api, db, placed, warm):
    """50 checkouts at once for SHIRT-XL, which has only a few units free.

    Half the carts are [SHIRT-XL], half [CAP, SHIRT-XL]. A two-item cart
    reserves its CAP first, then finds no SHIRT-XL left: create_order must
    then undo the CAP too (all or nothing).

    Passes when:
      - exactly as many checkouts succeed as there were units free; the rest
        get 409 "Not enough stock", and nothing gets a 5xx
      - SHIRT-XL ends fully reserved (reserved == on_hand), never beyond
      - CAP's reservations went up only by the two-item carts that succeeded
      - after cancelling the winners, stock is exactly where it started,
        so the test uses up nothing
    """
    before = stock(db, [SHIRT_XL, CAP])
    free_xl, free_cap = free(before[SHIRT_XL]), free(before[CAP])
    if free_xl < 1 or free_cap < free_xl:
        pytest.skip(f"needs some free SHIRT-XL ({free_xl}) and at least as many free CAPs ({free_cap})")

    carts = [[SHIRT_XL] if i % 2 == 0 else [CAP, SHIRT_XL] for i in range(LAST_UNITS_CHECKOUTS)]
    responses = asyncio.run(send_all([("/orders", cart(c), {}) for c in carts]))

    won = [(c, r.json()["order_id"]) for c, r in zip(carts, responses) if r.status_code == 201]
    placed.extend(oid for _, oid in won)
    statuses = Counter(r.status_code for r in responses)
    refusals = {r.json()["detail"].split(" (")[0] for r in responses if r.status_code == 409}
    sold_out = stock(db, [SHIRT_XL, CAP])
    caps_won = sum(1 for c, _ in won if CAP in c)

    cancel_all(api, [oid for _, oid in won])
    after = stock(db, [SHIRT_XL, CAP])

    print(f"\nC: {LAST_UNITS_CHECKOUTS} checkouts for {free_xl} free SHIRT-XL -> {dict(statuses)}"
          f"\n   (on_hand, reserved) before {before}"
          f"\n                       sold out {sold_out}"
          f"\n                       after cancelling the winners {after}")

    xl_on_hand = before[SHIRT_XL][0]
    assert sold_out[SHIRT_XL] == (xl_on_hand, xl_on_hand), "SHIRT-XL not exactly sold out"
    assert sold_out[CAP] == (before[CAP][0], before[CAP][1] + caps_won), "CAP reservations leaked"
    assert after == before, "cancelling the winners didn't restore stock"
    assert statuses == {201: free_xl, 409: LAST_UNITS_CHECKOUTS - free_xl}
    assert all(d.startswith("Not enough stock") for d in refusals), refusals


# --- D: opposite item order must not deadlock ---------------------------------

ROUNDS = 5
ORDERS_PER_ROUND = 10       # each holds 1 SHIRT-M + 1 CAP (CAP has 10 in the seed)
CHECKOUTS_PER_ROUND = 4     # new [SHIRT-M, CAP] checkouts racing the transitions


def test_d_opposite_item_order_does_not_deadlock(api, db, placed, warm):
    """Transitions on orders with the same items in opposite order, all at once.

    Half the orders are carts [SHIRT-M, CAP], half [CAP, SHIRT-M]. Reject and
    cancel walk an order's items and lock each inventory row as they go. If
    that walk follows cart order, one transaction can hold SHIRT-M while
    waiting for CAP, and another hold CAP while waiting for SHIRT-M: a
    deadlock. Postgres breaks it after deadlock_timeout (1 s) by killing one
    of them (SQLSTATE 40P01), and that request fails.

    Checkouts run at the same time. create_order locks in a fixed order, but
    it can still deadlock against a transition that locks in the other order.

    Only reject and cancel are used: they release reservations, so the test
    uses no stock and can run anywhere, any number of times. confirm_payment
    walks the items in exactly the same way, so what holds for these holds
    for it.

    Passes when:
      - stock ends exactly where it started (every reservation released once)
      - every order has exactly one payment event, matching the request that won
      - every transition returned 200 and every checkout 201 or 409
    The data checks come first on purpose: even when a deadlock happens,
    Postgres rolls the victim back completely, so the data should stay
    correct. What a deadlock breaks is the request, not the numbers.
    """
    before = stock(db)
    free_units = min(free(v) for v in before.values())
    n = min(ORDERS_PER_ROUND, free_units)
    if n < 4:
        pytest.skip(f"only {free_units} units free of SHIRT-M or CAP; need at least 4")

    race_orders: list[str] = []
    won_by: dict[str, str] = {}       # order id -> the action whose request got 200
    transition_status: Counter = Counter()
    checkout_status: Counter = Counter()

    for _ in range(ROUNDS):
        # Setup, one at a time: alternate the item order.
        orders = []
        for i in range(n):
            items = [SHIRT_M, CAP] if i % 2 == 0 else [CAP, SHIRT_M]
            r = api.post("/orders", json=cart(items))
            assert r.status_code == 201, r.text
            orders.append(r.json()["order_id"])
        placed.extend(orders)
        race_orders.extend(orders)

        # Both item orders get both actions: cancel, cancel, reject, reject, ...
        actions = ["cancel" if i % 4 < 2 else "reject" for i in range(n)]
        requests = [(f"/orders/{oid}/transitions",
                     {"action": action, "reason": "concurrency test D"}, STAFF)
                    for oid, action in zip(orders, actions)]
        requests += [("/orders", cart([SHIRT_M, CAP]), {}) for _ in range(CHECKOUTS_PER_ROUND)]

        responses = asyncio.run(send_all(requests))

        for oid, action, r in zip(orders, actions, responses[:n]):
            transition_status[r.status_code] += 1
            if r.status_code == 200:
                won_by[oid] = action
        new_orders = []
        for r in responses[n:]:
            checkout_status[r.status_code] += 1
            if r.status_code == 201:
                new_orders.append(r.json()["order_id"])
        placed.extend(new_orders)

        # Before the next round, give the stock back: checkouts that got
        # through, and orders whose transition failed (still SUBMITTED).
        cancel_all(api, new_orders + [oid for oid in orders if oid not in won_by])

    after = stock(db)
    events = payment_events(db, race_orders)

    print(f"\nD: {ROUNDS} rounds x {n} transitions + {CHECKOUTS_PER_ROUND} checkouts")
    print(f"   transitions by status: {dict(transition_status)}")
    print(f"   checkouts by status:   {dict(checkout_status)}")
    print(f"   stock (on_hand, reserved) before {before}")
    print(f"                             after  {after}")

    assert after == before, "stock moved: some reservation was released twice, or never"

    wrong = {}
    for oid in race_orders:
        types = events.get(oid, [])
        expected = [EVENT_FOR_ACTION[won_by[oid]]] if oid in won_by else ["CANCELLED"]
        if types != expected:
            wrong[oid] = types
    assert not wrong, f"orders without exactly one matching payment event: {wrong}"

    hint = "check for deadlocks (SQLSTATE 40P01): `docker compose logs api | grep -i deadlock`"
    assert transition_status == {200: ROUNDS * n}, f"transitions: {dict(transition_status)}; {hint}"
    assert set(checkout_status) <= {201, 409}, f"checkouts: {dict(checkout_status)}; {hint}"
