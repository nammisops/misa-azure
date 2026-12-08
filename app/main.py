"""MISA orders API.

Identity is a stand-in: callers say who they are with an X-User-Id header,
and the API believes them. There is no authentication yet. See
docs/03-api.md for what that means and how deployment limits the risk.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from psycopg import Connection
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app.config import settings
from app.db import create_pool, transaction
from app.errors import register_error_handlers
from app.models import CreateOrder, Order, OrderCreated, Transition


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    pool = create_pool(settings)
    # wait=False: start serving even if the database is down (it's stopped
    # between sessions). Requests then get a 503 instead of the container
    # crash-looping, and the pool keeps trying to connect in the background.
    pool.open(wait=False)
    app.state.pool = pool
    yield
    pool.close()


app = FastAPI(title="MISA Orders API", lifespan=lifespan)
register_error_handlers(app)


def get_pool(request: Request) -> ConnectionPool:
    return request.app.state.pool


Pool = Annotated[ConnectionPool, Depends(get_pool)]

# Stand-in for real authentication: whoever sends this header is that user.
UserId = Annotated[
    UUID | None,
    Header(
        alias="X-User-Id",
        description="Stand-in for authentication: the app_users id of the caller. "
        "Anyone can send any id. Leave it out to act as an anonymous shopper.",
    ),
]


def load_order(conn: Connection, order_id: UUID) -> dict | None:
    """Read an order the way the caller is allowed to see it.

    These are plain SELECTs as misa_app, so RLS decides: staff see the order,
    everyone else gets no row. The API can't tell "doesn't exist" from "not
    allowed to see it", and that's deliberate: a 404 for both doesn't reveal
    which order ids exist.
    """
    order = conn.execute(
        """
        select id, order_no, customer_name, customer_email, contact_no,
               subtotal_centavos, total_centavos, payment, fulfillment,
               proof_ref, reject_reason, verified_by, verified_at,
               created_at, updated_at
          from orders
         where id = %s
        """,
        [order_id],
    ).fetchone()
    if order is None:
        return None

    order["items"] = conn.execute(
        """
        select variant_id, sku, product_title, variant_options,
               unit_price_centavos, quantity, line_total_centavos
          from order_items
         where order_id = %s
         order by sku
        """,
        [order_id],
    ).fetchall()
    order["events"] = conn.execute(
        """
        select event_type, old_status, new_status, note, actor_admin_id, created_at
          from order_events
         where order_id = %s
         order by id
        """,
        [order_id],
    ).fetchall()
    return order


@app.get("/healthz", include_in_schema=False)
def healthz() -> dict[str, str]:
    """Liveness only: is the process up? Deliberately doesn't touch the
    database, so a stopped database doesn't get a healthy container restarted."""
    return {"status": "ok"}


@app.post("/orders", status_code=201, response_model=OrderCreated)
def create_order(body: CreateOrder, pool: Pool, response: Response, user_id: UserId = None):
    """Checkout. Anonymous callers are allowed, like the real storefront."""
    items = [{"variant_id": str(i.variant_id), "quantity": i.quantity} for i in body.items]
    with transaction(pool, user_id) as conn:
        row = conn.execute(
            "select order_id, order_no from create_order(%s, %s, %s, %s, %s)",
            [body.customer_name, body.customer_email, body.contact_no, body.proof_ref, Jsonb(items)],
        ).fetchone()
    response.headers["Location"] = f"/orders/{row['order_id']}"
    return row


@app.post("/orders/{order_id}/transitions", response_model=Order)
def transition_order(order_id: UUID, body: Transition, pool: Pool, user_id: UserId = None):
    """Move an order through the state machine. Staff only (ADMIN or MERCH_OFFICER).

    The database function does the real work: it locks the order row, checks
    the move is allowed, updates stock and writes the audit row, all in this
    one transaction. Returns the order as it is after the change.
    """
    if user_id is None:
        raise HTTPException(status_code=401, detail="X-User-Id header required")

    with transaction(pool, user_id) as conn:
        if body.action == "confirm":
            conn.execute("select confirm_payment(%s, %s)", [order_id, body.note])
        elif body.action == "reject":
            conn.execute("select reject_payment(%s, %s)", [order_id, body.reason])
        elif body.action == "cancel":
            conn.execute("select cancel_order(%s, %s)", [order_id, body.reason])
        else:  # set_fulfillment
            conn.execute(
                "select set_fulfillment(%s, %s::fulfillment_status, %s)",
                [order_id, body.fulfillment.value, body.note],
            )
        order = load_order(conn, order_id)

    if order is None:
        # The function succeeded, so the order exists and the caller is
        # staff. Not reachable unless RLS and the functions disagree.
        raise HTTPException(status_code=404, detail="Order not found")
    return order


@app.get("/orders/{order_id}", response_model=Order)
def get_order(order_id: UUID, pool: Pool, user_id: UserId = None):
    """Staff only, enforced by RLS: anyone else gets 404."""
    with transaction(pool, user_id) as conn:
        order = load_order(conn, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return order
