-- qid: Q14_distinct_values
-- purpose: Giá trị phân biệt quan sát được của một cột mã, giới hạn số giá trị.
-- Identifier: schema, table, col. Fragment: sample là chuỗi rỗng hoặc TABLESAMPLE SYSTEM (1).
-- Tham số bind: limit.
SELECT DISTINCT {col}::text AS v FROM {schema}.{table} {sample}
WHERE {col} IS NOT NULL ORDER BY 1 LIMIT %(limit)s;
