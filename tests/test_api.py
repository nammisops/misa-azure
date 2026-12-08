"""End-to-end tests: real HTTP requests to a running API and its real database.

    BASE_URL=http://localhost:8000 pytest            (default: docker compose)
    BASE_URL=https://<app>.azurecontainerapps.io pytest

They run against whatever database that API uses, and they change data: each
run places about a dozen orders and cancels them afterwards, except one that
is confirmed, which permanently uses up one SHIRT-M (confirming takes stock
from on_hand). Use dev data only.
"""

import os
import uuid

import httpx
import pytest

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000")

ADMIN = "00000000-0000-0000-0000-00000000a001"
OFFICER = "00000000-0000-0000-0000-00000000a002"
VIEWER = "00000000-0000-0000-0000-00000000a003"

SHIRT_M = "00000000-0000-0000-0000-0000000000c1"  # 450.00, active
LANYARD = "00000000-0000-0000-0000-0000000000c4"  # inactive product


@pytest.fixture(scope="session")
def api():
    # Generous timeout: a scaled-to-zero container app takes a while to wake up.
    with httpx.Client(base_url=BASE_URL, timeout=60) as client:
        yield client


def as_user(user_id: str | None) -> dict:
    return {"X-User-Id": user_id} if user_id else {}


def checkout(api, items=None, **overrides) -> httpx.Response:
    body = {
        "customer_name": "Test Buyer",
        "customer_email": "buyer@example.com",
        "contact_no": "09170000000",
        "proof_ref": f"TEST-{uuid.uuid4().hex[:8]}",
        "items": items if items is not None else [{"variant_id": SHIRT_M, "quantity": 1}],
    }
    body.update(overrides)
    return api.post("/orders", json=body)


@pytest.fixture
def placed(api):
    """Collects orders a test places, and cancels them afterwards.

    A SUBMITTED order holds its stock until staff act on it, so without this
    every run would leave shirts reserved until the stock ran out. Cancelling
    an order that's already PAID, REJECTED or CANCELLED is refused (409) or a
    no-op, which is fine here.
    """
    ids: list[str] = []
    yield ids
    for oid in ids:
        api.post(f"/orders/{oid}/transitions", json={"action": "cancel", "reason": "test cleanup"},
                 headers={"X-User-Id": ADMIN})


@pytest.fixture
def order_id(api, placed) -> str:
    """A fresh SUBMITTED order for one SHIRT-M, cancelled after the test."""
    r = checkout(api)
    assert r.status_code == 201, r.text
    placed.append(r.json()["order_id"])
    return r.json()["order_id"]


def transition(api, order_id, user, **body) -> httpx.Response:
    return api.post(f"/orders/{order_id}/transitions", json=body, headers=as_user(user))


# --- Basics -----------------------------------------------------------------


def test_health(api):
    r = api.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_checkout_is_anonymous_and_returns_an_order_number(api, placed):
    r = checkout(api)
    assert r.status_code == 201, r.text
    body = r.json()
    placed.append(body["order_id"])
    assert body["order_no"].startswith("MISA-")
    assert r.headers["Location"] == f"/orders/{body['order_id']}"


# --- Who can see what (RLS) -------------------------------------------------


def test_anonymous_caller_cannot_see_orders(api, order_id):
    # 404, not 403: RLS hides the row, so the API can't tell, and doesn't
    # reveal, whether the order exists.
    assert api.get(f"/orders/{order_id}").status_code == 404


def test_unknown_user_cannot_see_orders(api, order_id):
    r = api.get(f"/orders/{order_id}", headers=as_user(str(uuid.uuid4())))
    assert r.status_code == 404


def test_staff_see_the_order_with_database_prices(api, order_id):
    r = api.get(f"/orders/{order_id}", headers=as_user(ADMIN))
    assert r.status_code == 200, r.text
    order = r.json()
    assert order["payment"] == "SUBMITTED"
    assert order["fulfillment"] == "UNFULFILLED"
    assert order["total_centavos"] == 45000  # from the database, not the client
    assert [i["sku"] for i in order["items"]] == ["SHIRT-M"]
    assert order["events"] == []


def test_viewer_can_read_but_not_act(api, order_id):
    assert api.get(f"/orders/{order_id}", headers=as_user(VIEWER)).status_code == 200
    r = transition(api, order_id, VIEWER, action="confirm")
    assert r.status_code == 403
    assert r.json()["sqlstate"] == "42501"


def test_transition_needs_an_identity(api, order_id):
    assert transition(api, order_id, None, action="confirm").status_code == 401


