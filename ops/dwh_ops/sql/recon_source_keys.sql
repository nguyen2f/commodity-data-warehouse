-- qid: recon_source_keys
-- purpose: Liệt kê khóa phân biệt khác rỗng trong Recon_Window của một bảng nguồn theo trang (Phase 5, PA5-20, chỉ đọc).
-- Khung SQL Committable: không chứa tên schema, bảng, cột nguồn, string literal hay giá trị mã.
-- Tên thật lấy từ Extract_Plan và RowMappings (Local_Only) lúc chạy, ghép bằng psycopg2.sql.Identifier.
-- Identifier: {schema} {table} {k} (cột khóa) {g} (Fact_Grain_Date; bảng không có Fact_Grain_Date thì
-- {g} là cột watermark và %(lsd)s là NULL, điều kiện Load_Start_Date tắt) - cùng quy ước khung tổng hợp.
-- Khóa được so dưới dạng text (Phase 3 ánh xạ khóa nghiệp vụ bằng cast_text). Phân trang keyset:
-- %(after)s là khóa cuối của trang trước (NULL ở trang đầu), %(page)s là số khóa tối đa mỗi trang.
-- Bind param: %(lsd)s, %(after)s, %(page)s. Giá trị khóa chỉ nằm trong bộ nhớ, không in, không ghi.
SELECT s.k AS k
FROM (SELECT DISTINCT CAST({k} AS text) AS k
      FROM {schema}.{table}
      WHERE (CAST(%(lsd)s AS date) IS NULL OR {g} IS NULL OR {g} >= CAST(%(lsd)s AS date))
        AND length(CAST({k} AS text)) > 0) AS s
WHERE CAST(%(after)s AS text) IS NULL OR s.k > CAST(%(after)s AS text)
ORDER BY s.k
LIMIT %(page)s;
