-- 005_seed_dim_date.sql
-- Sinh dwh.dim_date cho Date_Range 2026-01-01..2035-12-31: 3652 ngày (2028 và 2032 là năm nhuận).
-- Cùng dòng -1 của 004, bảng có 3653 dòng.
-- Công thức:
--   date_key    = year * 10000 + month * 100 + day_of_month
--   day_of_week = ISO 8601 (1 = thứ Hai, 7 = Chủ nhật)
--   quarter     = quý của ngày (1-4)
--   is_weekend  = day_of_week là 6 hoặc 7
-- Chuỗi ngày sinh từ timestamp without time zone nên kết quả không phụ thuộc tham số TimeZone của phiên.
-- Idempotent: ON CONFLICT (date_key) DO NOTHING.
-- Migration_Runner quản lý transaction và đặt search_path rỗng, nên mọi đối tượng ghi kèm schema.
-- Phụ thuộc: 002_create_dimensions.sql, 004_seed_unknown_members.sql.

INSERT INTO dwh.dim_date (date_key, full_date, day_of_month, month, quarter, year, day_of_week, is_weekend)
SELECT (EXTRACT(YEAR FROM d.full_date)::integer * 10000
        + EXTRACT(MONTH FROM d.full_date)::integer * 100
        + EXTRACT(DAY FROM d.full_date)::integer),
       d.full_date,
       EXTRACT(DAY FROM d.full_date)::smallint,
       EXTRACT(MONTH FROM d.full_date)::smallint,
       EXTRACT(QUARTER FROM d.full_date)::smallint,
       EXTRACT(YEAR FROM d.full_date)::smallint,
       EXTRACT(ISODOW FROM d.full_date)::smallint,
       EXTRACT(ISODOW FROM d.full_date) IN (6, 7)
FROM pg_catalog.generate_series(DATE '2026-01-01'::timestamp without time zone,
                                DATE '2035-12-31'::timestamp without time zone,
                                INTERVAL '1 day') AS g(ts)
CROSS JOIN LATERAL (SELECT g.ts::date AS full_date) AS d
ON CONFLICT (date_key) DO NOTHING;
