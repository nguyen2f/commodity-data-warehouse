-- 007_create_analytics_views.sql
-- Tạo schema mart và 6 Analytics_View cho Power BI (chế độ Import), tính sẵn KPI giao dịch
-- và các phép nối Fact - Dimension của schema dwh.
-- Phụ thuộc: 002_create_dimensions.sql (các Dimension), 003_create_facts.sql (các Fact).
-- Idempotent: CREATE SCHEMA IF NOT EXISTS, CREATE OR REPLACE VIEW, COMMENT ON ghi lại cùng nội dung.
-- Migration_Runner quản lý transaction và đặt search_path rỗng, nên mọi bảng và view ghi kèm schema.
-- Quy ước:
--   - Mọi cột đầu ra được CAST tường minh sang kiểu khai báo trong analytics/view_manifest.json.
--   - Sắp xếp theo mã dùng COLLATE "C" (thứ tự byte) để xếp hạng và giá mở/đóng cửa xác định.
--   - Thành viên không xác định nhận diện bằng khóa thay thế -1; không có hằng chuỗi ngoài COMMENT.
--   - NULL trong tổng tính là 0; lệnh khớp là lệnh có exec_qty > 0.
--   - Không COMMENT ON COLUMN cho view; mô tả cột nằm trong View_Manifest.
-- Khi sửa view sau này: CREATE OR REPLACE VIEW chỉ được thêm cột mới ở cuối danh sách cột
-- (không đổi tên, kiểu hay thứ tự cột hiện có), viết trong một Migration_File mới; thay đổi
-- khác cần một view tên mới.

CREATE SCHEMA IF NOT EXISTS mart;

COMMENT ON SCHEMA mart IS 'Tầng phân tích: các view tính sẵn KPI giao dịch từ schema dwh để Power BI import trực tiếp.';

-- ---------------------------------------------------------------------------
-- mart.v_calendar: 1 dòng cho mỗi dòng của dwh.dim_date (gồm dòng -1)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.v_calendar AS
SELECT CAST(d.date_key AS integer) AS date_key,
       CAST(d.full_date AS date) AS full_date,
       CAST(d.year AS smallint) AS year,
       CAST(d.quarter AS smallint) AS quarter,
       CAST(d.month AS smallint) AS month,
       CAST(d.day_of_month AS smallint) AS day_of_month,
       CAST(d.day_of_week AS smallint) AS day_of_week,
       CAST(d.is_weekend AS boolean) AS is_weekend
FROM dwh.dim_date AS d;

COMMENT ON VIEW mart.v_calendar IS 'Lịch ngày cho Power BI: một dòng cho mỗi dòng của dim_date, gồm dòng ngày không xác định (date_key = -1).';

-- ---------------------------------------------------------------------------
-- mart.v_powerbi_trading_overview: 1 dòng cho mỗi ngày có lệnh hoặc có dòng khớp
-- Chỉ số lệnh từ dwh.fact_orders, chỉ số khớp từ dwh.fact_trades.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.v_powerbi_trading_overview AS
WITH o AS (
    SELECT fo.trade_date_key AS date_key,
           count(*) AS order_count,
           count(*) FILTER (WHERE fo.exec_qty > 0) AS executed_order_count,
           coalesce(sum(fo.order_qty), 0) AS order_qty,
           coalesce(sum(fo.exec_qty), 0) AS exec_qty,
           coalesce(sum(fo.cancel_qty), 0) AS cancel_qty
    FROM dwh.fact_orders AS fo
    GROUP BY fo.trade_date_key
), t AS (
    SELECT ft.trade_date_key AS date_key,
           count(*) AS trade_row_count,
           coalesce(sum(ft.match_qty), 0) AS match_qty
    FROM dwh.fact_trades AS ft
    GROUP BY ft.trade_date_key
), k AS (
    SELECT o.date_key FROM o
    UNION
    SELECT t.date_key FROM t
)
SELECT CAST(k.date_key AS integer) AS date_key,
       CAST(d.full_date AS date) AS full_date,
       CAST(d.year AS smallint) AS year,
       CAST(d.quarter AS smallint) AS quarter,
       CAST(d.month AS smallint) AS month,
       CAST(coalesce(o.order_count, 0) AS bigint) AS order_count,
       CAST(coalesce(o.executed_order_count, 0) AS bigint) AS executed_order_count,
       CAST(coalesce(o.order_qty, 0) AS numeric) AS order_qty,
       CAST(coalesce(o.exec_qty, 0) AS numeric) AS exec_qty,
       CAST(coalesce(o.cancel_qty, 0) AS numeric) AS cancel_qty,
       CAST(coalesce(t.trade_row_count, 0) AS bigint) AS trade_row_count,
       CAST(coalesce(t.match_qty, 0) AS numeric) AS match_qty,
       CAST(round(CAST(coalesce(o.order_count, 0) AS numeric)
                  / nullif(coalesce(o.executed_order_count, 0), 0), 6) AS numeric) AS order_to_trade_ratio
