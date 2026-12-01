-- 006_seed_dim_time.sql
-- Sinh dwh.dim_time: một dòng cho mỗi giây từ 00:00:00 đến 23:59:59 (86400 dòng).
-- Cùng dòng -1 của 004, bảng có 86401 dòng.
-- Công thức với s là số giây kể từ 00:00:00 (0..86399):
--   hour = s / 3600, minute = (s / 60) % 60, second = s % 60
--   time_key = hour * 10000 + minute * 100 + second (0..235959, khớp ck_dim_time_key_range)
-- Idempotent: ON CONFLICT (time_key) DO NOTHING.
-- Migration_Runner quản lý transaction và đặt search_path rỗng, nên mọi đối tượng ghi kèm schema.
-- Phụ thuộc: 002_create_dimensions.sql, 004_seed_unknown_members.sql.

INSERT INTO dwh.dim_time (time_key, full_time, hour, minute, second)
SELECT (g.s / 3600) * 10000 + ((g.s / 60) % 60) * 100 + (g.s % 60),
       pg_catalog.make_time(g.s / 3600, (g.s / 60) % 60, (g.s % 60)::double precision)::time(0) without time zone,
       (g.s / 3600)::smallint,
       ((g.s / 60) % 60)::smallint,
       (g.s % 60)::smallint
FROM pg_catalog.generate_series(0, 86399) AS g(s)
ON CONFLICT (time_key) DO NOTHING;
