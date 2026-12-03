-- 009_widen_source_key_columns.sql
-- Schema dwh: nới độ dài cột mã lệnh của dwh.fact_trades từ character varying(20) lên character varying(100),
-- bằng độ dài của dwh.fact_orders.order_id (PA-UC-14 của dwh-etl-update-capture).
-- Lý do: hệ thống nguồn đã nới cột mã lệnh của bảng khớp lệnh lên 100 ký tự sau khi Phase1_Snapshot được chụp;
-- lệnh có mã dài hơn 20 ký tự làm lần nạp dwh.fact_trades lỗi StringDataRightTruncation.
-- Chỉ nới character varying (không đổi loại kiểu, không thu hẹp): dữ liệu hiện có giữ nguyên, PostgreSQL không ghi lại bảng.
-- Idempotent: áp dụng lại khi cột đã là character varying(100) không đổi schema hay dữ liệu.
-- Không view nào của schema mart (007) dùng cột này, nên ALTER COLUMN TYPE không bị chặn bởi view phụ thuộc.
-- Transaction do Migration_Runner quản lý; mọi đối tượng ghi kèm tên schema. COMMENT ON COLUMN của cột giữ nguyên.

ALTER TABLE dwh.fact_trades ALTER COLUMN order_id TYPE character varying(100);
