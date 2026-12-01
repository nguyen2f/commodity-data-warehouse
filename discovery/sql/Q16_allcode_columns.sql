-- qid: Q16_allcode_columns
-- purpose: Cột của bảng mã từ information_schema.columns, đọc trước khi truy vấn dữ liệu bảng mã.
-- Cùng template với Q02_columns. Tên schema và tên bảng mã truyền bằng bind param.
-- Tham số bind: schema (schema chứa bảng mã), tables (mảng gồm tên bảng mã).
SELECT table_name, column_name, ordinal_position, data_type, udt_name,
       character_maximum_length, numeric_precision, numeric_scale, datetime_precision,
       is_nullable, column_default, is_identity, identity_generation
FROM information_schema.columns
WHERE table_schema = %(schema)s AND table_name = ANY(%(tables)s)
ORDER BY table_name, ordinal_position;
