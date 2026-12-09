-- demo/no_row_lock.sql: Scenario E. Deliberately BROKEN. Local compose only.
--
-- Re-creates confirm_payment, reject_payment and cancel_order exactly as in
-- 005_lock_order.sql, minus one thing: the FOR UPDATE on the order row. The
-- point is to watch tests/test_concurrency.py catch what that lock prevents.
--
-- What goes wrong without it (Postgres's default READ COMMITTED isolation):
--
--   T1: select payment ... -> SUBMITTED
--   T2: select payment ... -> SUBMITTED      (T1 hasn't committed yet)
--   T1: deduct stock, set PAID, commit
--   T2: deduct stock again, set PAID again, commit
--
-- Both callers checked the status before either changed it, so both act.
-- The inventory UPDATE does make T2 wait for T1, but after the wait Postgres
-- only re-checks the UPDATE's own WHERE clause (variant_id = ...), which
-- still matches. Nothing re-checks the order's status. Only the order row
-- lock forces T2 to read the status after T1 is done.
--
-- What should then fail: scenario A (stock moves more than once, duplicate
-- events) and scenario B (two different actions both "win" one order). C and
-- D should still pass: create_order doesn't use these functions, and D never
-- sends two requests for the same order.
--
-- Run it only inside the compose database container:
--   docker compose exec db psql -U misaadmin -d misa -v local_demo=1 -f /migrations/demo/no_row_lock.sql
-- Undo it:
--   docker compose exec db psql -U misaadmin -d misa -q -f /migrations/005_lock_order.sql
-- (or `docker compose down -v`, which rebuilds the database from the migrations)
--
-- Not part of the migrations: docker/initdb/01_misa.sh and Azure never load it.

\set ON_ERROR_STOP on

-- Guard 1: you have to say you mean it.
\if :{?local_demo}
\else
  \echo 'Refusing to run: this file breaks the order functions on purpose.'
  \echo 'It is for the local compose database only. See the header for the command.'
  \quit
\endif

-- Guard 2: only over a Unix socket, i.e. psql running inside the db container.
-- A connection over TCP (Azure, or even compose via localhost:5433) has a
-- server address and is refused.
do $$
begin
  if inet_server_addr() is not null then
    raise exception 'Refusing to run over TCP (server %). Use docker compose exec db psql ...',
      inet_server_addr();
  end if;
end;
$$;

begin;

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
    from orders where id = p_order_id;
     -- DEMO: no FOR UPDATE. Every caller reads the status without waiting.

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
    from orders where id = p_order_id;
     -- DEMO: no FOR UPDATE. Every caller reads the status without waiting.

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
    from orders where id = p_order_id;
     -- DEMO: no FOR UPDATE. Every caller reads the status without waiting.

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

commit;