def test_non_staff_user_cannot_act(api, order_id):
    r = transition(api, order_id, str(uuid.uuid4()), action="confirm")
    assert r.status_code == 403


# --- The state machine ------------------------------------------------------


def test_confirm_then_complete(api, order_id):
    r = transition(api, order_id, OFFICER, action="confirm", note="GCash ref checked")
    assert r.status_code == 200, r.text
    order = r.json()
    assert (order["payment"], order["fulfillment"]) == ("PAID", "READY_FOR_PICKUP")
    assert [e["event_type"] for e in order["events"]] == ["CONFIRMED", "FULFILLMENT_CHANGED"]

    # Confirming again changes nothing: no second stock deduction, no new event.
    r = transition(api, order_id, OFFICER, action="confirm")
    assert r.status_code == 200
    assert len(r.json()["events"]) == 2

    # A paid order can't be cancelled.
    r = transition(api, order_id, ADMIN, action="cancel", reason="changed mind")
    assert r.status_code == 409
    assert r.json()["sqlstate"] == "55000"

    r = transition(api, order_id, OFFICER, action="set_fulfillment", fulfillment="COMPLETED")
    assert r.status_code == 200
    assert r.json()["fulfillment"] == "COMPLETED"

    # Only forward moves.
    r = transition(api, order_id, OFFICER, action="set_fulfillment", fulfillment="READY_FOR_PICKUP")
    assert r.status_code == 409


def test_reject_then_cancel_is_refused(api, order_id):
    r = transition(api, order_id, OFFICER, action="reject", reason="Amount doesn't match")
    assert r.status_code == 200, r.text
    assert r.json()["payment"] == "REJECTED"

    # Rejecting twice is a no-op.
    assert transition(api, order_id, OFFICER, action="reject", reason="again").status_code == 200

    # The double-release bug from the original: cancelling a rejected order
    # would release its stock a second time. Now refused.
    r = transition(api, order_id, OFFICER, action="cancel", reason="cleanup")
    assert r.status_code == 409


def test_cancel(api, order_id):
    r = transition(api, order_id, ADMIN, action="cancel", reason="Buyer asked")
    assert r.status_code == 200, r.text
    assert (r.json()["payment"], r.json()["fulfillment"]) == ("CANCELLED", "CANCELLED")


def test_fulfillment_before_payment_is_refused(api, order_id):
    r = transition(api, order_id, OFFICER, action="set_fulfillment", fulfillment="COMPLETED")
    assert r.status_code == 409


# --- Error mapping ----------------------------------------------------------


def test_unknown_order(api):
    missing = str(uuid.uuid4())
    assert api.get(f"/orders/{missing}", headers=as_user(ADMIN)).status_code == 404
    r = transition(api, missing, ADMIN, action="confirm")
    assert r.status_code == 404
    assert r.json()["sqlstate"] == "P0002"


def test_reason_is_required(api, order_id):
    r = transition(api, order_id, OFFICER, action="reject", reason="   ")
    assert r.status_code == 400
    assert r.json()["sqlstate"] == "22023"


def test_empty_cart(api):
    r = checkout(api, items=[])
    assert r.status_code == 400
    assert r.json()["detail"] == "Cart is empty"


def test_unknown_variant(api):
    r = checkout(api, items=[{"variant_id": str(uuid.uuid4()), "quantity": 1}])
    assert r.status_code == 400


def test_zero_quantity(api):
    r = checkout(api, items=[{"variant_id": SHIRT_M, "quantity": 0}])
    assert r.status_code == 400


def test_out_of_stock(api):
    r = checkout(api, items=[{"variant_id": SHIRT_M, "quantity": 9999}])
    assert r.status_code == 409
    assert r.json()["detail"].startswith("Not enough stock")


def test_inactive_product(api):
    r = checkout(api, items=[{"variant_id": LANYARD, "quantity": 1}])
    assert r.status_code == 409


def test_malformed_input_is_rejected_before_the_database(api):
    # FastAPI validates types first and answers 422 itself.
    assert api.get("/orders/not-a-uuid", headers=as_user(ADMIN)).status_code == 422
    r = api.post(f"/orders/{uuid.uuid4()}/transitions", json={"action": "set_fulfillment"},
                 headers=as_user(ADMIN))
    assert r.status_code == 422
    r = api.post(f"/orders/{uuid.uuid4()}/transitions", json={"action": "refund"},
                 headers=as_user(ADMIN))
    assert r.status_code == 422
