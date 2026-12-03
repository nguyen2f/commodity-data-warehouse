# Power BI – Hướng dẫn kết nối và đặc tả dashboard (Phase 4)

Tài liệu này là Power_BI_Guide của Phase 4. Dashboard đọc 6 Analytics_View trong schema `mart` của DWH cục bộ (Persistent_DWH). Repo không có file `.pbix`; bạn dựng báo cáo trong Power BI Desktop từ ba file trong thư mục này:

| File | Nội dung |
|---|---|
| `connection_template.pq` | Truy vấn Power Query (M) có tham số `DwhServer`, `DwhDatabase`, một query cho mỗi view |
| `measures.dax` | Các measure DAX của dashboard |
| `README.md` | Hướng dẫn này: kết nối, quan hệ, 3 trang dashboard, cơ sở tính KPI, Dropped_KPI |

Tài liệu không chứa host, địa chỉ IP, cổng hay mật khẩu. Giá trị kết nối thật của máy bạn nằm trong `docs/POWER_BI_GUIDE.md` (Local_Power_BI_Guide, bị `.gitignore` bỏ qua), sinh bằng lệnh `guide` ở mục 1.

Cột, kiểu và grain của mỗi view được khai báo trong `analytics/view_manifest.json`. Measure và query chỉ dùng bảng và cột có trong file đó; lệnh `lint` kiểm tĩnh điều này.

## 1. Chuẩn bị

1. Persistent_DWH đang chạy và đã có schema `mart`. Từ thư mục `analytics`, áp dụng view và kiểm đối soát:

   ```powershell
   $env:PYTHONIOENCODING = "utf-8"
   uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics mart-apply
   uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics reconcile
   ```

2. Lấy giá trị kết nối cục bộ:

   ```powershell
   uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics guide
   ```

   Lệnh ghi `docs/POWER_BI_GUIDE.md` gồm `DwhServer` (dạng `<host loopback>:<cổng>`), `DwhDatabase`, user kết nối và KPI tóm tắt (có Anchor_Date). Cổng có thể đổi sau mỗi lần Persistent_DWH khởi chạy lại; khi đó chạy lại `guide` và cập nhật tham số `DwhServer`.

3. Power BI Desktop cài trên **cùng máy** với Persistent_DWH, vì server chỉ nghe trên loopback. Power BI Desktop bản hiện hành đã kèm driver PostgreSQL, không cần cài thêm.

4. Credential: khi Power BI hỏi, chọn loại **Database**, nhập user lấy từ `docs/POWER_BI_GUIDE.md`. Server cục bộ dùng xác thực trust trên loopback nên không có mật khẩu riêng; không lưu mật khẩu thật nào vào báo cáo.

5. Tắt mã hóa kết nối: server cục bộ không bật SSL. Trong File > Options and settings > Data source settings, chọn nguồn PostgreSQL > Edit Permissions, bỏ chọn **Encrypt connections**. Nếu Power BI báo không hỗ trợ kết nối mã hóa và hỏi kết nối không mã hóa, chọn OK.

## 2. Tạo tham số và dán template

1. Home > Transform data để mở Power Query Editor.
2. Manage Parameters > New, tạo hai tham số:

   | Tên | Type | Required | Current value |
   |---|---|---|---|
   | `DwhServer` | Text | Có | giá trị `DwhServer` trong `docs/POWER_BI_GUIDE.md` |
   | `DwhDatabase` | Text | Có | giá trị `DwhDatabase` trong `docs/POWER_BI_GUIDE.md` |

   Template khai báo hai tham số với giá trị mặc định rỗng; giá trị thật chỉ nhập trong Power BI Desktop của bạn.

3. Với mỗi khối `// query: <view>` trong `connection_template.pq`: New Source > Blank Query, đổi tên query thành đúng tên view (ví dụ `v_calendar`), mở Advanced Editor và dán phần từ `let` tới `Data` của khối đó. Mỗi query gọi `PostgreSQL.Database(DwhServer, DwhDatabase)` rồi điều hướng `Schema = "mart"`, `Item = "<view>"`.
4. Kiểm 6 query: `v_calendar`, `v_powerbi_trading_overview`, `v_member_activity`, `v_member_market_share`, `v_commodity_group_activity`, `v_contract_daily_ohlc`.
5. Close & Apply.

