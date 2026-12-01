-- qid: Q17_allcode_names
-- purpose: Danh sách cặp (cdtype, cdname) trong bảng mã.
-- Identifier: schema, allcode_table, cdtype, cdname. Chỉ dùng cột đã xác nhận tồn tại qua Q16.
SELECT DISTINCT {cdtype}::text AS cdtype, {cdname}::text AS cdname FROM {schema}.{allcode_table};
