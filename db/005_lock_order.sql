-- 005_lock_order.sql: lock inventory rows in one fixed order everywhere
--
-- Found by tests/test_concurrency.py (scenario D, Phase 5). confirm_payment,
-- reject_payment and cancel_order loop over an order's items and update each
-- inventory row, which locks it until the transaction ends. The loop had no
-- ORDER BY, so it followed the order of the buyer's cart. Two transactions
-- could then lock the same rows in opposite orders:
--
--   cancel order A [SHIRT-M, CAP]:  locks SHIRT-M ... waits for CAP
--   cancel order B [CAP, SHIRT-M]:  locks CAP     ... waits for SHIRT-M
--
-- Neither can finish: a deadlock. Postgres notices after deadlock_timeout
-- (1 s) and kills one of them with SQLSTATE 40P01. The data stays correct
-- (the victim is rolled back completely), but that staff member's click
-- fails. A checkout (create_order) racing a transition could deadlock the
-- same way. Before this fix, 31 of 50 transitions and 8 of 20 checkouts in
-- scenario D failed this way.
--
-- The fix is the rule create_order already follows (see 002): every
-- transaction that locks several inventory rows locks them in variant_id
-- order. With one global order, no transaction can hold a row that another
-- transaction "earlier" in the order still needs, so no cycle can form.
--
-- The bodies below are copied from 004_error_codes.sql. The only change is
-- the ORDER BY in each item loop. As with 004, CREATE OR REPLACE keeps each
-- function's owner and grants. From now on these are the current definitions
-- of these three functions.
--
-- Run as misaadmin, after 001-004.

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
     order by variant_id                     -- same lock order as create_order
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
     order by variant_id                     -- same lock order as create_order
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
     order by variant_id                     -- same lock order as create_order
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
