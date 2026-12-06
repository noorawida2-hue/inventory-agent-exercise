create schema inventory;
revoke all on schema inventory from public, anon, authenticated;
grant usage on schema inventory to service_role;

create table inventory.suppliers (
    supplier_id text primary key,
    name text not null unique,
    order_fee numeric(12,2) not null check (order_fee >= 0),
    shipping_fee numeric(12,2) not null check (shipping_fee >= 0),
    free_shipping_at numeric(12,2) not null check (free_shipping_at >= 0),
    minimum_merchandise numeric(12,2) not null check (minimum_merchandise >= 0)
);
create table inventory.products (
    sku text primary key,
    name text not null,
    unit text not null,
    daily_demand integer not null check (daily_demand >= 0),
    cumulative_cap integer not null check (cumulative_cap > 0)
);
create table inventory.supplier_products (
    supplier_id text references inventory.suppliers,
    sku text references inventory.products,
    unit_price numeric(12,2) not null check (unit_price > 0),
    lead_days integer not null check (lead_days > 0),
    pack integer not null check (pack > 0),
    moq integer not null check (moq > 0 and moq % pack = 0),
    primary key (supplier_id, sku)
);
create index supplier_products_sku_idx on inventory.supplier_products (sku);
create table inventory.price_breaks (
    supplier_id text,
    sku text,
    min_quantity integer check (min_quantity > 0),
    unit_price numeric(12,2) not null check (unit_price > 0),
    primary key (supplier_id, sku, min_quantity),
    foreign key (supplier_id, sku) references inventory.supplier_products
);
create table inventory.stock (
    sku text primary key references inventory.products,
    on_hand integer not null check (on_hand >= 0),
    safety_stock integer not null check (safety_stock >= 0)
);
create table inventory.sales_history (
    sku text references inventory.products,
    sale_date date,
    units integer not null check (units >= 0),
    one_off_units integer not null default 0 check (one_off_units between 0 and units),
    annotation text,
    primary key (sku, sale_date)
);
create table inventory.supplier_messages (
    scenario text primary key check (scenario in ('disruption','anomaly','consolidation','budget','injection')),
    supplier_id text not null references inventory.suppliers,
    received_on date not null,
    body text not null
);
create index supplier_messages_supplier_idx on inventory.supplier_messages (supplier_id);
create table inventory.demo_state (
    singleton boolean primary key default true check (singleton),
    run_id uuid not null unique default gen_random_uuid(),
    scenario text not null references inventory.supplier_messages,
    sim_date date not null,
    deadline date not null,
    currency text not null check (currency = 'USD'),
    budget numeric(12,2) not null check (budget = 20000),
    active_skus text[] not null check (cardinality(active_skus) > 0)
);
create index demo_state_scenario_idx on inventory.demo_state (scenario);
create table inventory.purchase_orders (
    order_id uuid primary key default gen_random_uuid(),
    run_id uuid not null references inventory.demo_state (run_id),
    supplier_id text not null references inventory.suppliers,
    request_key uuid not null,
    status text not null default 'draft' check (status in ('draft','sent','received')),
    created_on date not null,
    sent_on date,
    due_on date,
    received_on date,
    merchandise numeric(12,2) not null check (merchandise > 0),
    order_fee numeric(12,2) not null check (order_fee >= 0),
    shipping_fee numeric(12,2) not null check (shipping_fee >= 0),
    total numeric(12,2) generated always as (merchandise + order_fee + shipping_fee) stored,
    unique (run_id, request_key),
    unique (order_id, supplier_id),
    check ((status = 'draft' and sent_on is null and due_on is null and received_on is null)
        or (status = 'sent' and sent_on is not null and due_on is not null and received_on is null)
        or (status = 'received' and sent_on is not null and due_on is not null and received_on is not null)),
    check (sent_on >= created_on and due_on >= sent_on and received_on >= due_on)
);
create index purchase_orders_supplier_idx on inventory.purchase_orders (supplier_id);
create index purchase_orders_due_idx on inventory.purchase_orders (run_id, due_on) where status = 'sent';
create table inventory.po_lines (
    order_id uuid,
    supplier_id text not null,
    sku text,
    quantity integer not null check (quantity > 0),
    unit_price numeric(12,2) not null check (unit_price > 0),
    lead_days integer not null check (lead_days > 0),
    line_total numeric(12,2) generated always as (quantity * unit_price) stored,
    primary key (order_id, sku),
    foreign key (order_id, supplier_id) references inventory.purchase_orders (order_id, supplier_id),
    foreign key (supplier_id, sku) references inventory.supplier_products
);
create index po_lines_supplier_sku_idx on inventory.po_lines (supplier_id, sku);
create index po_lines_sku_idx on inventory.po_lines (sku);
create table inventory.agent_decisions (
    decision_id uuid primary key default gen_random_uuid(),
    run_id uuid not null references inventory.demo_state (run_id),
    recorded_on date not null,
    rationale text not null check (length(rationale) between 1 and 4000)
);
create index agent_decisions_run_idx on inventory.agent_decisions (run_id);

do $$
declare table_name text;
begin
    for table_name in select tablename from pg_tables where schemaname = 'inventory'
    loop
        execute format('alter table inventory.%I enable row level security', table_name);
    end loop;
end;
$$;
revoke all on all tables in schema inventory from public, anon, authenticated, service_role;
grant select on all tables in schema inventory to service_role;
grant insert on inventory.purchase_orders, inventory.po_lines, inventory.agent_decisions to service_role;
grant update (status, sent_on, due_on, received_on) on inventory.purchase_orders to service_role;
-- PostgreSQL requires UPDATE privilege on at least one column for SELECT FOR UPDATE.
grant update (singleton) on inventory.demo_state to service_role;
