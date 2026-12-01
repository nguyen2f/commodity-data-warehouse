-- qid: Q15_find_allcode
-- purpose: Tìm vị trí bảng mã theo tên (không phân biệt hoa thường), ưu tiên schema khảo sát.
-- Tham số bind: name (tên bảng mã), schema (schema khảo sát).
SELECT n.nspname AS schema_name, c.relname AS rel_name, c.relkind
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE lower(c.relname) = lower(%(name)s) AND c.relkind IN ('r', 'p', 'v', 'm')
ORDER BY CASE WHEN n.nspname = %(schema)s THEN 0 ELSE 1 END, n.nspname;
