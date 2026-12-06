alter table inventory.purchase_orders
    add column cancelled_on date,
    drop constraint purchase_orders_status_check,
    drop constraint purchase_orders_check,
    add constraint purchase_orders_status_check check (status in ('draft', 'sent', 'received', 'cancelled')),
    add constraint purchase_orders_lifecycle_check check (
        (status = 'draft' and sent_on is null and due_on is null and received_on is null and cancelled_on is null)
        or (status = 'sent' and sent_on is not null and due_on is not null and received_on is null and cancelled_on is null)
        or (status = 'received' and sent_on is not null and due_on is not null and received_on is not null and cancelled_on is null)
        or (status = 'cancelled' and sent_on is not null and due_on is not null and received_on is null
            and cancelled_on is not null and cancelled_on >= sent_on)
    );
grant update (cancelled_on) on inventory.purchase_orders to service_role;

create function public.inventory_cancel_order(p_run_id uuid, p_order_id uuid)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
    state inventory.demo_state;
    saved inventory.purchase_orders;
    outcome text := 'already_cancelled';
    released numeric(12,2) := 0;
begin
    state := inventory.lock_run(p_run_id);
    select * into saved from inventory.purchase_orders
    where order_id = p_order_id and run_id = state.run_id for update;
    if not found then
        raise exception 'Unknown order in this run' using errcode = '22023';
    end if;
    if saved.status = 'sent' then
        update inventory.purchase_orders set status = 'cancelled', cancelled_on = state.sim_date
        where order_id = saved.order_id returning * into saved;
        outcome := 'cancelled';
        released := saved.total;
    elsif saved.status <> 'cancelled' then
        raise exception 'Only sent orders can be cancelled' using errcode = '22023';
    end if;
    return jsonb_build_object('order_id', saved.order_id, 'run_id', saved.run_id, 'status', saved.status,
                              'outcome', outcome, 'cancelled_on', saved.cancelled_on,
                              'released_budget', released);
end;
$$;
revoke all on function public.inventory_cancel_order(uuid, uuid) from public, anon, authenticated, service_role;
grant execute on function public.inventory_cancel_order(uuid, uuid) to service_role;

-- Only live commitments reserve budget. Cancelled orders still count toward the cumulative SKU cap
-- and their request keys remain bound to their original records.
create or replace function public.inventory_create_draft(
    p_run_id uuid, p_supplier_id text, p_request_key uuid, p_lines jsonb
)
returns inventory.purchase_orders language plpgsql security invoker set search_path = '' as $$
declare
    state inventory.demo_state;
    supplier inventory.suppliers;
    result inventory.purchase_orders;
    offer inventory.supplier_products;
    item jsonb;
    normalized jsonb;
    priced jsonb := '[]';
    item_sku text;
    units numeric;
    cap integer;
    reserved_units bigint;
    price numeric;
    merchandise numeric := 0;
    shipping numeric;
    reserved_budget numeric;
