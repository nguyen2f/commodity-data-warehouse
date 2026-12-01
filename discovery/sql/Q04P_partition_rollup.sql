-- qid: Q04P_partition_rollup
-- purpose: Cộng dồn số dòng ước lượng và kích thước của partition con theo bảng cha.
-- Tham số bind: relids (mảng oid của bảng cha).
SELECT i.inhparent::bigint AS parent_relid, count(*) AS n_partitions,
       sum(greatest(c.reltuples, 0))::bigint AS est_rows,
       sum(pg_catalog.pg_total_relation_size(c.oid))::bigint AS total_bytes,
       sum(pg_catalog.pg_relation_size(c.oid))::bigint AS heap_bytes,
       sum(pg_catalog.pg_indexes_size(c.oid))::bigint AS index_bytes
FROM pg_catalog.pg_inherits i
JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
WHERE i.inhparent = ANY(%(relids)s::oid[])
GROUP BY i.inhparent;
