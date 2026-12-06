create or replace function public.inventory_snapshot()
returns jsonb language sql stable security invoker set search_path = '' as $$
    select jsonb_build_object(
        'state', to_jsonb(d) - 'singleton',
        'reserved', (select coalesce(sum(total),0) from inventory.purchase_orders where run_id = d.run_id),
        'products', (select jsonb_agg(to_jsonb(p) || to_jsonb(s) || jsonb_build_object(
            'on_order', (select coalesce(sum(l.quantity),0)
                        from inventory.po_lines l join inventory.purchase_orders o using (order_id)
                        where o.run_id = d.run_id and o.status = 'sent' and l.sku = p.sku),
            'scheduled_receipts', (select coalesce(jsonb_agg(jsonb_build_object(
                'due_on', r.due_on, 'quantity', r.quantity) order by r.due_on),'[]')
                from (
                    select o.due_on, sum(l.quantity) as quantity
                    from inventory.po_lines l join inventory.purchase_orders o using (order_id)
                    where o.run_id = d.run_id and o.status = 'sent' and l.sku = p.sku
                    group by o.due_on
                ) r),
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
