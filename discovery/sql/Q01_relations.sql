-- qid: Q01_relations
-- purpose: Inventory mọi relation (table, partitioned table, view, matview, foreign table) trong schema khảo sát.
-- Tham số bind: schema.
SELECT c.oid::bigint AS relid, n.nspname AS schema_name, c.relname AS rel_name,
       c.relkind, c.relispartition, c.reltuples::bigint AS reltuples,
       pg_catalog.pg_get_partkeydef(c.oid) AS partkey
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = %(schema)s AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
ORDER BY c.relname;
