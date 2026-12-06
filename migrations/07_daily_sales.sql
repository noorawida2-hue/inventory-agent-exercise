alter table inventory.sales_history
    add column unmet_units integer not null default 0 check (unmet_units >= 0);

-- PostgreSQL requires recreating a table-returning function to add an output column.
drop function public.inventory_sales(uuid, text);
create function public.inventory_sales(p_run_id uuid, p_sku text)
returns table (sale_date date, units integer, one_off_units integer, annotation text, unmet_units integer)
language sql stable security invoker set search_path = '' as $$
    select h.sale_date, h.units, h.one_off_units, h.annotation, h.unmet_units
    from inventory.sales_history h cross join inventory.demo_state d
    where d.run_id = p_run_id and p_sku = any(d.active_skus) and h.sku = p_sku
    order by h.sale_date;
$$;
revoke all on function public.inventory_sales(uuid, text) from public, anon, authenticated, service_role;
grant execute on function public.inventory_sales(uuid, text) to service_role;

create function inventory.advance_clock_with_sales(p_run_id uuid, p_days integer, p_expected_date date)
returns table (clock date, received_orders bigint)
language plpgsql security invoker set search_path = '' as $$
declare
    state inventory.demo_state;
    sale_day date;
begin
    state := inventory.lock_run(p_run_id);
    if p_days is null or p_days <= 0 then
        raise exception 'Clock must advance by positive whole days' using errcode = '22023';
    end if;
    if p_expected_date is distinct from state.sim_date then
        raise exception 'Stale simulated date' using errcode = '22023';
    end if;

    sale_day := state.sim_date;
    clock := sale_day + p_days;
    received_orders := 0;
    while sale_day < clock loop
        received_orders := received_orders + inventory.receive_due(p_run_id);

        with demand as (
            select s.sku, s.on_hand, greatest(0, p.daily_demand +
                case when p.sku = 'PAPER'
                     -- The assignment's PAPER examples specify a different weekly profile.
                     then (array[2,0,0,2,4,-8,0])[extract(isodow from sale_day)::int]
                     else (array[-2,0,1,3,2,-1,-3])[extract(isodow from sale_day)::int]
                end) as requested_units
            from inventory.stock s join inventory.products p using (sku)
            where s.sku = any(state.active_skus)
        ), sold as (
            insert into inventory.sales_history (sku, sale_date, units, unmet_units)
            select sku, sale_day, least(on_hand, requested_units), greatest(0, requested_units - on_hand)
            from demand
            returning sku, units
        )
        update inventory.stock s set on_hand = s.on_hand - sold.units
        from sold where s.sku = sold.sku;

        sale_day := sale_day + 1;
        update inventory.demo_state set sim_date = sale_day where singleton;
    end loop;
    -- Today's deliveries are available immediately. Today's sales wait for the next advance.
    received_orders := received_orders + inventory.receive_due(p_run_id);
    return next;
end;
$$;
revoke all on function inventory.advance_clock_with_sales(uuid, integer, date)
    from public, anon, authenticated, service_role;

-- Keep the existing operator entry point and its date return value.
create or replace function inventory.advance_clock(p_run_id uuid, p_days integer)
returns date language plpgsql security invoker set search_path = '' as $$
declare state inventory.demo_state;
begin
    state := inventory.lock_run(p_run_id);
    return (select result.clock
        from inventory.advance_clock_with_sales(p_run_id, p_days, state.sim_date) result);
end;
$$;

notify pgrst, 'reload schema';