## 3. Chế độ Import

Dùng chế độ **Import** (không dùng DirectQuery). View tính KPI từ bảng Fact mỗi lần truy vấn; Import đọc một lần khi refresh và dữ liệu DWH cục bộ chỉ đổi khi ETL Phase 3 chạy lại. Sau mỗi lần ETL, bấm Refresh.

Kiểu cột của view được ép tường minh trong View_Migration nên ổn định giữa các lần refresh. Cột `numeric` được Power BI nhận là Decimal Number; cột tỷ số nên đặt định dạng 6 chữ số thập phân (Order-to-Trade Ratio) hoặc phần trăm (thị phần, tỷ trọng).

## 4. Quan hệ mô hình

Trong Model view, tạo quan hệ (tắt Autodetect nếu Power BI tạo quan hệ khác):

| Từ (phía 1) | Tới (phía nhiều) | Cardinality | Cross filter |
|---|---|---|---|
| `v_calendar[date_key]` | `v_powerbi_trading_overview[date_key]` | Many to one (*:1) | Single |
| `v_calendar[date_key]` | `v_member_activity[date_key]` | Many to one (*:1) | Single |
| `v_calendar[date_key]` | `v_commodity_group_activity[date_key]` | Many to one (*:1) | Single |
| `v_calendar[date_key]` | `v_contract_daily_ohlc[date_key]` | Many to one (*:1) | Single |
| `v_member_market_share[member_code]` | `v_member_activity[member_code]` | Many to one (*:1) | Single |

`v_powerbi_trading_overview` có grain `date_key` nên Power BI có thể đề xuất 1:1; đổi sang Many to one với `v_calendar` là phía một để bộ lọc chỉ đi từ lịch xuống.

`v_member_market_share` không có ngày: là thị phần và hạng trên toàn bộ thời gian. Thị phần và hạng theo kỳ đang lọc dùng measure trên `v_member_activity`.

Dòng `date_key = -1` (ngày không xác định) được giữ trong view để tổng khớp với Fact. Biểu đồ theo ngày đặt bộ lọc `v_calendar[date_key]` khác `-1`; thẻ KPI toàn kỳ không lọc.

Sau khi tạo quan hệ, dán `measures.dax` vào DAX query view rồi chọn "Update model with changes", hoặc tạo từng measure bằng New measure trên đúng bảng ghi sau `MEASURE`.

## 5. Đặc tả 3 trang dashboard

### Trang 1: Tổng quan thị trường

| Visual | View / trường | Measure |
|---|---|---|
| Thẻ KPI "Tổng khối lượng khớp" | `v_powerbi_trading_overview` | `[Tổng khối lượng khớp]` |
| Thẻ KPI "Số lệnh" | `v_powerbi_trading_overview` | `[Số lệnh]` |
| Thẻ KPI "Số lệnh khớp" | `v_powerbi_trading_overview` | `[Số lệnh khớp]` |
| Thẻ KPI "Order-to-Trade Ratio" | `v_powerbi_trading_overview` | `[Order-to-Trade Ratio]` |
| Biểu đồ đường khối lượng khớp 30 ngày | Trục X `v_calendar[full_date]`; lọc `full_date` từ Anchor_Date − 29 ngày tới Anchor_Date và `date_key` khác `-1` | `[Tổng khối lượng khớp]` |
| Biểu đồ donut phân bổ nhóm hàng hóa | Legend `v_commodity_group_activity[commodity_group_code]` | `[KL khớp của lệnh (nhóm hàng)]`, tooltip `[Tỷ trọng nhóm hàng]` |
| Slicer kỳ | `v_calendar[full_date]` (Between) | |

Anchor_Date là ngày lớn nhất có lệnh hoặc dòng khớp trong DWH (PA4-04), in trong `docs/POWER_BI_GUIDE.md`. Cửa sổ 30 ngày là 30 ngày lịch kết thúc tại Anchor_Date, không tính theo ngày hiện tại vì dữ liệu DEV nằm ở tương lai.

### Trang 2: Phân tích thành viên

