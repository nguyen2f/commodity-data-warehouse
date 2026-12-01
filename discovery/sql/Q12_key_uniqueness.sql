-- qid: Q12_key_uniqueness
-- purpose: Kiểm tra tính duy nhất trên toàn bảng cho cột và tổ hợp cột ứng viên khóa nghiệp vụ (không lấy mẫu).
-- Identifier: schema, table. Fragment: exprs dựng từ template biểu thức cố định (tối đa 25 biểu thức).
SELECT count(*) AS total, {exprs} FROM {schema}.{table};
