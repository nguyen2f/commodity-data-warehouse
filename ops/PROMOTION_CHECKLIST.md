# Promotion_Checklist: đưa DWH từ DEV cục bộ sang STG/UAT/PROD

Danh mục này liệt kê điều kiện cần có trước khi đưa DWH (schema `dwh`, `etl`, `mart`) từ Embedded_PG
cục bộ sang một môi trường khác. File không chứa chi tiết môi trường: host, cổng, tên database, tên
role thật, mật khẩu và đường dẫn của máy chỉ nằm trong vault hoặc biến môi trường của môi trường đích.

Lệnh `promotion-check` (chạy trong thư mục `ops`) kiểm tự động các điều kiện cục bộ ở mục 11 và kiểm
file này có đủ các mục bắt buộc. Lệnh không kết nối database nào. Các mục còn lại do Data_Engineer
xác nhận thủ công cùng người quản trị môi trường đích.

## 1. Đích PostgreSQL được quản lý

- [ ] Dùng một máy chủ PostgreSQL được quản lý thay cho Embedded_PG. Bản đã kiểm trên DEV là
  PostgreSQL 16.
- [ ] Ghi chú cho dịch vụ PostgreSQL được quản lý: đích có thể chạy major 15, 16 hoặc 17. Major khác 16
  chỉ được dùng sau khi Migration_Set `001`–`009` đã được kiểm trên chính đích đó (mục 7) trước khi nạp
  dữ liệu.
- [ ] Kết nối tới đích bắt buộc dùng SSL (`sslmode` tối thiểu `require`); không chấp nhận kết nối
  không mã hóa.
- [ ] Khi đi qua connection pooler, dùng chế độ session; chế độ transaction không giữ thiết lập phiên
  và phiên read-only giữa các transaction.
- [ ] Đích DWH là database riêng của dự án, khác máy chủ và cổng của database nguồn.

## 2. Cấu hình `DWH_DB_*`

- [ ] Đặt đủ năm biến `DWH_DB_HOST`, `DWH_DB_PORT`, `DWH_DB_NAME`, `DWH_DB_USER`, `DWH_DB_PASSWORD`
  (đích External của Phase 3). Thiếu một biến thì Phase 3 từ chối chạy.
- [ ] Giá trị chỉ nằm trong Env_File của môi trường đích hoặc vault, không nằm trong Git_Repo.
- [ ] Chạy `etl_pipeline dwh-status` để xác nhận đích External được nhận diện trước lần nạp đầu.

## 3. Role read-only riêng trên nguồn

- [ ] ETL đọc database nguồn bằng một role riêng chỉ có quyền `SELECT` trên các bảng cần trích xuất,
  không có quyền ghi, không sở hữu đối tượng nào.
- [ ] Role nguồn có `default_transaction_read_only = on`; lớp read-only của Phase 1 vẫn xác nhận
  `transaction_read_only = on` ở mỗi phiên.
- [ ] Công cụ báo cáo (Power BI) dùng một role đọc riêng trên đích DWH, chỉ `USAGE` trên `mart` và
  `SELECT` trên view của `mart`, không có quyền ghi.

## 4. Secret trong vault hoặc biến môi trường

- [ ] Mật khẩu và chuỗi kết nối được cấp qua vault hoặc biến môi trường của tiến trình, không ghi vào
  file Committable, log hay báo cáo.
- [ ] Chạy `hygiene` của Phase 2, 3, 4, 5 sau khi cấu hình để xác nhận không có Secret, host hay IP
  trong Committable_File.
- [ ] Thay mật khẩu theo chu kỳ của môi trường đích; không dùng lại mật khẩu DEV.

## 5. Sao lưu trước khi áp dụng migration

- [ ] Sao lưu toàn bộ database đích (bản dump hoặc snapshot của dịch vụ) ngay trước mỗi lần áp dụng
  Migration_Set.
- [ ] Thử khôi phục bản sao lưu trên một database tạm trước lần promote đầu tiên.

## 6. Thứ tự áp dụng Migration_Set

- [ ] Áp dụng đúng thứ tự `001` → `002` → `003` → `004` → `005` → `006` → `007` → `008` → `009` bằng `apply_migrations`
  của Phase 3; không áp dụng file lẻ bằng tay.
- [ ] Không sửa Migration_File đã áp dụng; thay đổi mới là Migration_File mới với số thứ tự kế tiếp.

## 7. Kiểm idempotent sau khi áp dụng

- [ ] Áp dụng Migration_Set hai lần liên tiếp; lần hai không đổi số dòng của bảng nào.
- [ ] `verify_schema` (Phase 3) trả danh sách rỗng: catalog của đích khớp Schema_Manifest.
- [ ] `diff_views` (Phase 4) trả danh sách rỗng: view của `mart` khớp View_Manifest.
- [ ] Có khác biệt thì dừng promote và báo lại, không viết đường vòng trên đích.

