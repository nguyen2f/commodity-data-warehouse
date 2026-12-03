-- 008_create_change_watermark.sql
-- Schema etl: mốc Change_Column theo bảng nguồn cho chế độ trích xuất CAPTURE của Phase 3.
-- Quy ước như 001: idempotent (IF NOT EXISTS, constraint khai báo trong CREATE TABLE, COMMENT ON ghi lại cùng nội dung),
-- mọi đối tượng ghi kèm tên schema, transaction do Migration_Runner quản lý.
-- etl.etl_change_watermark được tạo rỗng; file này không chèn dữ liệu, ETL ghi giá trị.

-- ---------------------------------------------------------------------------
-- etl.etl_change_watermark
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS etl.etl_change_watermark (
    table_name         varchar(128) NOT NULL,
    change_column      varchar(128) NOT NULL,
    last_change_value  text,
    last_change_type   varchar(20)  NOT NULL,
    updated_at         timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT pk_etl_change_watermark PRIMARY KEY (table_name),
    CONSTRAINT ck_etl_change_watermark_type CHECK (last_change_type IN ('TIMESTAMP', 'DATE', 'NUMERIC'))
);

COMMENT ON TABLE etl.etl_change_watermark IS 'Mốc cột cập nhật của từng bảng nguồn cho chế độ trích xuất bắt cập nhật muộn; tạo rỗng, Phase 3 ghi giá trị';
COMMENT ON COLUMN etl.etl_change_watermark.table_name IS 'Tên bảng nguồn được theo dõi mốc cột cập nhật';
COMMENT ON COLUMN etl.etl_change_watermark.change_column IS 'Tên cột thời điểm cập nhật của bảng nguồn, khác cột watermark chính';
COMMENT ON COLUMN etl.etl_change_watermark.last_change_value IS 'Giá trị cột cập nhật lớn nhất đã trích xuất, lưu dạng văn bản';
COMMENT ON COLUMN etl.etl_change_watermark.last_change_type IS 'Loại giá trị mốc: thời điểm, ngày hoặc số tăng dần';
COMMENT ON COLUMN etl.etl_change_watermark.updated_at IS 'Thời điểm cập nhật mốc gần nhất';
