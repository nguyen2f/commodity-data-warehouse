-- qid: Q09_pg_stats
-- purpose: Thống kê planner (null_frac, n_distinct, most_common_vals) từ pg_stats, lưu tách biệt với số đo toàn bảng.
-- Tham số bind: schema, tables (mảng tên bảng).
SELECT tablename AS table_name, attname AS column_name, inherited, null_frac, n_distinct,
       most_common_vals::text AS mcv_text
FROM pg_catalog.pg_stats
WHERE schemaname = %(schema)s AND tablename = ANY(%(tables)s);
