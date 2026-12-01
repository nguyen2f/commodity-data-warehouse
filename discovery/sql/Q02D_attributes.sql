-- qid: Q02D_attributes
-- purpose: Thuộc tính cột từ pg_attribute (kiểu SQL đầy đủ, NOT NULL, identity, generated, default) để tái dựng DDL.
-- Tham số bind: schema, tables (mảng tên bảng).
SELECT c.relname AS table_name, a.attnum, a.attname,
       pg_catalog.format_type(a.atttypid, a.atttypmod) AS type_sql,
       a.attnotnull, a.attidentity, a.attgenerated,
       pg_catalog.pg_get_expr(ad.adbin, ad.adrelid) AS default_expr
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
WHERE n.nspname = %(schema)s AND c.relname = ANY(%(tables)s)
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY c.relname, a.attnum;
