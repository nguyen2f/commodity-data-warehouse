-- qid: Q18_allcode_values
-- purpose: Giá trị mã và diễn giải trong bảng mã cho các mã trường khớp tên cột.
-- Identifier: schema, allcode_table, cdname, cdval. Fragment: cols là danh sách identifier
-- ngăn cách bằng dấu phẩy, chỉ gồm cột đã xác nhận tồn tại qua Q16.
-- Tham số bind: names (mảng mã trường, upper-case).
SELECT {cols} FROM {schema}.{allcode_table}
WHERE upper({cdname}) = ANY(%(names)s)
ORDER BY {cdname}, {cdval};
