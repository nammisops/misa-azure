-- seed_dev.sql: test data for development only. Never run against real data.
--
-- Fixed ids so they're easy to type while testing by hand.
-- Run as misaadmin, after 001–003.

insert into app_users (id, email) values
  ('00000000-0000-0000-0000-00000000a001', 'admin@example.com'),
  ('00000000-0000-0000-0000-00000000a002', 'officer@example.com'),
  ('00000000-0000-0000-0000-00000000a003', 'viewer@example.com');

insert into admin_users (user_id, role, display_name) values
  ('00000000-0000-0000-0000-00000000a001', 'ADMIN',         'Test Admin'),
  ('00000000-0000-0000-0000-00000000a002', 'MERCH_OFFICER', 'Test Officer'),
  ('00000000-0000-0000-0000-00000000a003', 'VIEWER',        'Test Viewer');

insert into products (id, slug, title, price_centavos, active) values
  ('00000000-0000-0000-0000-0000000000b1', 'org-shirt',  'Org Shirt',  45000, true),
  ('00000000-0000-0000-0000-0000000000b2', 'org-cap',    'Org Cap',    30000, true),
  ('00000000-0000-0000-0000-0000000000b3', 'old-lanyard','Old Lanyard', 8000, false);

-- Inserting a variant creates its inventory row automatically (trigger in 001).
insert into variants (id, product_id, sku, options, price_centavos) values
  ('00000000-0000-0000-0000-0000000000c1', '00000000-0000-0000-0000-0000000000b1', 'SHIRT-M',  '{"Size":"M"}',  null),
  ('00000000-0000-0000-0000-0000000000c2', '00000000-0000-0000-0000-0000000000b1', 'SHIRT-XL', '{"Size":"XL"}', 50000),
  ('00000000-0000-0000-0000-0000000000c3', '00000000-0000-0000-0000-0000000000b2', 'CAP',      '{}',            null),
  ('00000000-0000-0000-0000-0000000000c4', '00000000-0000-0000-0000-0000000000b3', 'LANYARD',  '{}',            null);

update inventory set on_hand = 20 where variant_id = '00000000-0000-0000-0000-0000000000c1';
update inventory set on_hand = 5  where variant_id = '00000000-0000-0000-0000-0000000000c2';
update inventory set on_hand = 10 where variant_id = '00000000-0000-0000-0000-0000000000c3';
update inventory set on_hand = 50 where variant_id = '00000000-0000-0000-0000-0000000000c4';
