-- qid: extract_capture
-- purpose: Trích xuất tăng dần có bắt cập nhật muộn: dòng mới theo watermark, dòng trong Lookback_Window theo Fact_Grain_Date, dòng có Change_Column mới hơn Change_Watermark.
-- Khung SQL Committable: không chứa tên schema, bảng, cột nguồn hay giá trị mã. Tên thật lấy từ
-- Extract_Plan (Local_Only) lúc chạy và ghép bằng psycopg2.sql.Identifier.
-- Identifier: {schema} {table} {wm} {grain} {chg}. {grain} như extract_incremental; {chg} là Change_Column,
-- hoặc cột watermark khi bảng không có Change_Column (khi đó %(chg_wm)s là NULL).
-- Fragment cố định do source_reader dựng: {cols}, {wm_cast}, {chg_cast}, {page}, {bk}.
-- Bind param: %(wm)s, %(lb)s (Lookback_Bound ISO hoặc NULL), %(chg_wm)s (Change_Watermark text hoặc NULL),
-- %(lsd)s, %(limit)s.
SELECT {cols}
FROM {schema}.{table}
WHERE ({wm} > CAST(%(wm)s AS {wm_cast})
       OR (CAST(%(lb)s AS date) IS NOT NULL AND {grain} >= CAST(%(lb)s AS date))
       OR (CAST(%(chg_wm)s AS {chg_cast}) IS NOT NULL AND {chg} > CAST(%(chg_wm)s AS {chg_cast})))
  AND (CAST(%(lsd)s AS date) IS NULL OR {grain} IS NULL OR {grain} >= CAST(%(lsd)s AS date))
  AND {page}
ORDER BY {wm} ASC NULLS FIRST, {bk}
LIMIT %(limit)s;
