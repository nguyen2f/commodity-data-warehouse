-- qid: Q06_indexes
-- purpose: Index kèm định nghĩa, phương thức, tính unique và danh sách cột có thứ tự.
-- constraint_name khác NULL nghĩa là index do constraint PK hoặc UNIQUE tạo ra.
-- Phần tử NULL trong columns nghĩa là phần tử biểu thức (expression index).
-- Tham số bind: schema, tables (mảng tên bảng).
SELECT t.relname AS table_name, i.relname AS index_name, ix.indisunique, ix.indisprimary,
       am.amname AS method, pg_catalog.pg_get_indexdef(ix.indexrelid) AS definition,
       ix.indnkeyatts, con.conname AS constraint_name,
       array(SELECT a.attname FROM unnest(ix.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
             LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = ix.indrelid AND a.attnum = k.attnum
             ORDER BY k.ord) AS columns
FROM pg_catalog.pg_index ix
JOIN pg_catalog.pg_class t ON t.oid = ix.indrelid
JOIN pg_catalog.pg_class i ON i.oid = ix.indexrelid
JOIN pg_catalog.pg_am am ON am.oid = i.relam
JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
LEFT JOIN pg_catalog.pg_constraint con ON con.conindid = ix.indexrelid AND con.contype IN ('p', 'u')
WHERE n.nspname = %(schema)s AND t.relname = ANY(%(tables)s);
