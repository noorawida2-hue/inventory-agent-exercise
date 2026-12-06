select schemaname, count(*) as table_count
from pg_tables
where schemaname not in ('pg_catalog','information_schema') and schemaname not like 'pg_%'
group by schemaname order by schemaname;
select nspname from pg_namespace where nspname in ('inventory','inventory_checkpoints');
select proname from pg_proc where pronamespace = 'public'::regnamespace and proname like 'inventory\_%';
