# Dashboard HTML cục bộ

Dashboard_HTML là một file HTML tự chứa để xem báo cáo DWH trong trình duyệt khi không có Power BI. File
chứa sẵn CSS, JavaScript và dữ liệu, mở trực tiếp từ ổ đĩa, không cần server, tài khoản hay mạng. Dữ
liệu lấy từ kết quả đối soát của Phase 4 (`analytics/local/kpi_results.json`); việc sinh dashboard không
mở kết nối database nào.

Mọi đường dẫn dưới đây tương đối với thư mục gốc của Git_Repo. Tài liệu này được commit vào repo public
nên không chứa host, IP, cổng hay đường dẫn tuyệt đối của máy.

## 1. Vị trí file

| File | Nội dung |
|---|---|
| `analytics/local/dashboard/index.html` | Dashboard_HTML, ghi đè mỗi lần sinh |
| `analytics/local/mockup/index.html` | Dashboard_Mockup tĩnh của Phase 4, giữ nguyên |

Cả hai file nằm trong `analytics/local/`, bị `.gitignore` bỏ qua (Local_Only_Artifact).

## 2. Mở dashboard

- Double-click `analytics/local/dashboard/index.html` trong File Explorer. File mở bằng trình duyệt mặc
  định (Edge hoặc Chrome).
- Hoặc từ thư mục `analytics`, sinh lại rồi mở ngay:

  ```powershell
  $env:PYTHONIOENCODING = "utf-8"
  uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics dashboard --open
  ```

Trình duyệt cần bật JavaScript. Trang có Content-Security-Policy chặn mọi tải tài nguyên ngoài, nên
dashboard chạy được khi máy không có mạng.

## 3. Làm mới hằng ngày

| Cách | Lệnh | Khi nào dùng |
|---|---|---|
| Chuỗi hằng ngày | Trong thư mục `ops`: `dwh_ops run --job daily_chain` | Cách thường dùng. Bước `analytics` chạy `dwh_analytics run`, trong đó bước `dashboard` (sau `mockup`, trước `guide`) sinh lại Dashboard_HTML |
| Chỉ sinh lại dashboard | Trong thư mục `analytics`: `dwh_analytics dashboard` | Đã có `analytics/local/kpi_results.json`, chỉ muốn ghi lại file. Không cần Persistent_DWH đang chạy |

`dwh_ops`, `dwh_analytics` là viết tắt của lệnh `uv run` ở mục 2 với module tương ứng (xem
`ops/README.md` mục 1). Lệnh `dashboard` in đường dẫn tương đối và kích thước file vừa ghi. Khi thiếu
`analytics/local/kpi_results.json`, lệnh dừng với mã thoát 3: chạy `dwh_analytics reconcile` (hoặc cả
chuỗi) trước. Lỗi ghi file trả mã thoát 1 và file cũ giữ nguyên. Lệnh `run` không bao giờ tự mở trình
duyệt; chỉ `dashboard --open` mở.

Sau khi làm mới, bấm F5 trong trình duyệt nếu file đang mở.

## 4. Header

| Mục | Ý nghĩa |
|---|---|
| Dữ liệu đến ngày | Anchor_Date: ngày lớn nhất có lệnh hoặc dòng khớp trong DWH (`—` khi không có) |
| Cập nhật lúc | Thời điểm Phase 4 ghi `analytics/local/kpi_results.json`, theo giờ máy |
| Dashboard sinh lúc | Thời điểm sinh Dashboard_HTML |

Dữ liệu DEV nằm ở tương lai, nên các khoảng ngày tính từ Anchor_Date, không tính từ ngày hiện tại.

## 5. Ba tab

### Tổng quan thị trường (mở mặc định)

- Thẻ KPI: Tổng khối lượng khớp, Số dòng khớp, Số lệnh, Số lệnh khớp, Order-to-Trade Ratio (Số lệnh chia
  Số lệnh khớp, 6 chữ số thập phân, `—` khi Số lệnh khớp bằng 0).
- Biểu đồ đường khối lượng khớp theo ngày: mỗi ngày lịch một điểm, ngày không có giao dịch là 0.
- Donut và bảng phân bổ khối lượng khớp của lệnh theo nhóm hàng hóa. Nhóm chưa có mã hiển thị
  "(chưa phân loại)".

### Phân tích thành viên

