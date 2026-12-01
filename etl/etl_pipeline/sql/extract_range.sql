-- qid: extract_range
-- purpose: Backfill theo khoảng ngày [start, end]: Fact lọc theo Fact_Grain_Date, Dimension lọc theo cột watermark.
-- Khung SQL Committable: không chứa tên schema, bảng, cột nguồn hay giá trị mã. Tên thật lấy từ
-- Extract_Plan (Local_Only) lúc chạy và ghép bằng psycopg2.sql.Identifier.
-- Identifier: {schema} {table} {wm} {grain}. {grain} là Fact_Grain_Date của bảng Fact, hoặc cột
-- watermark của bảng Dimension. Watermark đã lưu không tham gia điều kiện (backfill).
-- Fragment cố định do source_reader dựng: {cols}, {page}, {bk}.
-- Bind param: %(start)s, %(end)s (ngày ISO, end tính trọn ngày), %(limit)s (kích thước batch hoặc NULL).
SELECT {cols}
FROM {schema}.{table}
WHERE {grain} >= CAST(%(start)s AS date)
  AND {grain} < CAST(%(end)s AS date) + 1
  AND {page}
ORDER BY {wm} ASC NULLS FIRST, {bk}
LIMIT %(limit)s;
