-- qid: Q13_orphan
-- purpose: Đếm dòng orphan của bảng con so với bảng cha (bảng cha luôn tra toàn bộ qua NOT EXISTS).
-- Identifier: cschema, ctable, ccol (bảng con), pschema, ptable, pcol (bảng cha).
-- Fragment: sample là chuỗi rỗng hoặc TABLESAMPLE SYSTEM (1), áp dụng cho bảng con.
SELECT count(*) AS child_rows, count(c.{ccol}) AS non_null_rows,
       count(*) FILTER (WHERE c.{ccol} IS NOT NULL AND NOT EXISTS (
           SELECT 1 FROM {pschema}.{ptable} AS p WHERE p.{pcol} = c.{ccol})) AS orphan_rows
FROM {cschema}.{ctable} AS c {sample};
