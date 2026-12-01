-- qid: Q10_exact_count
-- purpose: Đếm chính xác số dòng của một bảng (chỉ relkind r hoặc p).
-- Identifier: schema, table.
SELECT count(*) AS n FROM {schema}.{table};
