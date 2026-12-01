-- qid: extract_incremental
-- purpose: Trích xuất tăng dần một bảng nguồn: chỉ dòng có cột watermark lớn hơn watermark đã lưu.
-- Khung SQL Committable: không chứa tên schema, bảng, cột nguồn hay giá trị mã. Tên thật lấy từ
-- Extract_Plan (Local_Only) lúc chạy và ghép bằng psycopg2.sql.Identifier.
-- Identifier: {schema} {table} {wm} {grain}. {grain} là Fact_Grain_Date; bảng Dimension không có
-- Fact_Grain_Date thì {grain} là cột watermark và %(lsd)s là NULL (điều kiện Load_Start_Date tắt).
-- Fragment cố định do source_reader dựng: {cols} (danh sách cột), {wm_cast} (kiểu ép theo type_sql),
-- {page} (điều kiện keyset của trang), {bk} (khóa nghiệp vụ trong ORDER BY).
-- Bind param: %(wm)s (watermark dạng text), %(lsd)s (Load_Start_Date ISO hoặc NULL),
-- %(limit)s (kích thước batch; NULL khi đọc nhóm trùng khóa ở biên trang).
SELECT {cols}
FROM {schema}.{table}
WHERE {wm} > CAST(%(wm)s AS {wm_cast})
  AND (CAST(%(lsd)s AS date) IS NULL OR {grain} IS NULL OR {grain} >= CAST(%(lsd)s AS date))
  AND {page}
ORDER BY {wm} ASC NULLS FIRST, {bk}
LIMIT %(limit)s;