- Biểu đồ cột Top 10 thành viên theo khối lượng khớp của lệnh, kèm khối lượng khớp Mua và Bán.
- Biểu đồ phân tán Số lệnh so với Số lệnh khớp theo thành viên.
- Bảng thành viên: hạng, mã, tên, Số lệnh, Số lệnh khớp, khối lượng khớp của lệnh, thị phần, khối lượng
  khớp Mua và Bán.
- Thành viên không xác định có trong mẫu số thị phần nhưng không được xếp hạng, như Power BI (PA4-03).
- Khi không xác định được mã Mua/Bán, cột ghi theo tên cột `buy_match_qty`/`sell_match_qty` kèm ghi
  chú dưới biểu đồ Top 10.

### Chi tiết hợp đồng

- Bảng OHLC theo ngày và hợp đồng: mã và tên hợp đồng, mã hàng hóa, giá mở cửa, cao nhất, thấp nhất,
  đóng cửa, khối lượng khớp, số dòng khớp. Giá không có hiển thị `—`; dòng khớp chưa gắn được hợp đồng
  hiển thị "(không xác định)".

## 6. Bộ lọc

| Bộ lọc | Áp dụng | Ghi chú |
|---|---|---|
| Khoảng ngày: 7, 30, 90 ngày, Tất cả | Mọi tab | Mặc định 30 ngày. 7/30/90 là số ngày lịch kết thúc tại Anchor_Date. Khi không có Anchor_Date, mặc định Tất cả |
| Từ ngày, Đến ngày, nút Áp dụng | Mọi tab | Khoảng tự chọn gồm hai đầu mút. Ngày bắt đầu sau ngày kết thúc thì hiện "Khoảng ngày không hợp lệ" và không hiển thị dòng nào |
| Nhóm hàng hóa (chọn một hoặc nhiều) | Donut và bảng theo nhóm | Thẻ KPI và biểu đồ đường không lọc theo nhóm vì dữ liệu tổng quan theo ngày không có chiều nhóm; trang có ghi chú điều này |
| Tìm thành viên | Bảng thành viên và biểu đồ phân tán | Tìm theo mã hoặc tên, không phân biệt hoa thường. Hạng và thị phần giữ nguyên khi tìm |
| Hợp đồng, Mã hàng hóa | Bảng OHLC | Chỉ hiện dòng của hợp đồng hoặc mã hàng hóa đã chọn |

Dòng ngày không xác định (`date_key = -1`) chỉ được tính ở khoảng Tất cả, như thẻ KPI toàn kỳ của Power
BI (PA4-06).

Khoảng Tất cả dùng số đã tính chính xác trong Python từ Analytics_View: thẻ KPI bằng đúng số của
`analytics/local/kpi_results.json`, Top 10 và thị phần lấy từ `v_member_market_share`. Khoảng khác được
trình duyệt cộng từ dòng theo ngày.

## 7. Bảng: sắp xếp và Xuất CSV

- Bấm tiêu đề cột để sắp xếp tăng dần; bấm lần nữa để đảo chiều. Ô trống luôn ở cuối. Thứ tự sắp xếp
  ổn định: các dòng bằng nhau giữ thứ tự cũ.
- Nút "Xuất CSV" tải về các dòng và cột đang hiển thị, theo thứ tự đang hiển thị. Tên file gồm tên bảng
  và khoảng ngày, ví dụ `thanh_vien_<từ ngày>-<đến ngày>.csv` (`all` khi không giới hạn).
- Định dạng CSV: UTF-8 có BOM, dấu phân cách `,`, chuỗi đặt trong dấu nháy kép theo RFC 4180, số ở dạng
  máy đọc (dấu `.` thập phân, không ngăn cách hàng nghìn), ô trống là giá trị không có.
- Ô chuỗi bắt đầu bằng `=`, `+`, `-`, `@`, tab hoặc CR được thêm tiền tố `'` để Excel không chạy công
  thức (chặn CSV formula injection).
- Mở trong Excel: double-click file thường hiển thị đúng tiếng Việt nhờ BOM. Nếu máy đặt dấu phân cách
  danh sách là `;`, dùng Data > From Text/CSV, chọn mã hóa UTF-8 (65001) và dấu phân cách Comma.

Trên màn hình, số hiển thị kiểu Việt Nam: `.` ngăn cách hàng nghìn, `,` thập phân, tối đa 6 chữ số thập
phân, giá trị không có là `—`. Rê chuột lên điểm, cột hay lát biểu đồ để xem nhãn và giá trị.

## 8. Banner cảnh báo

