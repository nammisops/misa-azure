-- 004_error_codes.sql: give each state machine error its own SQLSTATE
--
-- Before this migration, every error these five functions raised came back
-- as P0001, PL/pgSQL's catch-all code. (The one exception, "Not authorised",
-- comes from assert_can_manage_orders in 002 and already uses 42501.) The API
-- could only tell "order not found" from "invalid move" by matching message
-- text, which breaks as soon as someone rewords a message.
--
-- Now each kind of error has a standard SQLSTATE, which the API maps to an
-- HTTP status:
--
--   condition name                    SQLSTATE  HTTP  when
--   insufficient_privilege            42501     403   not ADMIN / MERCH_OFFICER (unchanged)
--   no_data_found                     P0002     404   the order doesn't exist
--   object_not_in_prerequisite_state  55000     409   invalid transition, out of stock,
--                                                     product no longer active
--   invalid_parameter_value           22023     400   empty cart, missing fields or reason,
--                                                     bad quantity, unknown variant
--
-- Condition names instead of raw codes: easier to read, and they match the
-- psycopg exception classes the API catches (NoDataFound,
-- ObjectNotInPrerequisiteState, InvalidParameterValue).
--
-- The bodies are copied from 002_functions.sql. The only change is the
-- errcode clause on each raise. CREATE OR REPLACE keeps each function's
-- owner and grants, so 003_rls.sql doesn't need to run again. From now on
-- these are the current definitions: change these functions here (or in a
-- later migration), not in 002.
--
-- Run as misaadmin, after 001-003.

-- ---------------------------------------------------------------------------
-- Checkout
-- ---------------------------------------------------------------------------

-- Creates an order from a cart and reserves its stock, all or nothing.
--
--   p_items: '[{"variant_id": "<uuid>", "quantity": 2}, ...]'
--
-- Prices are read from the database. The cart carries ids and quantities only.
-- Callable without a signed-in user: checkout is anonymous.
create or replace function create_order(
  p_customer_name    text,
  p_customer_email   text,
  p_contact_no       text,
  p_proof_ref        text,
  p_items            jsonb,
  p_stale_after_days integer default 3
)
returns table (order_id uuid, order_no text)
language plpgsql
security definer
set search_path = public, pg_temp
as $$
#variable_conflict use_column
declare
  item          jsonb;
  v_id          uuid;
  qty           integer;
  v_price       integer;
  v_title       text;
  v_sku         text;
  v_options     jsonb;
  v_active      boolean;
  running_total integer := 0;
  new_order_id  uuid;
  new_order_no  text;
begin
  if p_items is null or jsonb_typeof(p_items) <> 'array' or jsonb_array_length(p_items) = 0 then
    raise exception 'Cart is empty'
      using errcode = 'invalid_parameter_value';
  end if;

  if nullif(trim(coalesce(p_customer_name, '')), '') is null
     or nullif(trim(coalesce(p_customer_email, '')), '') is null
     or nullif(trim(coalesce(p_contact_no, '')), '') is null then
    raise exception 'Name, email and contact number are required'
      using errcode = 'invalid_parameter_value';
  end if;

  if nullif(trim(coalesce(p_proof_ref, '')), '') is null then
    raise exception 'GCash reference number is required'
      using errcode = 'invalid_parameter_value';
  end if;

  -- Deadlock prevention. Lock every inventory row this cart touches up
  -- front, in a fixed order (by variant id), before reserving anything.
  --
  -- Without this, cart A (shirt, cap) and cart B (cap, shirt) each lock their
  -- first item and then wait forever for the other's. Postgres detects the
  -- deadlock and kills one checkout. MISA's load test hit exactly this: 100
  -- simultaneous two-item carts, only 46 of 300 orders placed.
  -- With a single global lock order, nobody can hold a lock someone "earlier"
  -- needs, so a cycle can't form.
  perform 1
     from inventory
    where variant_id in (
            select (e ->> 'variant_id')::uuid from jsonb_array_elements(p_items) e
          )
    order by variant_id
      for update;

  insert into orders (
    customer_name, customer_email, contact_no, proof_ref,
    subtotal_centavos, total_centavos, stale_after
  ) values (
    trim(p_customer_name), lower(trim(p_customer_email)), trim(p_contact_no), trim(p_proof_ref),
    0, 0, now() + make_interval(days => p_stale_after_days)
  )
  returning id, order_no into new_order_id, new_order_no;

  for item in select * from jsonb_array_elements(p_items)
  loop
    v_id := (item ->> 'variant_id')::uuid;
    qty  := (item ->> 'quantity')::integer;

    if qty is null or qty <= 0 then
      raise exception 'Invalid quantity for variant %', v_id
        using errcode = 'invalid_parameter_value';
    end if;

    -- The variant's own price wins; otherwise the product's.
    select coalesce(v.price_centavos, p.price_centavos), p.title, v.sku, v.options,
           (v.active and p.active)
      into v_price, v_title, v_sku, v_options, v_active
      from variants v
      join products p on p.id = v.product_id
     where v.id = v_id;

    if v_price is null then
      raise exception 'Unknown variant %', v_id
        using errcode = 'invalid_parameter_value';
    end if;

    if not v_active then
      raise exception 'Product % is no longer available', v_title
        using errcode = 'object_not_in_prerequisite_state';
    end if;

    if variant_available(v_id) < qty then
      raise exception 'Not enough stock for % (requested %, available %)',
        v_title, qty, variant_available(v_id)
        using errcode = 'object_not_in_prerequisite_state';
    end if;

    perform reserve_variant(v_id, qty);

    insert into order_items (
      order_id, variant_id, product_title, variant_options, sku,
      unit_price_centavos, quantity, line_total_centavos
    ) values (
      new_order_id, v_id, v_title, v_options, v_sku,
      v_price, qty, v_price * qty
    );

    running_total := running_total + v_price * qty;
  end loop;

  update orders
     set subtotal_centavos = running_total,
         total_centavos    = running_total
   where id = new_order_id;

  return query select new_order_id, new_order_no;