## 8. Rollback

- [ ] Migration_Set cấm `DROP`, nên không có script rollback. Khôi phục bằng bản sao lưu ở mục 5, hoặc
  sửa tiến bằng một Migration_File mới.
- [ ] View của `mart` chỉ được thêm cột ở cuối; đổi tên, xóa hay đổi thứ tự cột cần một kế hoạch
  riêng có bản sao lưu.

## 9. Thay đổi cần có ở Analytics_Tool và Ops_Tool

- [ ] Analytics_Tool (Phase 4) và Ops_Tool (Phase 5) hiện từ chối đích External (`EXTERNAL_TARGET_REFUSED`).
  Trước khi promote cần bổ sung hỗ trợ đích External cho hai công cụ, giữ phiên đọc
  `transaction_read_only = on`, guard SSL và guard không trùng máy chủ nguồn.
- [ ] Ops_Tool cần bỏ bước `dwh-ensure` (chỉ dành cho Embedded_PG) và đo dung lượng bằng thông tin của
  dịch vụ thay cho thư mục dữ liệu cục bộ.

## 10. Lập lịch trên server

- [ ] Chạy chuỗi hằng ngày trên server (không trên máy cá nhân) bằng bộ lập lịch của môi trường đích.
- [ ] Khi dùng Airflow: mỗi Step của Job_Definition là một task, `depends_on` thành phụ thuộc giữa các
  task, Retry_Policy thành `retries` và `retry_delay`, `timeout_s` thành `execution_timeout`; `health`
  chạy với trigger rule tương ứng `run_if = always`.
- [ ] Chỉ một lần chạy tại một thời điểm (tương đương Run_Lock và `MultipleInstancesPolicy IgnoreNew`).

## 11. Kiểm tra tự động trước khi promote

- [ ] `test-all` đã chạy trên đúng mã sẽ promote: bốn bộ test exit 0, Committable_Fingerprint khớp.
- [ ] Migration_Set có số thứ tự liên tiếp, không có finding của `migrations.lint` và `lint_views`.
- [ ] Vệ sinh công bố Phase 2, 3, 4, 5 không có finding.
- [ ] Chain_Run `SUCCEEDED` gần nhất trong thời hạn `max_evidence_age_days` của Health_Thresholds.
- [ ] Source_Reconciliation_File gần nhất: mọi bảng `PASS`.
- [ ] Reconciliation_File của Phase 4: mọi view `MATCHED`.
- [ ] `promotion-check` trả mã thoát 0.

## 12. Môi trường theo nhánh

- [ ] `promotion-check` có kiểm tra `PC_ENVIRONMENT` đạt: Env_Guard đạt và Env_Marker của
  Ops_Local_Root, Warehouse_Local_Root, Persistent_DWH_Dir bằng Active_Environment của nhánh hiện tại.
- [ ] Khóa `environment` của Promotion_Check_File là môi trường sẽ promote.
- [ ] Mã được đưa lên bằng merge theo trình tự `feature/*` → `dev` → `stg`/`uat`; tool không tạo,
  checkout hay merge nhánh. Môi trường `prod` không được hỗ trợ.
- [ ] `config/environments.json` giống nhau trên mọi nhánh: `dev`→`dev`, `stg`→`stg`, `uat`→`uat`,
  `feature/*`→`dev`; nhánh khác (ví dụ `main`) bị từ chối. `lookback_days` của môi trường đích đúng ý định.
- [ ] `dwh_ops env` sau khi checkout nhánh đích: đúng môi trường, đúng tên Env_Secret_File, các thư mục
  cục bộ có hậu tố `.<tên>` (`stg`/`uat`) và Env_Marker không báo lỗi.
- [ ] Env_Secret_File `.env.stg`/`.env.uat` có `ENV_LABEL` bằng `STG`/`UAT`, `CCP_DB_*` khác DEV (không
  bị `ENV_SOURCE_SAME_AS_DEV`), và không được commit (`git check-ignore` xác nhận).
- [ ] Persistent_DWH của DEV đã dừng (`etl_pipeline dwh-stop`) trước khi checkout; một working copy chỉ
  chạy một môi trường tại một thời điểm.
- [ ] Chuỗi trên môi trường đích chạy bằng `dwh_ops run --job daily_chain --expect-env <tên>`; tác vụ
  lịch (nếu có) tên `DWH Daily Chain <Env_Label>` và có `--expect-env`.
- [ ] Dashboard, Ops_Report và Checkpoint_Report hiển thị đúng nhãn môi trường đích.