| Banner | Ý nghĩa | Xử lý |
|---|---|---|
| Đối soát view Phase 4: N view MISMATCHED | `analytics/local/reconciliation.json` có view lệch | Đọc file đó; chạy lại `dwh_analytics run` |
| Không đọc được kết quả đối soát view Phase 4 | Thiếu hoặc hỏng `analytics/local/reconciliation.json` | Chạy `dwh_analytics reconcile` |
| Đối soát nguồn lúc ...: N bảng SOURCE_DELETED (K khóa), M bảng không PASS | Kết quả `dwh_ops reconcile-source` có cảnh báo | Đọc `ops/local/source_reconciliation.json` theo `ops/README.md` mục 5 |
| Không đọc được kết quả đối soát nguồn | `ops/local/source_reconciliation.json` sai định dạng | Chạy lại `dwh_ops reconcile-source` |
| Chưa có kết quả đối soát nguồn | Chưa có `ops/local/source_reconciliation.json` | Chạy chuỗi hằng ngày |
| Dữ liệu đã cắt bớt: ... nhúng N/M dòng mới nhất | Một tập dữ liệu vượt Data_Cap | Xem mục 10 |
| Có số liệu vượt giới hạn hiển thị chính xác | Có số đo không đọc được hoặc từ 1e15 trở lên | Đối chiếu với `analytics/local/kpi_results.json` |

Thông tin đối soát nguồn là của lần chạy trước (PA-HD-10): trong chuỗi hằng ngày, bước `analytics`
chạy trước bước `reconcile-source`. Dashboard hiển thị thời điểm sinh của file đối soát nguồn để người
xem biết kết quả đó cũ tới đâu. Dashboard chỉ chứa số đếm của file này, không chứa tên bảng hay số đo.

## 9. Tên thành viên và chia sẻ (PA-HD-06)

Dashboard_HTML hiển thị tên thành viên. Đây là dữ liệu nội bộ có tính định danh, nên:

- Chỉ xem file trên máy này. Không gửi file qua email, chat, ổ chung, không đưa lên dịch vụ đám mây hay
  tenant cá nhân, không commit file.
- Người khác cần xem thì xem trên chính máy này.
- CSV xuất ra từ bảng thành viên cũng chứa tên thành viên; xử lý như Dashboard_HTML và xóa khi không
  dùng nữa.

## 10. Giới hạn đã biết

- **Số thực double**: khoảng ngày khác Tất cả được trình duyệt cộng bằng số thực double. Sai số không
  đáng kể khi giá trị dưới 1e15; từ ngưỡng đó dashboard hiện banner giới hạn chính xác. Số chính xác
  tuyệt đối là của khoảng Tất cả và của `analytics/local/kpi_results.json`.
- **Data_Cap**: số dòng nhúng tối đa mỗi tập là ngày 4000, thành viên–ngày 20000, nhóm–ngày 10000, OHLC
  5000, từ điển thành viên 5000, hợp đồng 5000. Vượt giới hạn thì giữ các ngày mới nhất (và dòng ngày
  không xác định) và hiện banner cắt bớt. File không quá 4 MB khi mỗi view không quá 300 dòng (dữ liệu
  DEV hiện tại) và không quá 10 MB ở trường hợp xấu nhất.
- **Thứ tự mã thành viên**: dashboard so sánh mã thành viên theo đơn vị mã UTF-16, còn Analytics_View
  sắp theo thứ tự byte (`COLLATE "C"`). Hai thứ tự trùng nhau với mọi ký tự thuộc Basic Multilingual
  Plane, nên chỉ có thể khác khi mã chứa ký tự ngoài vùng đó như emoji. Mã thành viên thật chỉ gồm chữ
  số nên không bị ảnh hưởng.
- **Bộ lọc nhóm**: không áp cho thẻ KPI và biểu đồ đường (mục 6).
- **Không kiểm tự động trên trình duyệt**: repo không có công cụ tự động hóa trình duyệt. Lõi tính toán
  JavaScript được test bằng cách so với mô hình Python trong `node`; phần giao diện được kiểm tĩnh và
  chạy smoke test trong `node` trên một DOM giả lập, nên bố cục, màu và cách trình duyệt thật vẽ trang
  không được kiểm. Sau mỗi thay đổi mã dashboard, mở file và xem bằng mắt.
- **Không tự làm mới**: trang không tự tải lại dữ liệu; sinh lại file rồi bấm F5.

## 11. Giao diện và phím tắt

