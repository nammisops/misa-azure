-- 003_rls.sql: row level security and grants for the app role
--
-- Two layers decide what the API (connected as misa_app) can do:
--
--   1. GRANTs decide which tables and functions misa_app can touch at all.
--      It gets SELECT only. Every change goes through a function in
--      002_functions.sql, so state, stock and audit trail change together.
--
--   2. RLS policies decide which ROWS those SELECTs return.
--      Anyone may see active products; only staff see orders.
--
-- Why RLS still matters here: in the original Supabase app, browsers talked
-- to the database directly, so RLS was the front door. On Azure the API is the
-- front door and the database isn't exposed to the internet. RLS becomes
-- defence in depth: a bug in an API endpoint still can't leak orders to a
-- caller who isn't staff.
--
-- Two roles skip RLS entirely, which is why the API must never use them:
--   * misaadmin has the BYPASSRLS attribute on Azure (check with \du)
--   * the owner of a table skips its policies by default
-- misa_app is neither, so every policy below applies to it.

-- ---------------------------------------------------------------------------
-- Turn RLS on
-- ---------------------------------------------------------------------------
-- With RLS on and no matching policy, a SELECT returns zero rows. Tables
-- start locked and each policy opens one specific door.

alter table app_users    enable row level security;
alter table admin_users  enable row level security;
alter table products     enable row level security;
alter table variants     enable row level security;
alter table inventory    enable row level security;
alter table orders       enable row level security;
alter table order_items  enable row level security;
alter table order_events enable row level security;

-- ---------------------------------------------------------------------------
-- Catalog: anyone sees active items; staff see everything
-- ---------------------------------------------------------------------------

create policy products_read on products
  for select to misa_app
  using (active or is_admin());

create policy variants_read on variants
  for select to misa_app
  using (
    is_admin()
    or (active and exists (select 1 from products p where p.id = product_id and p.active))
  );

-- Stock counts are public so a storefront can show "3 left". No personal data.
create policy inventory_read on inventory
  for select to misa_app
  using (
    is_admin()
    or exists (
      select 1 from variants v join products p on p.id = v.product_id
       where v.id = variant_id and v.active and p.active
    )
  );

-- ---------------------------------------------------------------------------
-- Orders: staff only
-- ---------------------------------------------------------------------------
-- Orders hold names, emails and phone numbers. There is deliberately no
-- policy for anyone who isn't staff: without a user, these return zero rows.

create policy orders_read on orders
  for select to misa_app
  using (is_admin());

create policy order_items_read on order_items
  for select to misa_app
  using (is_admin());

create policy order_events_read on order_events
  for select to misa_app
  using (is_admin());

-- ---------------------------------------------------------------------------
-- Users: yourself, or everyone if you're staff
-- ---------------------------------------------------------------------------

create policy app_users_read on app_users
  for select to misa_app
  using (id = current_app_user_id() or is_admin());

create policy admin_users_read on admin_users
  for select to misa_app
  using (user_id = current_app_user_id() or is_admin());

-- ---------------------------------------------------------------------------
-- Grants
-- ---------------------------------------------------------------------------

-- Read access. RLS above filters the rows.
grant select on
  app_users, admin_users, products, variants, inventory,
  orders, order_items, order_events
to misa_app;

-- No INSERT, UPDATE or DELETE on anything. Even staff can't run
-- `update orders set payment = 'PAID'` directly: that would skip the stock
-- deduction and the audit trail. They have to call confirm_payment().

-- Functions the API calls.
grant execute on function create_order(text, text, text, text, jsonb, integer) to misa_app;
grant execute on function confirm_payment(uuid, text)                            to misa_app;
grant execute on function reject_payment(uuid, text)                             to misa_app;
grant execute on function cancel_order(uuid, text)                               to misa_app;
grant execute on function set_fulfillment(uuid, fulfillment_status, text)        to misa_app;
grant execute on function variant_available(uuid)                                to misa_app;

-- Called by the RLS policies above, which run as misa_app, so it needs them.
grant execute on function current_app_user_id()           to misa_app;
grant execute on function is_admin()                      to misa_app;
grant execute on function is_admin_with_role(admin_role[]) to misa_app;

-- Deliberately NOT granted: reserve_variant, release_variant, commit_variant,
-- assert_can_manage_orders. They're only called from inside the SECURITY
-- DEFINER functions above, which run as misaadmin and don't need a grant.
-- If misa_app could call release_variant() directly, it could free stock held
-- by someone else's order.
