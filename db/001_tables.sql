-- 001_tables.sql: types, tables and table-level triggers
--
-- A trimmed port of MISA's order system from Supabase to plain PostgreSQL 17
-- (Azure Database for PostgreSQL – Flexible Server).
--
-- In scope:      catalog, inventory, orders and their audit trail.
-- Out of scope:  bundles, pre-orders, on-site sales, emails, file storage,
--                dashboards. Those stay in the original MISA app.
--
-- Run as the admin role (misaadmin). That role owns every object created here.
--
-- Conventions:
--   * Money is integer centavos. Never floats.
--   * Stock lives on the variant (the SKU), never on the product.

-- No extensions needed: gen_random_uuid() is built into Postgres 13+.

-- Postgres lets EVERY role execute a new function by default (the grant goes
-- to PUBLIC). Turn that off before creating anything, so each function's
-- access has to be granted on purpose (see 003_rls.sql). Revoking from a
-- specific role later is not enough: it would still inherit through PUBLIC.
--
-- Note: no "IN SCHEMA public" here. Per-schema default privileges can only ADD
-- to the built-in defaults, never take away, so the IN SCHEMA form of this
-- revoke silently does nothing. Applies to functions created by the role
-- running this file (misaadmin).
alter default privileges revoke execute on functions from public;

-- ---------------------------------------------------------------------------
-- Types
-- ---------------------------------------------------------------------------

-- Payment and fulfillment are tracked separately, so "paid but not yet
-- collected" is a normal, reportable state.
create type payment_status as enum (
  'SUBMITTED',  -- placed with a GCash reference, waiting for staff review
  'PAID',       -- staff confirmed the payment
  'REJECTED',   -- staff rejected the proof
  'CANCELLED',  -- staff cancelled before payment was confirmed
  'REFUNDED'    -- reserved for later; no function sets it yet
);

-- The original had a PREPARING stage that was later retired. A fresh database
-- has no history that passed through it, so it is left out here.
create type fulfillment_status as enum (
  'UNFULFILLED',
  'READY_FOR_PICKUP',
  'COMPLETED',
  'CANCELLED'
);

create type admin_role as enum ('ADMIN', 'MERCH_OFFICER', 'VIEWER');

create type order_event_type as enum (
  'CONFIRMED',
  'REJECTED',
  'CANCELLED',
  'FULFILLMENT_CHANGED'
);

-- ---------------------------------------------------------------------------
-- Users
-- ---------------------------------------------------------------------------

-- Replaces Supabase's auth.users. Authentication itself happens in the API
-- layer; the database only needs a stable id to attach actions and roles to.
create table app_users (
  id         uuid primary key default gen_random_uuid(),
  email      text not null unique,
  created_at timestamptz not null default now()
);

-- Staff whitelist. A user who is not in this table is not staff.
create table admin_users (
  user_id      uuid primary key references app_users(id) on delete cascade,
  role         admin_role not null default 'MERCH_OFFICER',
  display_name text,
  created_at   timestamptz not null default now()
);

-- ---------------------------------------------------------------------------
-- Catalog
-- ---------------------------------------------------------------------------

create table products (
  id             uuid primary key default gen_random_uuid(),
  slug           text not null unique,
  title          text not null,
  description    text,
  -- Default price. A variant may override it.
  price_centavos integer not null check (price_centavos >= 0),
  -- Hidden products stay in the database so order history still resolves.
  active         boolean not null default false,
  sort_order     integer not null default 0,
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now()
);

create index products_active_idx on products (active, sort_order);

-- One row per purchasable SKU. Products without options still get exactly one
-- variant, so checkout and inventory only ever deal in variant ids.
create table variants (
  id             uuid primary key default gen_random_uuid(),
  product_id     uuid not null references products(id) on delete cascade,
  sku            text not null unique,
  options        jsonb not null default '{}'::jsonb,   -- e.g. {"Size": "M"}
  price_centavos integer check (price_centavos >= 0),  -- null = use product price
  active         boolean not null default true,
  created_at     timestamptz not null default now()
);

create index variants_product_idx on variants (product_id) where active;

-- ---------------------------------------------------------------------------
-- Inventory
-- ---------------------------------------------------------------------------

