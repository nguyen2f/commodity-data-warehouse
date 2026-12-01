// Power_BI_Template: truy vấn Power Query (M) cho các Analytics_View của schema mart.
//
// Tài liệu dạng section document của M: mỗi thành viên "shared" là một query trong Power BI Desktop.
// Cách dùng (chi tiết trong analytics/powerbi/README.md):
//   1. Home > Transform data > Manage Parameters: tạo DwhServer và DwhDatabase (kiểu Text, Required,
//      để trống giá trị hiện tại cho tới khi nhập giá trị cục bộ lấy từ lệnh "guide").
//   2. Mỗi view: New Source > Blank Query, đặt tên query bằng tên view, mở Advanced Editor
//      và dán phần từ "let" tới "Data" của khối "// query: <view>" tương ứng.
//   3. Chế độ kết nối: Import.
//
// Tệp này không chứa host, địa chỉ, cổng hay mật khẩu. Giá trị kết nối chỉ nhập qua tham số.

section DwhMart;

// parameter: DwhServer (dạng <host loopback>:<cổng> do lệnh guide in ra)
shared DwhServer = "" meta [IsParameterQuery = true, Type = "Text", IsParameterQueryRequired = true];

// parameter: DwhDatabase (tên database do lệnh guide in ra)
shared DwhDatabase = "" meta [IsParameterQuery = true, Type = "Text", IsParameterQueryRequired = true];

// query: v_calendar
shared v_calendar =
    let
        Source = PostgreSQL.Database(DwhServer, DwhDatabase),
        Data = Source{[Schema = "mart", Item = "v_calendar"]}[Data]
    in
        Data;

// query: v_powerbi_trading_overview
shared v_powerbi_trading_overview =
    let
        Source = PostgreSQL.Database(DwhServer, DwhDatabase),
        Data = Source{[Schema = "mart", Item = "v_powerbi_trading_overview"]}[Data]
    in
        Data;

// query: v_member_activity
shared v_member_activity =
    let
        Source = PostgreSQL.Database(DwhServer, DwhDatabase),
        Data = Source{[Schema = "mart", Item = "v_member_activity"]}[Data]
    in
        Data;

// query: v_member_market_share
shared v_member_market_share =
    let
        Source = PostgreSQL.Database(DwhServer, DwhDatabase),
        Data = Source{[Schema = "mart", Item = "v_member_market_share"]}[Data]
    in
        Data;

// query: v_commodity_group_activity
shared v_commodity_group_activity =
    let
        Source = PostgreSQL.Database(DwhServer, DwhDatabase),
        Data = Source{[Schema = "mart", Item = "v_commodity_group_activity"]}[Data]
    in
        Data;

// query: v_contract_daily_ohlc
shared v_contract_daily_ohlc =
    let
        Source = PostgreSQL.Database(DwhServer, DwhDatabase),
        Data = Source{[Schema = "mart", Item = "v_contract_daily_ohlc"]}[Data]
    in
        Data;