| Visual | View / trường | Measure |
|---|---|---|
| Biểu đồ cột Top 10 thành viên | Trục X `v_member_market_share[member_code]` (nhãn `member_name`); lọc `v_member_market_share[is_top10]` = True; sắp theo `v_member_market_share[rank_no]` | `v_member_market_share[exec_qty]`, `[KL khớp Mua]`, `[KL khớp Bán]` |
| Biểu đồ phân tán Số lệnh so với Số lệnh khớp | Values (Details) `v_member_activity[member_code]` | Trục X `[Số lệnh (thành viên)]`, trục Y `[Số lệnh khớp (thành viên)]` |
| Bảng thị phần | `v_member_market_share[member_code]`, `member_name`, `rank_no`, `exec_qty` | `[Thị phần toàn kỳ]`; theo kỳ đang lọc: `[Thị phần thành viên]`, `[Hạng thành viên]` |

Cột Mua/Bán ghi nhãn theo tên cột nguồn của view: `buy_match_qty` (khối lượng khớp chiều Mua) và `sell_match_qty` (khối lượng khớp chiều Bán), lấy từ bảng tổng hợp ngày mà ETL đã tính.

Thành viên không xác định (`is_unknown_member` = True) có trong mẫu số thị phần nhưng không được xếp hạng (PA4-03). Trên DEV mọi lệnh đều có thành viên nên dòng này thường bằng 0.

### Trang 3: Chi tiết hợp đồng

