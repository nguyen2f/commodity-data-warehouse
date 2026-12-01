-- qid: Q03_comments
-- purpose: Comment của bảng (attnum = 0) và cột (attnum > 0) từ pg_description.
-- Tham số bind: schema, tables (mảng tên bảng).
SELECT c.relname AS table_name, d.objsubid AS attnum, a.attname AS column_name, d.description
FROM pg_catalog.pg_description d
JOIN pg_catalog.pg_class c ON c.oid = d.objoid AND d.classoid = 'pg_catalog.pg_class'::regclass
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum = d.objsubid AND d.objsubid > 0
WHERE n.nspname = %(schema)s AND c.relname = ANY(%(tables)s);
