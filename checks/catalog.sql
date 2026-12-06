begin transaction read only;

with demo_tables as (
    select c.oid, c.relrowsecurity
    from pg_class c join pg_namespace n on n.oid = c.relnamespace
    where n.nspname in ('inventory','inventory_checkpoints') and c.relkind = 'r'
), demo_functions as (
    select p.oid, p.prosecdef, n.nspname, p.proname
    from pg_proc p join pg_namespace n on n.oid = p.pronamespace
    where n.nspname = 'inventory'
        or (n.nspname = 'public' and p.proname in ('inventory_snapshot','inventory_sales',
            'inventory_create_draft','inventory_send','inventory_cancel_order','inventory_record_decision'))
), sales_span as (
    select sku, count(*) as days, min(sale_date) as first_day, max(sale_date) as last_day,
        count(distinct units - one_off_units) as regular_variation
    from inventory.sales_history where sale_date < date '2026-03-01' group by sku
), offer_counts as (
    select sku, count(*) as suppliers from inventory.supplier_products group by sku
)
select
    (select count(*) from inventory.suppliers) as supplier_count,
    (select count(*) from inventory.products) as sku_count,
    (select count(*) from offer_counts where suppliers = 2) as dual_source_skus,
    (select count(*) from inventory.sales_history) as history_rows,
    (select coalesce(sum(unmet_units), 0) from inventory.sales_history) as unmet_units,
    (select bool_and(days = 180 and last_day = date '2026-02-28'
        and last_day - first_day = 179 and regular_variation > 1) from sales_span) as history_complete,
    (select count(*) from inventory.sales_history
        where sku = 'PENS' and sale_date = date '2026-02-14' and one_off_units = 900 and annotation is not null) as annotated_pen_spikes,
    (select count(*) from inventory.supplier_messages) as message_count,
    (select jsonb_build_object('scenario',scenario,'clock',sim_date,'deadline',deadline,'currency',currency,
        'budget',budget,'active_skus',cardinality(active_skus)) from inventory.demo_state) as baseline,
    (select count(*) from inventory.purchase_orders) as remaining_orders,
    (select array_agg(v order by v) from inventory_checkpoints.checkpoint_migrations) as checkpoint_versions,
    (select count(*) from demo_tables where relrowsecurity) as rls_tables,
    (select count(*) from demo_tables t cross join (values ('anon'),('authenticated')) r(role)
        where has_table_privilege(r.role,t.oid,'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
            or has_any_column_privilege(r.role,t.oid,'SELECT, INSERT, UPDATE, REFERENCES')) as public_role_table_grants,
    (select count(*) from demo_functions f cross join (values ('anon'),('authenticated')) r(role)
        where has_function_privilege(r.role,f.oid,'EXECUTE')) as public_role_function_grants,
    (select count(*) from demo_functions where nspname = 'public' and not prosecdef
        and has_function_privilege('service_role',oid,'EXECUTE')) as invoker_service_rpcs,
    (select count(*) from demo_functions where nspname = 'inventory'
        and proname in ('advance_clock','advance_clock_with_sales','receive_due','reset_demo')
        and has_function_privilege('service_role',oid,'EXECUTE')) as service_role_admin_grants,
    (select count(*) from pg_index i join demo_tables t on t.oid = i.indrelid
        where i.indisvalid and i.indisready) as valid_indexes,
    (select count(*) from pg_constraint f join demo_tables t on t.oid = f.conrelid
        where f.contype = 'f' and not exists (
            select from pg_index i
            where i.indrelid = f.conrelid and i.indisvalid and i.indpred is null
                and (i.indkey::smallint[])[0:cardinality(f.conkey)-1] @> f.conkey
        )) as foreign_keys_without_index;

commit;
