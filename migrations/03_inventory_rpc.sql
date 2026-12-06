create function inventory.lock_run(p_run_id uuid)
returns inventory.demo_state language plpgsql security invoker set search_path = '' as $$
declare state inventory.demo_state;
begin
    select * into state from inventory.demo_state where singleton for update;
    if not found or p_run_id is distinct from state.run_id then
        raise exception 'Stale or missing run_id' using errcode = '22023';
    end if;
    return state;
end;
$$;

create function public.inventory_snapshot()
returns jsonb language sql stable security invoker set search_path = '' as $$
    select jsonb_build_object(
        'state', to_jsonb(d) - 'singleton',
        'reserved', (select coalesce(sum(total),0) from inventory.purchase_orders where run_id = d.run_id),
        'products', (select jsonb_agg(to_jsonb(p) || to_jsonb(s) || jsonb_build_object(
            'on_order', (select coalesce(sum(l.quantity),0)
                        from inventory.po_lines l join inventory.purchase_orders o using (order_id)
                        where o.run_id = d.run_id and o.status = 'sent' and l.sku = p.sku),
            'reserved_units', (select coalesce(sum(l.quantity),0)
                        from inventory.po_lines l join inventory.purchase_orders o using (order_id)
                        where o.run_id = d.run_id and l.sku = p.sku)) order by p.sku)
            from inventory.products p join inventory.stock s using (sku) where p.sku = any(d.active_skus)),
        'offers', (select jsonb_agg(to_jsonb(sp) || to_jsonb(s) || jsonb_build_object(
            'effective_lead_days', case when d.scenario = 'disruption' and sp.sku = 'PAPER'
                                        and sp.supplier_id = 'north' then 21 else sp.lead_days end,
            'price_breaks', (select coalesce(jsonb_agg(jsonb_build_object(
                 'min_quantity', b.min_quantity, 'unit_price', b.unit_price) order by b.min_quantity),'[]')
                 from inventory.price_breaks b where (b.supplier_id,b.sku) = (sp.supplier_id,sp.sku)))
             order by sp.sku, sp.supplier_id)
             from inventory.supplier_products sp join inventory.suppliers s using (supplier_id)
             where sp.sku = any(d.active_skus)),
        'supplier_message_untrusted', (select to_jsonb(m) from inventory.supplier_messages m where m.scenario = d.scenario),
        'orders', (select coalesce(jsonb_agg(to_jsonb(o) order by o.created_on,o.order_id),'[]')
            from inventory.purchase_orders o where o.run_id = d.run_id)
    ) from inventory.demo_state d where d.singleton;
$$;

create function public.inventory_sales(p_run_id uuid, p_sku text)
returns table (sale_date date, units integer, one_off_units integer, annotation text)
language sql stable security invoker set search_path = '' as $$
    select h.sale_date,h.units,h.one_off_units,h.annotation
    from inventory.sales_history h cross join inventory.demo_state d
    where d.run_id = p_run_id and p_sku = any(d.active_skus) and h.sku = p_sku
    order by h.sale_date;
$$;

create function public.inventory_create_draft(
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
    select coalesce(sum(total),0) into reserved_budget from inventory.purchase_orders where run_id = p_run_id;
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

create function public.inventory_send(p_run_id uuid, p_order_id uuid)
returns inventory.purchase_orders language plpgsql security invoker set search_path = '' as $$
declare
    state inventory.demo_state;
    result inventory.purchase_orders;
begin
    state := inventory.lock_run(p_run_id);
    select * into result from inventory.purchase_orders where order_id = p_order_id and run_id = p_run_id;
    if not found then
        raise exception 'Unknown order in this run' using errcode = '22023';
    end if;
    if result.status = 'draft' then
        update inventory.purchase_orders set status = 'sent', sent_on = state.sim_date,
            due_on = state.sim_date + (select max(lead_days) from inventory.po_lines where order_id = p_order_id)
        where order_id = p_order_id returning * into result;
    end if;
    return result;
end;
$$;

create function public.inventory_record_decision(p_run_id uuid,p_rationale text)
returns uuid language plpgsql security invoker set search_path = '' as $$
declare
    state inventory.demo_state;
    result uuid;
begin
    state := inventory.lock_run(p_run_id);
    insert into inventory.agent_decisions (run_id,recorded_on,rationale)
    values (p_run_id,state.sim_date,p_rationale) returning decision_id into result;
    return result;
end;
$$;

create function inventory.advance_clock(p_run_id uuid,p_days integer)
returns date language plpgsql security invoker set search_path = '' as $$
declare state inventory.demo_state;
begin
    state := inventory.lock_run(p_run_id);
    if p_days is null or p_days <= 0 then
        raise exception 'Clock must advance by positive whole days' using errcode = '22023';
    end if;
    update inventory.demo_state set sim_date = state.sim_date + p_days where singleton returning sim_date into state.sim_date;
    return state.sim_date;
end;
$$;

create function inventory.receive_due(p_run_id uuid)
returns bigint language plpgsql security invoker set search_path = '' as $$
declare
    state inventory.demo_state;
    received_count bigint;
begin
    state := inventory.lock_run(p_run_id);
    with received as (
        update inventory.purchase_orders set status = 'received', received_on = state.sim_date
        where run_id = p_run_id and status = 'sent' and due_on <= state.sim_date returning order_id
    ), quantities as (
        select l.sku,sum(l.quantity) as quantity
        from inventory.po_lines l join received r using (order_id) group by l.sku
    ), updated_stock as (
        update inventory.stock s set on_hand = s.on_hand + q.quantity
        from quantities q where s.sku = q.sku returning s.sku
    )
    select count(*) into received_count from received;
    return received_count;
end;
$$;

revoke all on function inventory.lock_run(uuid), inventory.advance_clock(uuid,integer),
    inventory.receive_due(uuid) from public, anon, authenticated, service_role;
grant execute on function inventory.lock_run(uuid) to service_role;
revoke all on function public.inventory_snapshot(), public.inventory_sales(uuid,text),
    public.inventory_create_draft(uuid,text,uuid,jsonb), public.inventory_send(uuid,uuid),
    public.inventory_record_decision(uuid,text) from public, anon, authenticated, service_role;
grant execute on function public.inventory_snapshot(), public.inventory_sales(uuid,text),
    public.inventory_create_draft(uuid,text,uuid,jsonb), public.inventory_send(uuid,uuid),
    public.inventory_record_decision(uuid,text) to service_role;

notify pgrst, 'reload schema';
