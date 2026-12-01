-- qid: extract_full
-- purpose: Trích xuất toàn bộ một bảng nguồn ở lần nạp đầu (bảng chưa có watermark), gồm dòng có watermark null.
-- Khung SQL Committable: không chứa tên schema, bảng, cột nguồn hay giá trị mã. Tên thật lấy từ
-- Extract_Plan (Local_Only) lúc chạy và ghép bằng psycopg2.sql.Identifier.
-- Identifier: {schema} {table} {wm} {grain}. {grain} là Fact_Grain_Date; bảng Dimension không có
-- Fact_Grain_Date thì {grain} là cột watermark và %(lsd)s là NULL (điều kiện Load_Start_Date tắt).
-- Fragment cố định do source_reader dựng: {cols}, {page}, {bk}.
-- Bind param: %(lsd)s (Load_Start_Date ISO hoặc NULL), %(limit)s (kích thước batch hoặc NULL).
SELECT {cols}
FROM {schema}.{table}
WHERE (CAST(%(lsd)s AS date) IS NULL OR {grain} IS NULL OR {grain} >= CAST(%(lsd)s AS date))
  AND {page}
ORDER BY {wm} ASC NULLS FIRST, {bk}
LIMIT %(limit)s;