| Visual | View / trường | Measure |
|---|---|---|
| Bảng ma trận OHLC | Hàng `v_calendar[full_date]`, `v_contract_daily_ohlc[contract_code]`; cột giá trị `open_price`, `close_price`, `high_price`, `low_price` (Don't summarize hoặc First), `match_qty`, `trade_row_count` | không cần measure (grain ngày–hợp đồng) |
| Slicer hợp đồng | `v_contract_daily_ohlc[contract_code]`, `commodity_code` | |

Giá mở cửa và đóng cửa là `match_price` của dòng khớp sớm nhất và muộn nhất theo (`exec_time`, `trade_id`). Dòng `contract_key = -1` là các dòng khớp chưa gắn được hợp đồng; trên DEV phần lớn dòng khớp thuộc nhóm này.

## 6. Cơ sở tính KPI

Trade_Basis tính từ `dwh.fact_trades`; Order_Basis tính từ `dwh.fact_orders`; Summary tính từ `dwh.fact_daily_trading_summary`.

| KPI | Cơ sở | View / cột | Measure DAX |
|---|---|---|---|
| Tổng khối lượng khớp | Trade_Basis | `v_powerbi_trading_overview[match_qty]` | `[Tổng khối lượng khớp]` |
| Số dòng khớp | Trade_Basis | `v_powerbi_trading_overview[trade_row_count]` | `[Số dòng khớp]` |
| Số lệnh | Order_Basis | `v_powerbi_trading_overview[order_count]` | `[Số lệnh]` |
| Số lệnh khớp (lệnh có `exec_qty > 0`) | Order_Basis | `v_powerbi_trading_overview[executed_order_count]` | `[Số lệnh khớp]` |
| Khối lượng đặt | Order_Basis | `v_powerbi_trading_overview[order_qty]` | `[KL đặt]` |
| Khối lượng khớp của lệnh | Order_Basis | `v_powerbi_trading_overview[exec_qty]` | `[KL khớp của lệnh]` |
| Khối lượng hủy | Order_Basis | `v_powerbi_trading_overview[cancel_qty]` | `[KL hủy]` |
| Order_To_Trade_Ratio | Order_Basis | `v_powerbi_trading_overview[order_to_trade_ratio]`, `v_member_activity[order_to_trade_ratio]` | `[Order-to-Trade Ratio]`, `[Order-to-Trade Ratio (thành viên)]` |
| Thị phần và xếp hạng thành viên | Order_Basis | `v_member_market_share[share_ratio]`, `rank_no`, `is_top10`; theo kỳ: `v_member_activity[exec_qty]` | `[Thị phần toàn kỳ]`, `[Thị phần thành viên]`, `[Hạng thành viên]` |
| Khối lượng khớp Mua/Bán theo thành viên | Summary | `v_member_activity[buy_match_qty]`, `v_member_activity[sell_match_qty]` | `[KL khớp Mua]`, `[KL khớp Bán]` |
| Phân bổ nhóm hàng hóa | Order_Basis | `v_commodity_group_activity[exec_qty]` theo `commodity_group_code` | `[KL khớp của lệnh (nhóm hàng)]`, `[Tỷ trọng nhóm hàng]` |
| OHLC theo hợp đồng và ngày | Trade_Basis | `v_contract_daily_ohlc` | không cần measure |

Quy tắc chung:

- Giá trị NULL tính là 0 trong mọi tổng.
- Order_To_Trade_Ratio = Số lệnh / Số lệnh khớp. Trong view: làm tròn 6 chữ số thập phân, NULL khi Số lệnh khớp bằng 0 (PA4-02). Trong DAX: `DIVIDE`, BLANK khi mẫu số bằng 0. Khi gộp nhiều ngày hay nhiều thành viên, dùng measure, không cộng hay lấy trung bình cột tỷ số.
- Tổng khối lượng khớp là tổng `match_qty`, không chia đôi (PA4-01).
- Thị phần và hạng gộp theo `member_code` qua mọi phiên bản thành viên; tên hiển thị lấy từ phiên bản hiện hành (PA4-03).
- Nhóm hàng hóa hiển thị bằng `commodity_group_code` thô; nhóm NULL là một nhóm riêng (PA4-05).
- Khối lượng khớp của lệnh (Order_Basis) và Tổng khối lượng khớp (Trade_Basis) đến từ hai bảng nguồn khác nhau nên không khớp nhau và không được đối soát chéo (PA4-08).

## 7. Dropped_KPI

Các thành phần của kế hoạch gốc dưới đây không xây vì DWH không có nguồn:

| Thành phần | Trạng thái | Lý do |
|---|---|---|
| Giá trị giao dịch (Turnover) VND/USD và thẻ KPI giá trị | LOẠI | Schema_Manifest không có cột giá trị giao dịch hay tỷ giá; Phase 2 đã loại `trading_value_vnd`, `trading_value_usd`, `total_match_value` (PA-05). `exec_amount` của `fact_orders` không dùng thay vì đơn vị tiền tệ chưa xác nhận |
| Donut cơ cấu giá trị giao dịch theo nhóm hàng hóa | THAY THẾ | Dùng khối lượng khớp của lệnh (`exec_qty`) theo `commodity_group_code` |
| Tên nhóm hàng (Nông sản, Kim loại, Năng lượng) | LOẠI khỏi file công bố | Diễn giải cần tra bảng mã nguồn (PA4-05); dashboard hiển thị mã nhóm thô |
| Phân loại thành viên | LOẠI | `member_type` bị loại ở Phase 2 |
| Chỉ số theo ngày giao dịch | LOẠI | `is_trading_day` bị loại ở Phase 2; dashboard dùng ngày lịch |

## 8. Xử lý sự cố

| Hiện tượng | Cách xử lý |
|---|---|
| Không kết nối được sau khi khởi chạy lại Persistent_DWH | Chạy lại `guide`, cập nhật `DwhServer` với cổng mới, Refresh |
| Lỗi liên quan SSL hoặc mã hóa | Bỏ chọn Encrypt connections như mục 1 bước 5 |
| Không thấy schema `mart` | Chạy `mart-apply` (mục 1) |
| Số liệu khác `docs/POWER_BI_GUIDE.md` | Refresh báo cáo; kiểm `analytics/local/reconciliation.json` có 6 view `MATCHED` |

## 9. Xem báo cáo không cần Power BI

Khi máy không có Power BI Desktop hoặc không có license, xem báo cáo bằng Dashboard_HTML: file
`analytics/local/dashboard/index.html` mở bằng trình duyệt, không cần server hay mạng. Dashboard có cùng
3 trang như mục 5 và dùng cùng cơ sở tính KPI như mục 6, đọc dữ liệu đã đối soát của Phase 4. File được
sinh lại mỗi lần chạy `dwh_analytics run` hoặc `dwh_analytics dashboard`.

Cách mở, làm mới, bộ lọc, xuất CSV và giới hạn: xem `analytics/DASHBOARD.md`.
