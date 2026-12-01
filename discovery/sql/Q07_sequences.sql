-- qid: Q07_sequences
-- purpose: Sequence sở hữu cột (deptype a = OWNED BY, i = identity) qua pg_depend.
-- Tham số bind: schema, tables (mảng tên bảng).
SELECT c.relname AS table_name, a.attname AS column_name, s.relname AS sequence_name, d.deptype
FROM pg_catalog.pg_depend d
JOIN pg_catalog.pg_class s ON s.oid = d.objid AND s.relkind = 'S'
JOIN pg_catalog.pg_class c ON c.oid = d.refobjid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum = d.refobjsubid
WHERE d.classid = 'pg_catalog.pg_class'::regclass AND d.refclassid = 'pg_catalog.pg_class'::regclass
  AND d.deptype IN ('a', 'i') AND n.nspname = %(schema)s AND c.relname = ANY(%(tables)s);
