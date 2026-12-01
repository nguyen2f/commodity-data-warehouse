-- qid: Q05_constraints
-- purpose: Primary key, foreign key, unique và check constraint kèm định nghĩa và danh sách cột có thứ tự.
-- Tham số bind: schema, tables (mảng tên bảng).
SELECT c.relname AS table_name, con.conname, con.contype,
       pg_catalog.pg_get_constraintdef(con.oid, true) AS definition,
       array(SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_catalog.pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
             ORDER BY k.ord) AS columns,
       fn.nspname AS ref_schema, fc.relname AS ref_table,
       array(SELECT a.attname FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_catalog.pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum
             ORDER BY k.ord) AS ref_columns
FROM pg_catalog.pg_constraint con
JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_class fc ON fc.oid = con.confrelid
LEFT JOIN pg_catalog.pg_namespace fn ON fn.oid = fc.relnamespace
WHERE n.nspname = %(schema)s AND c.relname = ANY(%(tables)s) AND con.contype IN ('p', 'f', 'u', 'c');
