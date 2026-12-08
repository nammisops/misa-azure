"""Request and response shapes. FastAPI uses these for validation and /docs."""

from datetime import datetime
from enum import Enum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, model_validator


class FulfillmentStatus(str, Enum):
    UNFULFILLED = "UNFULFILLED"
    READY_FOR_PICKUP = "READY_FOR_PICKUP"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


# --- Requests ---------------------------------------------------------------


class CartItem(BaseModel):
    variant_id: UUID
    quantity: int


class CreateOrder(BaseModel):
    """Checkout. Prices aren't sent: create_order() reads them from the database.

    Business rules (empty cart, missing fields, stock) are checked by the
    database function, so they live in one place.
    """

    customer_name: str
    customer_email: str
    contact_no: str
    proof_ref: str
    items: list[CartItem]


class Transition(BaseModel):
    """One staff action on an order.

    - confirm:         SUBMITTED -> PAID (fulfillment becomes READY_FOR_PICKUP)
    - reject:          SUBMITTED -> REJECTED, releases stock; needs a reason
    - cancel:          SUBMITTED -> CANCELLED, releases stock; needs a reason
    - set_fulfillment: READY_FOR_PICKUP -> COMPLETED; needs `fulfillment`
    """

    action: Literal["confirm", "reject", "cancel", "set_fulfillment"]
    reason: str | None = None
    note: str | None = None
    fulfillment: FulfillmentStatus | None = None

    @model_validator(mode="after")
    def fulfillment_needed(self) -> "Transition":
        if self.action == "set_fulfillment" and self.fulfillment is None:
            raise ValueError("set_fulfillment needs a `fulfillment` value")
        return self


# --- Responses --------------------------------------------------------------


class OrderCreated(BaseModel):
    order_id: UUID
    order_no: str


class OrderItem(BaseModel):
    variant_id: UUID | None
    sku: str
    product_title: str
    variant_options: dict
    unit_price_centavos: int
    quantity: int
    line_total_centavos: int


class OrderEvent(BaseModel):
    event_type: str
    old_status: str | None
    new_status: str | None
    note: str | None
    actor_admin_id: UUID | None
    created_at: datetime


class Order(BaseModel):
    id: UUID
    order_no: str
    customer_name: str
    customer_email: str
    contact_no: str
    subtotal_centavos: int
    total_centavos: int
    payment: str
    fulfillment: str
    proof_ref: str
    reject_reason: str | None
    verified_by: UUID | None
    verified_at: datetime | None
    created_at: datetime
    updated_at: datetime
    items: list[OrderItem]
    events: list[OrderEvent]
