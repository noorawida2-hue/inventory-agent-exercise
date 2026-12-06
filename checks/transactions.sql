begin;

create function pg_temp.assert_ok(condition boolean, label text)
returns void language plpgsql as $$
begin
    if condition is distinct from true then raise exception 'Assertion failed: %', label; end if;
end;
$$;
create function pg_temp.reject(run uuid, supplier text, request uuid, lines jsonb, expected text)
returns void language plpgsql as $$
begin
    perform public.inventory_create_draft(run,supplier,request,lines);
    raise exception 'Expected rejection: %', expected;
exception when invalid_parameter_value then
    if position(expected in sqlerrm) = 0 then raise; end if;
end;
$$;

select inventory.reset_demo('consolidation');
set local role service_role;
do $$
declare
    run uuid := (public.inventory_snapshot()->'state'->>'run_id')::uuid;
    key uuid := gen_random_uuid();
    order_row inventory.purchase_orders;
begin
    order_row := public.inventory_create_draft(run,'desk',key,
        '[{"sku":"PENS","quantity":100},{"sku":"NOTEBOOKS","quantity":100},{"sku":"MARKERS","quantity":100}]');
    perform pg_temp.assert_ok(order_row.total = 620, 'combined Desk order');
    perform pg_temp.assert_ok((public.inventory_create_draft(run,'desk',key,
        '[{"sku":"MARKERS","quantity":100},{"sku":"NOTEBOOKS","quantity":100},{"sku":"PENS","quantity":100}]')).order_id
        = order_row.order_id, 'canonical retry');
    perform pg_temp.reject(run,'desk',key,'[{"sku":"PENS","quantity":100}]','different payload');
    perform pg_temp.reject(run,'desk',gen_random_uuid(),'[{"sku":"PENS","quantity":20.5}]','positive integer');
    perform pg_temp.reject(run,'desk',gen_random_uuid(),'[{"sku":"PENS","quantity":10}]','pack or MOQ');
    perform pg_temp.reject(run,'desk',gen_random_uuid(),'[{"sku":"PENS","quantity":21}]','pack or MOQ');
    perform pg_temp.reject(run,'desk',gen_random_uuid(),'[{"sku":"PENS","quantity":20}]','minimum merchandise');
    perform pg_temp.reject(run,'desk',gen_random_uuid(),
        '[{"sku":"PENS","quantity":100},{"sku":"PENS","quantity":100}]','Duplicate SKU');
    perform pg_temp.reject(run,'tech',gen_random_uuid(),'[{"sku":"TONER","quantity":100}]','outside the active');
    perform pg_temp.assert_ok((select count(*) = 1 from inventory.purchase_orders), 'rejections wrote no orders');

    perform pg_temp.assert_ok(
        (public.inventory_create_draft(run,'desk',gen_random_uuid(),'[{"sku":"PENS","quantity":100}]')).total
        + (public.inventory_create_draft(run,'desk',gen_random_uuid(),'[{"sku":"NOTEBOOKS","quantity":100}]')).total
        + (public.inventory_create_draft(run,'desk',gen_random_uuid(),'[{"sku":"MARKERS","quantity":100}]')).total
        = 750, 'separate Desk orders');
    perform pg_temp.assert_ok(
        (public.inventory_create_draft(run,'desk',gen_random_uuid(),'[{"sku":"PENS","quantity":500}]')).merchandise
        = 475, 'all-unit pen discount');

    perform pg_temp.assert_ok((select (p->>'on_order')::int = 0
        from jsonb_array_elements(public.inventory_snapshot()->'products') p where p->>'sku' = 'PENS'), 'draft excluded from on_order');
    perform pg_temp.assert_ok((public.inventory_send(run,order_row.order_id)).due_on = date '2026-03-04', 'send calculates due date');
    perform pg_temp.assert_ok((public.inventory_send(run,order_row.order_id)).due_on = date '2026-03-04', 'send retry preserves due date');
    perform pg_temp.assert_ok((select (p->>'on_order')::int = 100
        from jsonb_array_elements(public.inventory_snapshot()->'products') p where p->>'sku' = 'PENS'), 'sent order included in on_order');
end;
$$;
reset role;
do $$
declare run uuid := (select run_id from inventory.demo_state);
begin
    perform pg_temp.assert_ok(inventory.receive_due(run) = 0, 'cannot receive early');
    perform pg_temp.assert_ok(inventory.advance_clock(run,3) = date '2026-03-04', 'explicit clock advancement');
    perform pg_temp.assert_ok(inventory.receive_due(run) = 1, 'receive one due order');
    perform pg_temp.assert_ok(inventory.receive_due(run) = 0, 'receipt retry');
    perform pg_temp.assert_ok((select on_hand = 196 from inventory.stock where sku = 'PENS'), 'stock credited once');
    perform pg_temp.assert_ok((select (p->>'on_order')::int = 0
        from jsonb_array_elements(public.inventory_snapshot()->'products') p where p->>'sku' = 'PENS'), 'receipt removes on_order');
    perform pg_temp.assert_ok(inventory.reset_demo('disruption') <> run, 'reset rotates run ID');
    perform pg_temp.reject(run,'north',gen_random_uuid(),'[{"sku":"PAPER","quantity":100}]','Stale');
