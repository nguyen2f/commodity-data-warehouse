-- qid: Q11_column_profile
-- purpose: Profiling cột (số dòng không null, số giá trị phân biệt, min và max) trên toàn bảng hoặc trên mẫu.
-- Identifier: schema, table. Fragment: exprs dựng từ template biểu thức cố định (tối đa 25 biểu thức),
-- sample là chuỗi rỗng hoặc TABLESAMPLE SYSTEM (1).
SELECT count(*) AS total, {exprs} FROM {schema}.{table} {sample};