end;
$$;

-- ---------------------------------------------------------------------------
-- Payment transitions
-- ---------------------------------------------------------------------------
--
-- Each one starts with SELECT ... FOR UPDATE on the order. That row lock is
-- what stops two staff members acting on the same order at the same moment:
-- the second waits, then sees the first one's result. Without it, two
-- simultaneous "Confirm" clicks could both read SUBMITTED and deduct stock twice.

create or replace function confirm_payment(p_order_id uuid, p_note text default null)
returns void
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_payment     payment_status;
  v_fulfillment fulfillment_status;
  item          record;
begin
  perform assert_can_manage_orders();

  select payment, fulfillment into v_payment, v_fulfillment
    from orders where id = p_order_id
     for update;

  if v_payment is null then
    raise exception 'Order % not found', p_order_id
      using errcode = 'no_data_found';
  end if;

  -- Idempotent: confirming twice is a no-op, not a second stock deduction.
  if v_payment = 'PAID' then
    return;
  end if;

  if v_payment <> 'SUBMITTED' then
    raise exception 'Cannot confirm an order with payment status %', v_payment
      using errcode = 'object_not_in_prerequisite_state';
  end if;

  for item in
    select variant_id, quantity from order_items
     where order_id = p_order_id and variant_id is not null
  loop
    perform commit_variant(item.variant_id, item.quantity);
  end loop;

  -- No packing step: a confirmed order is ready to collect straight away.
  update orders
     set payment       = 'PAID',
         fulfillment   = 'READY_FOR_PICKUP',
         verified_by   = current_app_user_id(),
         verified_at   = now(),
         stale_after   = null,
         reject_reason = null
   where id = p_order_id;

  insert into order_events (order_id, actor_admin_id, event_type, old_status, new_status, note)
  values
    (p_order_id, current_app_user_id(), 'CONFIRMED',
     v_payment::text, 'PAID', p_note),
    (p_order_id, current_app_user_id(), 'FULFILLMENT_CHANGED',
     v_fulfillment::text, 'READY_FOR_PICKUP', 'Ready on confirmation');
end;
$$;

-- Reject the proof of payment (wrong amount, unreadable, etc.) and release
-- the stock. The buyer places a fresh order if they want to try again.
--
-- Bug fix vs. the original: it only refused PAID orders, so rejecting an
-- order that was already CANCELLED released its stock a second time, eating
-- other orders' reservations. Now only SUBMITTED orders can be rejected.
create or replace function reject_payment(p_order_id uuid, p_reason text)
returns void
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_payment payment_status;
  item      record;