FROM k
JOIN dwh.dim_date AS d ON d.date_key = k.date_key
LEFT JOIN o ON o.date_key = k.date_key
LEFT JOIN t ON t.date_key = k.date_key;

COMMENT ON VIEW mart.v_powerbi_trading_overview IS 'Tổng quan thị trường theo ngày: chỉ số lệnh tính từ fact_orders, chỉ số khớp tính từ fact_trades; một dòng cho mỗi ngày có lệnh hoặc có dòng khớp.';

-- ---------------------------------------------------------------------------
-- mart.v_member_activity: 1 dòng cho mỗi (ngày, mã thành viên) của dwh.fact_orders
-- hoặc dwh.fact_daily_trading_summary; mã lấy từ phiên bản dim_member được Fact tham chiếu,
-- tên lấy từ phiên bản hiện hành cùng mã.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.v_member_activity AS
WITH o AS (
    SELECT fo.trade_date_key AS date_key,
           dm.member_code AS member_code,
           count(*) AS order_count,
           count(*) FILTER (WHERE fo.exec_qty > 0) AS executed_order_count,
           coalesce(sum(fo.order_qty), 0) AS order_qty,
           coalesce(sum(fo.exec_qty), 0) AS exec_qty
    FROM dwh.fact_orders AS fo
    JOIN dwh.dim_member AS dm ON dm.member_key = fo.member_key
    GROUP BY fo.trade_date_key, dm.member_code
), s AS (
    SELECT fs.summary_date_key AS date_key,
           dm.member_code AS member_code,
           coalesce(sum(fs.buy_match_qty), 0) AS buy_match_qty,
           coalesce(sum(fs.sell_match_qty), 0) AS sell_match_qty
    FROM dwh.fact_daily_trading_summary AS fs
    JOIN dwh.dim_member AS dm ON dm.member_key = fs.member_key
    GROUP BY fs.summary_date_key, dm.member_code
), k AS (
    SELECT o.date_key, o.member_code FROM o
    UNION
    SELECT s.date_key, s.member_code FROM s
)
SELECT CAST(k.date_key AS integer) AS date_key,
       CAST(k.member_code AS character varying(10)) AS member_code,
       CAST(cm.member_name AS character varying(255)) AS member_name,
       CAST(u.member_key IS NOT NULL AS boolean) AS is_unknown_member,
       CAST(coalesce(o.order_count, 0) AS bigint) AS order_count,
       CAST(coalesce(o.executed_order_count, 0) AS bigint) AS executed_order_count,
       CAST(coalesce(o.order_qty, 0) AS numeric) AS order_qty,
       CAST(coalesce(o.exec_qty, 0) AS numeric) AS exec_qty,
       CAST(coalesce(s.buy_match_qty, 0) AS numeric) AS buy_match_qty,
       CAST(coalesce(s.sell_match_qty, 0) AS numeric) AS sell_match_qty,
       CAST(round(CAST(coalesce(o.order_count, 0) AS numeric)
                  / nullif(coalesce(o.executed_order_count, 0), 0), 6) AS numeric) AS order_to_trade_ratio
FROM k
LEFT JOIN o ON o.date_key = k.date_key AND o.member_code = k.member_code
LEFT JOIN s ON s.date_key = k.date_key AND s.member_code = k.member_code
LEFT JOIN dwh.dim_member AS cm ON cm.member_code = k.member_code AND cm.is_current
LEFT JOIN dwh.dim_member AS u ON u.member_key = -1 AND u.member_code = k.member_code;

COMMENT ON VIEW mart.v_member_activity IS 'Hoạt động theo ngày và mã thành viên: chỉ số lệnh từ fact_orders, khối lượng khớp Mua/Bán từ fact_daily_trading_summary; gộp mọi phiên bản dim_member cùng mã.';

-- ---------------------------------------------------------------------------
-- mart.v_member_market_share: 1 dòng cho mỗi mã thành viên có lệnh, trên toàn bộ thời gian
-- Mẫu số thị phần gồm mọi dòng dwh.fact_orders; thành viên không xác định không được xếp hạng.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.v_member_market_share AS
WITH m AS (
    SELECT dm.member_code AS member_code,
           coalesce(sum(fo.exec_qty), 0) AS exec_qty
    FROM dwh.fact_orders AS fo
    JOIN dwh.dim_member AS dm ON dm.member_key = fo.member_key
    GROUP BY dm.member_code
), tot AS (
    SELECT coalesce(sum(fo.exec_qty), 0) AS exec_qty
    FROM dwh.fact_orders AS fo
), r AS (
    SELECT m.member_code AS member_code,
           m.exec_qty AS exec_qty,
           u.member_key IS NOT NULL AS is_unknown_member,
           row_number() OVER (
               PARTITION BY (u.member_key IS NOT NULL)
               ORDER BY m.exec_qty DESC, m.member_code COLLATE "C"
           ) AS rn
    FROM m
    LEFT JOIN dwh.dim_member AS u ON u.member_key = -1 AND u.member_code = m.member_code
)
SELECT CAST(r.member_code AS character varying(10)) AS member_code,
       CAST(cm.member_name AS character varying(255)) AS member_name,
       CAST(r.is_unknown_member AS boolean) AS is_unknown_member,
       CAST(r.exec_qty AS numeric) AS exec_qty,
       CAST(round(CAST(r.exec_qty AS numeric) / nullif(tot.exec_qty, 0), 6) AS numeric) AS share_ratio,
       CAST(CASE WHEN r.is_unknown_member THEN NULL ELSE r.rn END AS bigint) AS rank_no,
       CAST(NOT r.is_unknown_member AND r.rn <= 10 AS boolean) AS is_top10