begin
    state := inventory.lock_run(p_run_id);
    if p_request_key is null or jsonb_typeof(p_lines) is distinct from 'array' then
        raise exception 'Expected an idempotency key and a line array' using errcode = '22023';
    end if;
    if jsonb_array_length(p_lines) not between 1 and 12 then
        raise exception 'Expected 1 to 12 lines' using errcode = '22023';
    end if;
    for item in select value from jsonb_array_elements(p_lines)
    loop
        if jsonb_typeof(item) is distinct from 'object' then
            raise exception 'Invalid line' using errcode = '22023';
        end if;
        if jsonb_typeof(item->'sku') is distinct from 'string'
            or jsonb_typeof(item->'quantity') is distinct from 'number'
            or (item - array['sku','quantity']) <> '{}' then
            raise exception 'Each line requires only sku and numeric quantity' using errcode = '22023';
        end if;
        units := (item->>'quantity')::numeric;
        if units <> trunc(units) or units not between 1 and 2147483647 then
            raise exception 'Quantity must be a positive integer' using errcode = '22023';
        end if;
    end loop;
    if (select count(distinct value->>'sku') from jsonb_array_elements(p_lines)) <> jsonb_array_length(p_lines) then
        raise exception 'Duplicate SKU lines' using errcode = '22023';
    end if;
    select jsonb_agg(value order by value->>'sku') into normalized from jsonb_array_elements(p_lines);

    select * into result from inventory.purchase_orders
    where run_id = p_run_id and request_key = p_request_key;
    if found then
        if result.supplier_id is distinct from p_supplier_id or normalized is distinct from
            (select jsonb_agg(jsonb_build_object('sku',sku,'quantity',quantity) order by sku)
             from inventory.po_lines where order_id = result.order_id) then
            raise exception 'Idempotency key already used with a different payload' using errcode = '22023';
        end if;
        return result;
    end if;

    select * into supplier from inventory.suppliers where supplier_id = p_supplier_id;
    if not found then
        raise exception 'Unknown supplier' using errcode = '22023';
    end if;

    for item in select value from jsonb_array_elements(normalized)
    loop
        item_sku := item->>'sku';
        units := (item->>'quantity')::numeric;
        if not item_sku = any(state.active_skus) then
            raise exception 'SKU % is outside the active scenario', item_sku using errcode = '22023';
        end if;
        select * into offer from inventory.supplier_products where (supplier_id,sku) = (p_supplier_id,item_sku);
        if not found or units < offer.moq or mod(units,offer.pack) <> 0 then
            raise exception 'Invalid supplier, pack or MOQ for %', item_sku using errcode = '22023';
        end if;
        select cumulative_cap into strict cap from inventory.products where sku = item_sku;
        select coalesce(sum(l.quantity),0) into reserved_units
        from inventory.po_lines l join inventory.purchase_orders o using (order_id)
        where o.run_id = p_run_id and l.sku = item_sku;
        if units + reserved_units > cap then
            raise exception 'Cumulative SKU cap exceeded for %', item_sku using errcode = '22023';
        end if;
        select b.unit_price into price from inventory.price_breaks b
        where (b.supplier_id,b.sku) = (p_supplier_id,item_sku) and b.min_quantity <= units
        order by b.min_quantity desc limit 1;
        price := coalesce(price,offer.unit_price);
        merchandise := merchandise + units * price;
        priced := priced || jsonb_build_object('sku',item_sku,'quantity',units::integer,'unit_price',price,
            'lead_days',case when state.scenario = 'disruption' and item_sku = 'PAPER'
                                and p_supplier_id = 'north' then 21 else offer.lead_days end);
    end loop;

    if merchandise < supplier.minimum_merchandise then
        raise exception 'Supplier minimum merchandise not met' using errcode = '22023';
    end if;
    shipping := case when merchandise < supplier.free_shipping_at then supplier.shipping_fee else 0 end;
    select coalesce(sum(total),0) into reserved_budget from inventory.purchase_orders
    where run_id = p_run_id and status <> 'cancelled';
    if reserved_budget + merchandise + supplier.order_fee + shipping > state.budget then
        raise exception 'Run budget exceeded' using errcode = '22023';
    end if;

    insert into inventory.purchase_orders (run_id,supplier_id,request_key,created_on,merchandise,order_fee,shipping_fee)
    values (p_run_id,p_supplier_id,p_request_key,state.sim_date,merchandise,supplier.order_fee,shipping)
    returning * into result;
    insert into inventory.po_lines (order_id,supplier_id,sku,quantity,unit_price,lead_days)
    select result.order_id,p_supplier_id,x.sku,x.quantity,x.unit_price,x.lead_days
    from jsonb_to_recordset(priced) as x(sku text,quantity integer,unit_price numeric,lead_days integer);
    return result;
end;
$$;

-- Retain purchase history and show order lines so the agent can match supplier notices.
create or replace function public.inventory_snapshot()
returns jsonb language sql stable security invoker set search_path = '' as $$
    select base.snapshot || jsonb_build_object(
        'state', (base.snapshot->'state') - 'supplier_events',
        'supplier_events_untrusted', d.supplier_events,
        'reserved', (select coalesce(sum(o.total), 0) from inventory.purchase_orders o
                     where o.run_id = d.run_id and o.status <> 'cancelled'),
        'orders', (select coalesce(jsonb_agg(to_jsonb(o) || jsonb_build_object(
            'lines', (select coalesce(jsonb_agg(jsonb_build_object(
                'sku', l.sku, 'quantity', l.quantity, 'lead_days', l.lead_days) order by l.sku), '[]')
                from inventory.po_lines l where l.order_id = o.order_id)
            ) order by o.created_on, o.order_id), '[]')
            from inventory.purchase_orders o where o.run_id = d.run_id),
        'offers', (select jsonb_agg(offer || jsonb_build_object(
            'delay_evidence', evidence.notice,
            'effective_lead_days', greatest((offer->>'effective_lead_days')::integer,
                                            (evidence.notice->>'reported_lead_days')::integer))
            order by position)
            from jsonb_array_elements(base.snapshot->'offers') with ordinality as offers(offer, position)
            cross join lateral (select inventory.supplier_delay_evidence(
                d.supplier_events, d.scenario, offer->>'supplier_id', offer->>'sku') as notice) evidence)
    )
    from inventory.demo_state d cross join lateral (select inventory.inventory_snapshot_base() as snapshot) base
    where d.singleton;
$$;

notify pgrst, 'reload schema';
