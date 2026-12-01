-- qid: Q04_table_stats
-- purpose: Kích thước và thống kê của mọi bảng trong schema khảo sát.
-- LEFT JOIN để bảng chưa có thống kê vẫn xuất hiện (has_stats = false).
-- Tham số bind: schema.
SELECT c.oid::bigint AS relid, c.relname AS rel_name, c.reltuples::bigint AS reltuples,
       s.relid IS NOT NULL AS has_stats,
       s.n_live_tup, s.n_dead_tup, s.n_tup_ins, s.n_tup_upd, s.n_tup_del,
       s.last_vacuum, s.last_autovacuum, s.last_analyze, s.last_autoanalyze,
       pg_catalog.pg_total_relation_size(c.oid) AS total_bytes,
       pg_catalog.pg_relation_size(c.oid) AS heap_bytes,
       pg_catalog.pg_indexes_size(c.oid) AS index_bytes
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_stat_user_tables s ON s.relid = c.oid
WHERE n.nspname = %(schema)s AND c.relkind IN ('r', 'p', 'm');