-- on_hand   = physical stock
-- reserved  = held for orders that are placed but not yet confirmed
-- available = on_hand - reserved
create table inventory (
  variant_id   uuid primary key references variants(id) on delete cascade,
  on_hand      integer not null default 0 check (on_hand >= 0),
  reserved     integer not null default 0 check (reserved >= 0),
  low_stock_at integer not null default 5,
  updated_at   timestamptz not null default now(),

  -- The last line of defence against overselling: whatever the application
  -- does, reservations can never exceed physical stock.
  constraint reserved_within_on_hand check (reserved <= on_hand)
);

-- Every variant gets an inventory row automatically. A variant without one
-- would be invisible to availability checks.
create function create_inventory_for_variant()
returns trigger
language plpgsql
as $$
begin
  insert into inventory (variant_id) values (new.id)
  on conflict (variant_id) do nothing;
  return new;
end;
$$;

create trigger variants_create_inventory
  after insert on variants
  for each row execute function create_inventory_for_variant();

-- ---------------------------------------------------------------------------
-- Orders
-- ---------------------------------------------------------------------------

create sequence order_number_seq start 1000;

create table orders (
  id             uuid primary key default gen_random_uuid(),
  -- Human-facing reference the buyer quotes, e.g. MISA-1042.
  order_no       text not null unique default 'MISA-' || nextval('order_number_seq'),

  customer_name  text not null,
  customer_email text not null,
  contact_no     text not null,

  -- Computed by create_order() from database prices, never from client input.
  subtotal_centavos integer not null check (subtotal_centavos >= 0),
  total_centavos    integer not null check (total_centavos >= 0),

  payment        payment_status     not null default 'SUBMITTED',
  fulfillment    fulfillment_status not null default 'UNFULFILLED',

  -- The GCash reference number the buyer typed at checkout. Required: there is
  -- no way to place an order without proof of payment.
  proof_ref      text not null check (trim(proof_ref) <> ''),

  -- Advisory: when an unreviewed order should be flagged as stale. Nothing
  -- expires automatically; releasing stock is always an explicit staff action.
  stale_after    timestamptz,

  verified_by    uuid references app_users(id),
  verified_at    timestamptz,
  reject_reason  text,

  notes          text,
  created_at     timestamptz not null default now(),
  updated_at     timestamptz not null default now()
);

create index orders_payment_idx     on orders (payment, created_at desc);
create index orders_fulfillment_idx on orders (fulfillment, created_at desc);
create index orders_email_idx       on orders (customer_email);
create index orders_stale_idx       on orders (stale_after) where payment = 'SUBMITTED';

-- A snapshot of what was bought. Titles and prices are copied in so later
-- catalog edits never rewrite order history.
create table order_items (
  id                  uuid primary key default gen_random_uuid(),
  order_id            uuid not null references orders(id) on delete cascade,
  variant_id          uuid references variants(id) on delete set null,
  product_title       text    not null,
  variant_options     jsonb   not null default '{}'::jsonb,
  sku                 text    not null,
  unit_price_centavos integer not null check (unit_price_centavos >= 0),
  quantity            integer not null check (quantity > 0),
  line_total_centavos integer not null check (line_total_centavos >= 0)
);

create index order_items_order_idx on order_items (order_id);

-- ---------------------------------------------------------------------------
-- Audit trail
-- ---------------------------------------------------------------------------

-- One row per staff action on an order. Written by the same function, in the
-- same transaction, as the action itself: if the action commits, so does its
-- audit row, and nothing can change an order without leaving one.
create table order_events (
  id             bigserial primary key,
  order_id       uuid not null references orders(id) on delete cascade,
  actor_admin_id uuid references app_users(id),
  event_type     order_event_type not null,
  -- Text rather than an enum, because this pair records both payment and
  -- fulfillment transitions. event_type says which.
  old_status     text,
  new_status     text,
  note           text,
  created_at     timestamptz not null default now()
);

create index order_events_order_idx on order_events (order_id, created_at desc);

-- ---------------------------------------------------------------------------
-- updated_at maintenance
-- ---------------------------------------------------------------------------

create function touch_updated_at()
returns trigger
language plpgsql
as $$
begin
  new.updated_at = now();
  return new;
end;
$$;

create trigger products_touch  before update on products
  for each row execute function touch_updated_at();
create trigger orders_touch    before update on orders
  for each row execute function touch_updated_at();
create trigger inventory_touch before update on inventory
  for each row execute function touch_updated_at();
