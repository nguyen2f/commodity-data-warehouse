-- qid: recon_source_aggregate
-- purpose: Đếm dòng, khóa và tổng số đo của một bảng nguồn trong Recon_Window (Phase 5, chỉ đọc).
-- Khung SQL Committable: không chứa tên schema, bảng, cột nguồn, string literal hay giá trị mã.
-- Tên thật lấy từ Extract_Plan và RowMappings (Local_Only) lúc chạy, ghép bằng psycopg2.sql.Identifier.
-- Identifier: {schema} {table} {k} (cột khóa) {w} (cột watermark) {g} (Fact_Grain_Date; bảng không có
-- Fact_Grain_Date thì {g} là cột watermark và %(lsd)s là NULL, điều kiện Load_Start_Date tắt).
-- Fragment cố định do recon_source dựng: {wm_cast} (kiểu ép từ cast_type_sql), {mcols}/{msums}
-- (cột số đo với alias cố định m1..mn; tổng làm tròn về scale của cột DWH).
-- Bind param: %(lsd)s (Load_Start_Date ISO hoặc NULL), %(wm)s (watermark đã lưu dạng text hoặc NULL).
-- Khóa rỗng: NULL hoặc độ dài text bằng 0 (khớp is_missing_key của Phase 3).
SELECT count(*) FILTER (WHERE s.in_scope) AS scope_rows,
       count(*) FILTER (WHERE NOT s.in_scope) AS before_lsd_rows,
       count(*) FILTER (WHERE s.in_scope AND (s.k IS NULL OR length(CAST(s.k AS text)) = 0)) AS empty_key_rows,
       count(DISTINCT s.k) FILTER (WHERE s.in_scope AND length(CAST(s.k AS text)) > 0) AS distinct_keys,
       count(*) FILTER (WHERE s.in_scope AND s.w > CAST(%(wm)s AS {wm_cast})) AS late_rows
       {msums}
FROM (SELECT (CAST(%(lsd)s AS date) IS NULL OR {g} IS NULL OR {g} >= CAST(%(lsd)s AS date)) AS in_scope,
             {k} AS k, {w} AS w {mcols}
      FROM {schema}.{table}) AS s;