### Bố cục

- **Header**: tên dashboard, ba ô thông tin của mục 4 và một ô nhãn môi trường. Nhãn môi trường
  (ví dụ DEV, STG, UAT, viết hoa, tối đa 16 ký tự) chỉ hiện khi dữ liệu nhúng có thông tin môi trường;
  khi không có thì ô này ẩn hoàn toàn. Hiện tại dữ liệu chưa mang thông tin này nên nhãn chưa hiện.
- **Banner** của mục 8 nằm ngay dưới header, có biểu tượng theo mức: thông tin, cảnh báo, lỗi.
- **Thanh bộ lọc** (Filter_Toolbar) dính ở đầu trang khi cuộn, gồm:
  - Bốn nút khoảng ngày: 7 ngày, 30 ngày, 90 ngày, Tất cả. Bấm là áp dụng ngay, ô Từ ngày và Đến ngày
    hiện khoảng tương ứng.
  - Ô "Từ ngày", "Đến ngày" và nút "Áp dụng" cho khoảng tự chọn. Để trống
    cả hai ô rồi bấm "Áp dụng" thì giữ nút khoảng ngày đang chọn.
  - Nút "Đặt lại": về khoảng mặc định (30 ngày, hoặc Tất cả khi không có Anchor_Date), ô Từ ngày và Đến
    ngày hiện lại khoảng mặc định đó, bỏ chọn nhóm hàng hóa, xóa ô tìm thành viên, bỏ chọn hợp đồng và
    mã hàng hóa, bỏ thứ tự sắp xếp của các bảng. Tab đang mở giữ nguyên.
  - Hàng bộ lọc theo tab, đổi khi chuyển tab: tab Tổng quan có các nút nhóm hàng hóa bật/tắt (mặc định
    bật tất cả); tab Thành viên có ô tìm thành viên (lọc sau khi ngừng gõ khoảng 0,2 giây); tab Hợp đồng
    có hai danh sách chọn Hợp đồng và Mã hàng hóa. Lựa chọn được giữ khi chuyển qua lại giữa các tab.
  - Dòng tóm tắt bộ lọc đang áp dụng: khoảng ngày (hoặc "tất cả (gồm dòng không xác định ngày)"), số
    nhóm đã chọn trên tổng số nhóm, chuỗi tìm, hợp đồng và mã hàng hóa đã chọn.
- **Ba tab** của mục 5 nằm dưới thanh bộ lọc.

### Thẻ KPI và dòng phụ "so với kỳ trước"

Mỗi thẻ KPI có một dòng phụ so sánh với kỳ trước. Kỳ trước là khoảng ngày liền trước khoảng đang xem,
cùng số ngày lịch. Ví dụ xem 30 ngày thì kỳ trước là 30 ngày ngay trước ngày bắt đầu.

- Dòng phụ ghi "▲ so với kỳ trước: +12,5%" khi tăng, "▼ so với kỳ trước: -3%" khi giảm, "so với kỳ
  trước: 0%" khi bằng. Phần trăm có 1 chữ số thập phân. Tăng tô màu xanh, giảm tô màu đỏ; riêng
  Order-to-Trade Ratio không tô màu vì tăng hay giảm không mang nghĩa tốt hay xấu.
- "Kỳ trước: không có dữ liệu" khi giá trị kỳ trước bằng 0 hoặc không có, hoặc khoảng ngày thiếu một
  đầu mút.
- Ở khoảng Tất cả, dòng phụ ghi "Toàn bộ dữ liệu" và không so sánh.

### Biểu đồ

- **Khối lượng khớp theo ngày** (tab Tổng quan): biểu đồ vùng có lưới ngang, nhãn trục số và nhãn ngày
  dạng ngày/tháng. Khi khoảng ngày có tối đa 60 ngày, mỗi ngày có một chấm.
- **Phân bổ theo nhóm hàng hóa**: donut, giữa vòng là tổng khối lượng khớp lệnh. Chú thích bên cạnh ghi
  từng nhóm với khối lượng và tỷ trọng (ví dụ "42,5%", không có dấu "+").
- **Top 10 thành viên**: thanh ngang khối lượng khớp lệnh, kèm giá trị ở cuối thanh. Dưới mỗi thanh có
  một thanh mảnh chia tỷ lệ Mua/Bán theo khối lượng khớp Mua và Bán; thanh mảnh màu xám khi không có số
  Mua/Bán. Rê chuột lên mã thành viên để xem tên.
