-- 004_seed_unknown_members.sql
-- Chèn Unknown_Member (khóa thay thế -1) cho 6 Dimension.
-- Khóa nghiệp vụ của dòng -1: chuỗi rỗng cho 4 Dimension nghiệp vụ, NULL cho dim_date và dim_time
-- (ck_dim_date_unknown_row, ck_dim_time_unknown_row bắt buộc NULL ở dòng -1).
-- Idempotent: INSERT ... ON CONFLICT (<khóa chính>) DO NOTHING.
-- Migration_Runner quản lý transaction và đặt search_path rỗng, nên mọi đối tượng ghi kèm schema.
-- Phụ thuộc: 002_create_dimensions.sql. dim_commodity được chèn trước dim_contract vì
-- fk_dim_contract_commodity_key tham chiếu dim_commodity.

INSERT INTO dwh.dim_date (date_key)
VALUES (-1)
ON CONFLICT (date_key) DO NOTHING;

INSERT INTO dwh.dim_time (time_key)
VALUES (-1)
ON CONFLICT (time_key) DO NOTHING;

INSERT INTO dwh.dim_commodity (commodity_key, commodity_code, commodity_name_vn, commodity_name_en)
VALUES (-1, '', 'Không xác định', 'Unknown')
ON CONFLICT (commodity_key) DO NOTHING;

INSERT INTO dwh.dim_contract (contract_key, contract_code, contract_name, commodity_key)
VALUES (-1, '', 'Không xác định', -1)
ON CONFLICT (contract_key) DO NOTHING;

-- Phiên bản hiện hành duy nhất: effective_to NULL và is_current = true (ck_dim_member_current_open).
INSERT INTO dwh.dim_member (member_key, member_code, member_name, effective_from, effective_to, is_current)
VALUES (-1, '', 'Không xác định', TIMESTAMP '1900-01-01 00:00:00', NULL, true)
ON CONFLICT (member_key) DO NOTHING;

INSERT INTO dwh.dim_account (account_key, account_no)
VALUES (-1, '')
ON CONFLICT (account_key) DO NOTHING;
