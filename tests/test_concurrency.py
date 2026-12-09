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

SHIRT_M = "00000000-0000-0000-0000-0000000000c1"
CAP = "00000000-0000-0000-0000-0000000000c3"

EVENT_FOR_ACTION = {"confirm": "CONFIRMED", "reject": "REJECTED", "cancel": "CANCELLED"}


# --- Fixtures and helpers -----------------------------------------------------


@pytest.fixture(scope="module")
def db():
    """A connection as misaadmin: owner, bypasses RLS, sees every row."""
    url = os.environ.get("ADMIN_DB_URL")
    if url is None:
        if not BASE_URL.startswith(("http://localhost", "http://127.0.0.1")):
            pytest.fail(f"Set ADMIN_DB_URL to the database behind {BASE_URL}")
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


def stock(db) -> dict[str, tuple[int, int]]:
    """(on_hand, reserved) for the variants these tests use."""
    rows = db.execute(
        "select variant_id::text as variant_id, on_hand, reserved from inventory"
        " where variant_id = any(%s::uuid[])",
        [[SHIRT_M, CAP]],
    ).fetchall()
    return {r["variant_id"]: (r["on_hand"], r["reserved"]) for r in rows}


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


# --- D: opposite item order must not deadlock ---------------------------------

ROUNDS = 5
ORDERS_PER_ROUND = 10       # each holds 1 SHIRT-M + 1 CAP (CAP has 10 in the seed)
CHECKOUTS_PER_ROUND = 4     # new [SHIRT-M, CAP] checkouts racing the transitions


def test_d_opposite_item_order_does_not_deadlock(api, db, placed):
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
    free = min(on_hand - reserved for on_hand, reserved in before.values())
    n = min(ORDERS_PER_ROUND, free)
    if n < 4:
        pytest.skip(f"only {free} units free of SHIRT-M or CAP; need at least 4")

    warm_up_pool()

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
