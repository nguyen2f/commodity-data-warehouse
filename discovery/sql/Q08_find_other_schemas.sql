-- qid: Q08_find_other_schemas
-- purpose: Tìm relation cùng tên (không phân biệt hoa thường) ở schema khác schema khảo sát.
-- Tham số bind: name (tên bảng cần tìm), schema (schema khảo sát, bị loại trừ).
SELECT n.nspname AS schema_name, c.relname AS rel_name, c.relkind
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE lower(c.relname) = lower(%(name)s) AND n.nspname <> %(schema)s
  AND c.relkind IN ('r', 'p', 'v', 'm', 'f');