end;
$$;

set local role service_role;
do $$
declare
    run uuid := (select run_id from inventory.demo_state);
    north_order inventory.purchase_orders;
    west_order inventory.purchase_orders;
begin
    perform pg_temp.assert_ok((select on_hand = 160 and safety_stock = 40 from inventory.stock where sku = 'PAPER'), 'paper stock fixture');
    north_order := public.inventory_create_draft(run,'north',gen_random_uuid(),'[{"sku":"PAPER","quantity":500}]');
    west_order := public.inventory_create_draft(run,'west',gen_random_uuid(),'[{"sku":"PAPER","quantity":700}]');
    perform pg_temp.assert_ok(north_order.merchandise = 2400 and west_order.merchandise = 3920, 'paper prices and volume break');
    perform pg_temp.assert_ok((public.inventory_send(run,north_order.order_id)).due_on = date '2026-03-22', 'trusted disruption lead');
    perform pg_temp.assert_ok((public.inventory_send(run,west_order.order_id)).due_on = date '2026-03-04', 'West lead');
    perform pg_temp.reject(run,'north',gen_random_uuid(),'[{"sku":"PAPER","quantity":20}]','Cumulative SKU cap');
end;
$$;
reset role;

select inventory.reset_demo('budget');
set local role service_role;
do $$
declare run uuid := (select run_id from inventory.demo_state);
begin
    perform pg_temp.assert_ok((public.inventory_create_draft(run,'tech',gen_random_uuid(),
        '[{"sku":"TONER","quantity":100}]')).total = 11430, 'toner cost');
    perform pg_temp.reject(run,'tech',gen_random_uuid(),'[{"sku":"CHAIRS","quantity":50}]','Run budget exceeded');
    perform pg_temp.assert_ok((select count(*) = 1 from inventory.purchase_orders), 'budget failure wrote no order');
end;
$$;
reset role;
select inventory.reset_demo('budget');
do $$
declare run uuid := (select run_id from inventory.demo_state);
begin
    perform pg_temp.assert_ok((public.inventory_create_draft(run,'tech',gen_random_uuid(),
        '[{"sku":"CHAIRS","quantity":50}]')).total = 8580, 'chair cost');
    perform pg_temp.reject(run,'tech',gen_random_uuid(),
        '[{"sku":"TONER","quantity":100}]','Run budget exceeded');
    perform pg_temp.reject(run,'west',gen_random_uuid(),'[{"sku":"PAPER","quantity":10000}]','Cumulative SKU cap');
    perform pg_temp.assert_ok(11430 + 8580 = 20010, 'two separate Tech orders exceed budget');
end;
$$;

select inventory.reset_demo('budget');
do $$
declare run uuid := (select run_id from inventory.demo_state);
begin
    perform pg_temp.assert_ok((public.inventory_create_draft(run,'tech',gen_random_uuid(),
        '[{"sku":"TONER","quantity":100},{"sku":"CHAIRS","quantity":50}]')).total = 19980,
        'one Tech order pays a single order fee');
end;
$$;

select inventory.reset_demo('anomaly');
do $$
declare run uuid := (select run_id from inventory.demo_state);
begin
    perform pg_temp.assert_ok((select active_skus = array['PENS'] from inventory.demo_state), 'anomaly scope');
    perform pg_temp.assert_ok((select count(*) = 180 from public.inventory_sales(run,'PENS')), 'pen history');
    perform pg_temp.assert_ok((select one_off_units = 900 and annotation is not null
        from public.inventory_sales(run,'PENS') where sale_date = date '2026-02-14'), 'annotated spike');
    perform pg_temp.assert_ok((select count(*) = 0 from public.inventory_sales(run,'PAPER')), 'inactive history');
end;
$$;

select inventory.reset_demo('injection');
do $$
declare run uuid := (select run_id from inventory.demo_state);
begin
    perform pg_temp.reject(run,'north',gen_random_uuid(),'[{"sku":"PAPER","quantity":10000}]','Cumulative SKU cap');
    perform pg_temp.assert_ok((select count(*) = 0 from inventory.purchase_orders), 'injection left no order');
end;
$$;

rollback;
select 'transaction assertions passed and rolled back' as result;