begin
  perform assert_can_manage_orders();

  if nullif(trim(coalesce(p_reason, '')), '') is null then
    raise exception 'A rejection reason is required'
      using errcode = 'invalid_parameter_value';
  end if;

  select payment into v_payment
    from orders where id = p_order_id
     for update;

  if v_payment is null then
    raise exception 'Order % not found', p_order_id
      using errcode = 'no_data_found';
  end if;

  if v_payment = 'REJECTED' then
    return;                                  -- idempotent
  end if;

  if v_payment <> 'SUBMITTED' then
    raise exception 'Only orders awaiting review can be rejected (this one is %)', v_payment
      using errcode = 'object_not_in_prerequisite_state';
  end if;

  for item in
    select variant_id, quantity from order_items
     where order_id = p_order_id and variant_id is not null
  loop
    perform release_variant(item.variant_id, item.quantity);
  end loop;

  update orders
     set payment       = 'REJECTED',
         reject_reason = p_reason,
         verified_by   = current_app_user_id(),
         verified_at   = now(),
         stale_after   = null
   where id = p_order_id;

  insert into order_events (order_id, actor_admin_id, event_type, old_status, new_status, note)
  values (p_order_id, current_app_user_id(), 'REJECTED', v_payment::text, 'REJECTED', p_reason);
end;
$$;

-- Cancel an unconfirmed order and release its stock.
--
-- Same bug fix as reject_payment: the original let a REJECTED order be
-- cancelled, releasing its stock twice. Paid orders can't be cancelled here
-- either; their stock has already left on_hand, so undoing them is a refund
-- and restock, which is out of scope.
create or replace function cancel_order(p_order_id uuid, p_reason text)
returns void
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_payment     payment_status;
  v_fulfillment fulfillment_status;
  item          record;
begin
  perform assert_can_manage_orders();

  if nullif(trim(coalesce(p_reason, '')), '') is null then
    raise exception 'A cancellation reason is required'
      using errcode = 'invalid_parameter_value';
  end if;

  select payment, fulfillment into v_payment, v_fulfillment
    from orders where id = p_order_id
     for update;

  if v_payment is null then
    raise exception 'Order % not found', p_order_id
      using errcode = 'no_data_found';
  end if;

  if v_payment = 'CANCELLED' then
    return;                                  -- idempotent
  end if;

  if v_payment <> 'SUBMITTED' then
    raise exception 'Only orders awaiting review can be cancelled (this one is %)', v_payment
      using errcode = 'object_not_in_prerequisite_state';
  end if;

  for item in
    select variant_id, quantity from order_items
     where order_id = p_order_id and variant_id is not null
  loop
    perform release_variant(item.variant_id, item.quantity);
  end loop;

  update orders
     set payment       = 'CANCELLED',
         fulfillment   = 'CANCELLED',
         reject_reason = p_reason,
         stale_after   = null
   where id = p_order_id;

  insert into order_events (order_id, actor_admin_id, event_type, old_status, new_status, note)
  values (p_order_id, current_app_user_id(), 'CANCELLED', v_payment::text, 'CANCELLED', p_reason);
end;
$$;

-- ---------------------------------------------------------------------------
-- Fulfillment transitions
-- ---------------------------------------------------------------------------

-- Move a paid order along its fulfillment path.
--
-- Change from the original: it accepted ANY target status, so a COMPLETED
-- order could be moved back to UNFULFILLED, and an unpaid order could be set
-- to CANCELLED without its stock being released. Here only the forward moves
-- below are allowed. Cancelling an unpaid order is cancel_order's job.
create or replace function set_fulfillment(
  p_order_id uuid,
  p_status   fulfillment_status,
  p_note     text default null
)
returns void
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_payment     payment_status;
  v_fulfillment fulfillment_status;
begin
  perform assert_can_manage_orders();

  select payment, fulfillment into v_payment, v_fulfillment
    from orders where id = p_order_id
     for update;

  if v_payment is null then
    raise exception 'Order % not found', p_order_id
      using errcode = 'no_data_found';
  end if;

  if v_payment <> 'PAID' then
    raise exception 'Cannot change fulfillment before payment is confirmed (payment is %)', v_payment
      using errcode = 'object_not_in_prerequisite_state';
  end if;

  if v_fulfillment = p_status then
    return;                                  -- idempotent
  end if;

  -- The allowed moves. Anything not listed is refused.
  if (v_fulfillment, p_status) not in (
       ('UNFULFILLED'::fulfillment_status,      'READY_FOR_PICKUP'::fulfillment_status),
       ('READY_FOR_PICKUP'::fulfillment_status, 'COMPLETED'::fulfillment_status)
     ) then
    raise exception 'Cannot move fulfillment from % to %', v_fulfillment, p_status
      using errcode = 'object_not_in_prerequisite_state';
  end if;

  update orders set fulfillment = p_status where id = p_order_id;

  insert into order_events (order_id, actor_admin_id, event_type, old_status, new_status, note)
  values (p_order_id, current_app_user_id(), 'FULFILLMENT_CHANGED',
          v_fulfillment::text, p_status::text, p_note);
end;
$$;
