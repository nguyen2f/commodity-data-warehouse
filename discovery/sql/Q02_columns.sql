-- qid: Q02_columns
-- purpose: Cột của các bảng được chỉ định từ information_schema.columns.
-- Tham số bind: schema, tables (mảng tên bảng).
SELECT table_name, column_name, ordinal_position, data_type, udt_name,
       character_maximum_length, numeric_precision, numeric_scale, datetime_precision,
       is_nullable, column_default, is_identity, identity_generation
FROM information_schema.columns
WHERE table_schema = %(schema)s AND table_name = ANY(%(tables)s)
ORDER BY table_name, ordinal_position;