FROM r
CROSS JOIN tot
LEFT JOIN dwh.dim_member AS cm ON cm.member_code = r.member_code AND cm.is_current;

COMMENT ON VIEW mart.v_member_market_share IS 'Thị phần và xếp hạng thành viên theo tổng exec_qty của fact_orders trên toàn bộ thời gian; thành viên không xác định có trong mẫu số nhưng không được xếp hạng.';

-- ---------------------------------------------------------------------------
-- mart.v_commodity_group_activity: 1 dòng cho mỗi (ngày, nhóm hàng hóa) của dwh.fact_orders
-- nối dim_contract rồi dim_commodity; nhóm NULL là một nhóm riêng.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.v_commodity_group_activity AS
SELECT CAST(fo.trade_date_key AS integer) AS date_key,
       CAST(dc.commodity_group_code AS character varying(20)) AS commodity_group_code,
       CAST(count(*) AS bigint) AS order_count,
       CAST(count(*) FILTER (WHERE fo.exec_qty > 0) AS bigint) AS executed_order_count,
       CAST(coalesce(sum(fo.exec_qty), 0) AS numeric) AS exec_qty
FROM dwh.fact_orders AS fo
JOIN dwh.dim_contract AS ct ON ct.contract_key = fo.contract_key
JOIN dwh.dim_commodity AS dc ON dc.commodity_key = ct.commodity_key
GROUP BY fo.trade_date_key, dc.commodity_group_code;

COMMENT ON VIEW mart.v_commodity_group_activity IS 'Phân bổ theo nhóm hàng hóa mỗi ngày: fact_orders nối dim_contract rồi dim_commodity; nhóm NULL là một nhóm riêng; hiển thị mã nhóm thô.';

-- ---------------------------------------------------------------------------
-- mart.v_contract_daily_ohlc: 1 dòng cho mỗi (ngày, hợp đồng) của dwh.fact_trades
-- Mở/đóng cửa theo (exec_time, trade_id) trên dòng có exec_time và match_price khác NULL;
-- cao/thấp trên mọi match_price khác NULL.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW mart.v_contract_daily_ohlc AS
SELECT CAST(ft.trade_date_key AS integer) AS date_key,
       CAST(ft.contract_key AS bigint) AS contract_key,
       CAST(ct.contract_code AS character varying(20)) AS contract_code,
       CAST(ct.contract_name AS character varying(500)) AS contract_name,
       CAST(ct.commodity_code AS character varying(20)) AS commodity_code,
       CAST((array_agg(ft.match_price ORDER BY ft.exec_time, ft.trade_id COLLATE "C")
             FILTER (WHERE ft.exec_time IS NOT NULL AND ft.match_price IS NOT NULL))[1] AS numeric(20,6)) AS open_price,
       CAST((array_agg(ft.match_price ORDER BY ft.exec_time DESC, ft.trade_id COLLATE "C" DESC)
             FILTER (WHERE ft.exec_time IS NOT NULL AND ft.match_price IS NOT NULL))[1] AS numeric(20,6)) AS close_price,
       CAST(max(ft.match_price) AS numeric(20,6)) AS high_price,
       CAST(min(ft.match_price) AS numeric(20,6)) AS low_price,
       CAST(coalesce(sum(ft.match_qty), 0) AS numeric) AS match_qty,
       CAST(count(*) AS bigint) AS trade_row_count,
       CAST(min(ft.exec_time) AS timestamp(6) without time zone) AS first_exec_time,
       CAST(max(ft.exec_time) AS timestamp(6) without time zone) AS last_exec_time
FROM dwh.fact_trades AS ft
JOIN dwh.dim_contract AS ct ON ct.contract_key = ft.contract_key
GROUP BY ft.trade_date_key, ft.contract_key, ct.contract_code, ct.contract_name, ct.commodity_code;

COMMENT ON VIEW mart.v_contract_daily_ohlc IS 'Giá mở, đóng, cao, thấp và khối lượng khớp theo hợp đồng mỗi ngày, tính từ fact_trades nối dim_contract.';
