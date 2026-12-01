-- qid: Q00_session_checks
-- purpose: Xác nhận phiên read-only và ghi nhận tham số session trước truy vấn khám phá đầu tiên.
-- Mỗi câu SHOW là một câu lệnh riêng, loader tách câu và guard kiểm tra từng câu.
-- transaction_read_only luôn đứng đầu. standard_conforming_strings là điều kiện của tokenizer guard.
SHOW transaction_read_only;
SHOW default_transaction_read_only;
SHOW statement_timeout;
SHOW lock_timeout;
SHOW application_name;
SHOW is_superuser;
SHOW server_version;
SHOW standard_conforming_strings;