- **Số lệnh so với Số lệnh khớp** (phân tán): mỗi chấm là một thành viên, chấm màu khác là thành viên
  không xác định. Đường nét đứt là đường chéo Số lệnh khớp = Số lệnh; chấm càng xa dưới đường chéo thì
  tỷ lệ lệnh khớp càng thấp.
- **Giá đóng cửa** (tab Chi tiết hợp đồng): chọn một hợp đồng trong danh sách Hợp đồng để xem biểu đồ
  đường giá đóng cửa theo ngày. Khi chưa chọn, ô này ghi "Chọn một hợp đồng để xem biểu đồ giá đóng cửa".

Tooltip biểu đồ:

- Biểu đồ khối lượng theo ngày và biểu đồ giá đóng cửa: rê chuột trên vùng vẽ để xem ngày (dạng
  DD/MM/YYYY) và giá trị. Bằng bàn phím: bấm Tab tới biểu đồ, rồi dùng phím mũi tên trái/phải để đi từng
  ngày, Home về ngày đầu, End tới ngày cuối. Rời chuột hoặc rời focus thì tooltip ẩn.
- Biểu đồ phân tán: rê chuột lên chấm, hoặc bấm Tab qua từng chấm, để xem mã thành viên, Số lệnh và Số
  lệnh khớp.
- Donut và Top 10: rê chuột lên lát hoặc thanh để xem nhãn và giá trị (tooltip của trình duyệt).

### Bảng OHLC: cột "Chiều" và Xuất CSV

Bảng OHLC có thêm cột "Chiều" so giá đóng cửa với giá mở cửa của cùng dòng: ▲ khi đóng cửa cao hơn,
▼ khi thấp hơn, ■ khi bằng, `—` khi thiếu một trong hai giá. Ô "Giá đóng cửa" và "Chiều" tô màu tăng
hoặc giảm. Khi Xuất CSV, cột "Chiều" ghi `up`, `down`, `flat` hoặc để trống, theo quy cách CSV của mục 7.

Mỗi bảng có ô đếm số dòng đang hiển thị cạnh nút "Xuất CSV". Cột đang sắp xếp có dấu ▲ (tăng dần) hoặc
▼ (giảm dần) ở tiêu đề.

### Bàn phím

| Phím | Ở đâu | Tác dụng |
|---|---|---|
| Tab, Shift+Tab | Toàn trang | Đi qua liên kết "Bỏ qua tới nội dung", bộ lọc, tab, biểu đồ, bảng. Phần tử có focus có viền rõ |
| Mũi tên trái/phải | Tab đang có focus | Chuyển sang tab trước/sau, vòng lại ở hai đầu |
| Home, End | Tab đang có focus | Chuyển tới tab đầu, tab cuối |
| Mũi tên trái/phải, Home, End | Biểu đồ đường đang có focus | Đi từng ngày, về ngày đầu, tới ngày cuối (tooltip) |
| Enter, Space | Nút nhóm hàng hóa | Bật/tắt nhóm. Trình đọc màn hình đọc được trạng thái bật/tắt của nút |
| Enter, Space | Nút "Áp dụng", "Đặt lại", "Xuất CSV", tiêu đề cột | Như bấm chuột |

### Chế độ tối

Dashboard tự theo cài đặt sáng/tối của hệ điều hành (Windows: Settings > Personalization > Colors >
Choose your mode), không có nút chuyển trong trang. Đổi cài đặt rồi bấm F5 nếu trình duyệt chưa tự đổi.
Khi hệ điều hành bật giảm chuyển động, hiệu ứng chuyển của trang cũng tắt.

### In

Bấm Ctrl+P để in tab đang mở. Bản in bỏ nút, ô nhập, thanh tab và tooltip; giữ header, banner, dòng
tóm tắt bộ lọc (để biết bản in dùng khoảng ngày nào), thẻ KPI, biểu đồ và toàn bộ dòng của bảng (không
cắt theo khung cuộn). Muốn in tab khác thì mở tab đó rồi in lại.

### Kích thước màn hình

Giao diện được thiết kế cho màn hình 1366×768 trở lên và vẫn dùng được ở chiều rộng khoảng 1024 px.
Khi cửa sổ hẹp lại, thẻ KPI xuống 3 rồi 2 cột, các biểu đồ đặt cạnh nhau chuyển thành xếp chồng. Bảng
rộng hơn màn hình thì cuộn ngang trong khung bảng.
