# Operation_Guide: vận hành DWH hằng ngày (Phase 5)

Tài liệu này hướng dẫn Data_Engineer vận hành chuỗi DWH hằng ngày trên máy DEV cục bộ bằng Ops_Tool
(package `dwh_ops` trong thư mục `ops`). File được commit vào repo public nên không chứa host, IP,
cổng, mật khẩu, tên schema nguồn hay đường dẫn tuyệt đối của máy. Bản kèm chi tiết cục bộ (đường dẫn
Git_Repo, đường dẫn `uv`, trạng thái hiện tại) do lệnh `guide` sinh ra tại `docs/OPERATION_GUIDE.md`
và không được commit.

Mọi đường dẫn dưới đây tương đối với thư mục gốc của Git_Repo.

## 1. Quy ước lệnh

Mọi lệnh Phase 5 chạy trong thư mục `ops`. Trong PowerShell, đặt mã hóa output trước khi chạy (console
cp1252 không in được tiếng Việt):

```powershell
$env:PYTHONIOENCODING = "utf-8"
$UV = "uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10"
```

Trong tài liệu, `dwh_ops <lệnh>` là viết tắt của:

```powershell
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops <lệnh>
```

Tương tự, `etl_pipeline <lệnh>` chạy trong thư mục `etl` và `dwh_analytics <lệnh>` chạy trong thư mục
`analytics`, cùng tiền tố `uv run` ở trên.

Ranh giới an toàn của Ops_Tool:

- CCP_DB chỉ được đọc qua lớp read-only của Phase 1 (`sql_guard`, phiên
  `transaction_read_only = on`). Ops_Tool không ghi vào CCP_DB và không kết nối PROD. CCP_DB của STG/UAT
  chỉ được đọc khi đang checkout nhánh `stg`/`uat` với Env_Secret_File của nó (mục 13).
- Dữ liệu DWH chỉ đổi qua `etl_pipeline run` (Phase 3) và `dwh_analytics run` (Phase 4). Các lệnh
  riêng của Phase 5 chỉ đọc DWH.
- Ops_Tool không đăng ký Task Scheduler, không chạy lệnh git ghi và không in giá trị nào của `.env`.

## 2. Vận hành hằng ngày

Chuỗi hằng ngày khai báo trong `ops/jobs/daily_chain.json` (Job_Definition) gồm năm bước chạy tuần tự:

| Bước | Lệnh | Phụ thuộc | Điều kiện chạy | Timeout | Retry |
|---|---|---|---|---|---|
| `dwh-ensure` | `dwh_ops dwh-ensure` | — | phụ thuộc đạt | 300 s | không |
| `etl` | `etl_pipeline run` | `dwh-ensure` | phụ thuộc đạt | 3600 s | 3 lần khi mã thoát 6 |
| `analytics` | `dwh_analytics run` | `etl` | phụ thuộc đạt | 1800 s | không |
| `reconcile-source` | `dwh_ops reconcile-source` | `etl` | phụ thuộc đạt | 1800 s | 3 lần khi mã thoát 6 |
| `health` | `dwh_ops health` | — | luôn chạy | 600 s | không |

- Bước có phụ thuộc không `SUCCEEDED` nhận `SKIPPED`. `analytics` lỗi không chặn `reconcile-source`.
- `health` luôn chạy để ghi tình trạng, kể cả khi chuỗi lỗi.
- Retry chỉ áp dụng cho mã thoát 6 của bước đọc CCP_DB (CCP_DB không kết nối được), với khoảng chờ
  60 s, 120 s, 240 s (trần 600 s). Mã thoát 6 của `dwh_analytics` mang nghĩa khác (Persistent_DWH không
  khởi chạy được) nên không được retry.
- Bước chạy quá timeout bị kết thúc cả cây tiến trình, trừ tiến trình `postgres` của Persistent_DWH;
  bước đó nhận `TIMEOUT` và không retry.
- Thời lượng xấu nhất của chuỗi là 25140 giây (dưới trần 8 giờ của Scheduler_Definition).
- Chuỗi `SUCCEEDED` khi và chỉ khi mọi bước `SUCCEEDED`.

Quy trình mỗi ngày:

1. Chuỗi chạy tự động theo Scheduler_Definition (mục 9) hoặc chạy tay bằng `dwh_ops run --job daily_chain`.
2. Đọc `ops/local/ops_report.md` (mục 5). Chuỗi `SUCCEEDED` thì không cần làm gì thêm.
3. Chuỗi `FAILED`: xem bước đầu tiên không `SUCCEEDED`, mở Step_Log của bước đó và tra bảng xử lý sự
   cố ở mục 12.
4. Xem báo cáo: sau khi chuỗi chạy xong, mở `analytics/local/dashboard/index.html` bằng double-click
   (Dashboard_HTML, sinh lại ở bước `analytics`). Khi bước `analytics` không `SUCCEEDED`, file có thể còn là
   bản của lần chạy trước; header "Dữ liệu đến ngày" và "Cập nhật lúc" cho biết dữ liệu của lần nào. Thông
   tin đối soát nguồn trên dashboard là của lần chạy trước vì bước `analytics` chạy trước
   `reconcile-source`. Hướng dẫn chi tiết: `analytics/DASHBOARD.md`.

## 3. Khởi chạy và dừng Persistent_DWH

Persistent_DWH là Embedded_PG (PostgreSQL 16, chỉ loopback) với data dir tại `warehouse/local/dwh_pg/`.

| Việc | Lệnh | Ghi chú |
|---|---|---|
| Khởi chạy hoặc dùng lại | `dwh_ops dwh-ensure` | Xử lý `START_TIMEOUT` và `AssertionError` khi khôi phục (mục 7); mã thoát 0 khi server chạy |
| Xem trạng thái | `etl_pipeline dwh-status` | Không khởi chạy server |
| Dừng | `etl_pipeline dwh-stop` | Dừng bằng `pg_ctl`; data dir giữ nguyên |

Chuỗi hằng ngày không dừng Persistent_DWH sau khi chạy xong. Chỉ `etl_pipeline dwh-stop` dừng server.
Không xóa `warehouse/local/dwh_pg/` và không kết thúc tiến trình `postgres` bằng tay.

## 4. Chạy chuỗi và Dry_Run

| Mục đích | Lệnh |
|---|---|
| Kiểm Job_Definition và in kế hoạch (Dry_Run) | `dwh_ops plan` hoặc `dwh_ops run --dry-run` |
| Chạy chuỗi | `dwh_ops run --job daily_chain` |
| Chỉ định `uv` khi không có trong `PATH` | `dwh_ops run --job daily_chain --uv <đường dẫn uv>` |
| Sinh lại Ops_Report từ lần chạy cuối | `dwh_ops report` |

Dry_Run kiểm Job_Definition (Command_Allow_List, phụ thuộc, timeout, Retry_Policy, thời lượng xấu
nhất) và in từng bước theo thứ tự chạy kèm dãy backoff. Dry_Run không chạy bước nào, không tạo
Run_Lock, không ghi Run_History và không kết nối database. Nên chạy `plan` sau mỗi lần sửa
`ops/jobs/daily_chain.json`.

Lệnh của mỗi bước bị giới hạn bởi Command_Allow_List trong mã: chỉ các cặp module/lệnh con ở bảng
mục 2, tiền tố `uv run --no-project --python 3.12`, gói `--with` chỉ `pgserver==0.1.4` và
`psycopg2-binary==2.9.10`. `etl_pipeline backfill` không được lập lịch.

Run_Lock (`ops/local/chain.lock`) bảo đảm tối đa một chuỗi chạy tại một thời điểm. Khi một chuỗi khác
đang chạy, lệnh `run` dừng với trạng thái `LOCKED` (mã thoát 9) mà không chạy bước nào.

## 5. Đọc kết quả

### Ops_Report (`ops/local/ops_report.md`)

Báo cáo của lần chạy gần nhất: trạng thái chuỗi, bảng bước (trạng thái, mã thoát cuối, số Attempt,
thời lượng), tóm tắt đối soát nguồn và sức khỏe, đường dẫn Step_Log. Lịch sử mọi lần chạy nằm trong
`ops/local/run_history.jsonl` (mỗi dòng một lần chạy, gồm từng Attempt với mã thoát, thời điểm bắt
đầu, thời lượng, cờ timeout và khoảng chờ trước Attempt).

### Source_Reconciliation_File (`ops/local/source_reconciliation.json`)

Kết quả `reconcile-source`: so số dòng và tổng số đo giữa CCP_DB DEV và DWH cho bảy bảng khai báo
trong `ops/recon_manifest.json`, dung sai 0.

| Trường | Ý nghĩa |
|---|---|
| `source.scope_rows` | Số dòng nguồn trong Recon_Window (ngày nạp null hoặc từ Load_Start_Date 2026-01-01) |
| `source.before_lsd_rows` | Số dòng nguồn trước Load_Start_Date (không nạp) |
| `exclusions` | Documented_Exclusion theo loại: `BEFORE_LOAD_START`, `EMPTY_KEY`, `DUPLICATE_KEY` |
| `expected_rows` | Số khóa phân biệt khác rỗng ở nguồn, tức số dòng DWH kỳ vọng |
| `dwh_rows`, `difference` | Số dòng DWH (bỏ Unknown_Member khóa `-1`) và chênh lệch |
| `measure_check` | `COMPARED`, `SKIPPED_DUPLICATE_KEY` (Fact có khóa trùng ở nguồn) hoặc `NOT_APPLICABLE` |
| `measures` | Tổng mỗi số đo hai phía |
| `dq` | Số dòng `data_quality_log` theo `rule_code` của Job_Run thành công gần nhất |
| `status` | `PASS`, `SOURCE_DELETED`, `FAIL`, `DRIFT`, `NOT_LOADED` |
| `key_check` | Kiểm mức khóa (PA5-20, chỉ bảng DWH nhiều dòng hơn nguồn): `RAN` kèm số khóa hai phía, số khóa nguồn thiếu trong DWH, số khóa đã xóa ở nguồn và tổng số đo DWH trên khóa chung; hoặc `SKIPPED` kèm lý do. Không có giá trị khóa |
| `source_deleted_keys` | Số khóa có trong DWH nhưng không còn ở nguồn (chỉ khi kiểm mức khóa đã chạy) |
| `warnings` (cấp file) | Bảng `SOURCE_DELETED` |
| `internal_checks` | DWH_Internal_Check: tổng bảng tổng hợp so với Fact, một phiên bản hiện hành mỗi thành viên |

Cách đọc `status` (thứ tự ưu tiên `NOT_LOADED` → `DRIFT` → `PASS`/`SOURCE_DELETED`/`FAIL`):

- `PASS`: số khóa phân biệt nguồn bằng số dòng DWH và mọi tổng số đo bằng nhau.
- `SOURCE_DELETED` (cảnh báo, không chặn mã thoát, `promotion-check` hay `checkpoint`): DWH nhiều dòng
  hơn nguồn chỉ vì dòng đã bị xóa cứng ở nguồn. Điều kiện: không có Late_Row, mọi khóa nguồn có trong
  DWH, số khóa DWH không còn ở nguồn bằng `difference`, và tổng số đo DWH trên các khóa có ở cả hai phía
  bằng tổng số đo nguồn. Xem mục 11.
- `NOT_LOADED`: bảng chưa có watermark (chưa nạp lần nào). Chạy lại chuỗi.
- `DRIFT`: nguồn có dòng mới hơn watermark đã lưu (Late_Row), không kết luận được. Chạy lại chuỗi.
- `FAIL`: xem `reason`. `DWH_GREATER` là DWH nhiều dòng hơn nguồn khi chưa kiểm mức khóa;
  `SOURCE_GREATER` là nguồn nhiều hơn DWH; `MEASURE_MISMATCH` là tổng số đo lệch (kể cả tổng trên khóa
  chung sau kiểm mức khóa). Lý do của kiểm mức khóa: `SOURCE_KEYS_MISSING_IN_DWH` (có khóa nguồn chưa
  nạp), `DELETED_COUNT_MISMATCH` (số khóa đã xóa khác chênh lệch), `KEY_CHECK_INCONSISTENT` (số khóa
  đọc được khác số đếm tổng hợp, thường do nguồn đổi giữa hai câu, chạy lại), `KEY_CHECK_SKIPPED`
  (bảng vượt 500000 khóa).
- `ORPHAN_LOOKUP` không loại dòng (Phase 3 gán khóa `-1` và vẫn nạp) nên không làm đổi số dòng.

### Health_File (`ops/local/health.json`)

Kết quả `health`, mỗi kiểm tra có giá trị quan sát, ngưỡng và mức `OK`, `WARN`, `FAIL`. Ngưỡng nằm trong
`ops/health_thresholds.json`.

| Mã | Kiểm tra |
|---|---|
| `H_DWH_STATE` | Trạng thái Persistent_DWH trước khi kiểm tra và việc khởi chạy |
| `H_LAST_SUCCESS_AGE` | Tuổi Job_Run ETL thành công gần nhất (`FAIL` khi quá 26 giờ hoặc chưa có) |
| `H_LAST_JOB_STATUS` | Job_Run gần nhất `FAILED`, hoặc `RUNNING` quá lâu (`WARN`) |
| `H_WATERMARK_PRESENT` | Mỗi bảng nguồn có watermark (`FAIL` khi thiếu) |
| `H_WATERMARK_LAG` | Độ trễ watermark; mặc định tắt (mục 11) |
| `H_DQ` | Số dòng `data_quality_log` mỗi `rule_code` so với ngưỡng (`WARN`) |
| `H_DWH_DIR_SIZE`, `H_OPS_LOCAL_SIZE` | Dung lượng data dir và `ops/local/` |
| `H_FREE_DISK` | Dung lượng trống của ổ chứa Git_Repo |

## 6. Backfill thủ công

Backfill là thao tác có chủ đích, không lập lịch và không nằm trong Command_Allow_List.

1. Bảo đảm không có chuỗi nào đang chạy (không có `ops/local/chain.lock` của tiến trình còn sống).
2. `dwh_ops dwh-ensure`.
3. Trong thư mục `etl`: `etl_pipeline backfill --start-date YYYY-MM-DD --end-date YYYY-MM-DD`.
   Backfill không lùi watermark và không ghi `etl.etl_change_watermark` (Change_Watermark).
4. Trong thư mục `analytics`: `dwh_analytics run` để cập nhật lớp phân tích.
5. Trong thư mục `ops`: `dwh_ops reconcile-source`, rồi đọc Source_Reconciliation_File.

## 7. Khôi phục sau khi máy tắt không sạch

- **`START_TIMEOUT` hoặc `AssertionError` khi khởi chạy**: sau khi tắt không sạch, PostgreSQL cần khôi
  phục WAL nên lần khởi chạy đầu có thể quá thời gian chờ của pgserver (`START_TIMEOUT`). Lần khởi chạy
  kế tiếp gặp `postmaster.pid` của server đang khôi phục với trạng thái `starting` (hoặc file đang ghi
  dở), và pgserver raise `AssertionError`. `dwh-ensure`, `reconcile-source`, `health` và `dwh_analytics`
  dùng `local_dwh.open_target` của Phase 4, coi cả hai lỗi là server đang khởi chạy hoặc khôi phục:
  hỏi trạng thái mỗi 2 giây, chờ tới 180 giây; mỗi khi server báo `RUNNING`, bỏ handle pgserver chưa
  sẵn sàng khỏi cache `PostgresServer._instances` rồi khởi chạy lại, và tiếp tục chờ nếu server vẫn
  đang khôi phục. Quá 180 giây mà chưa khởi chạy được thì `dwh-ensure` trả mã thoát 7 và
  `dwh_analytics` trả mã thoát 6, với thông báo đã che host và cổng. Chạy lại `dwh_ops dwh-ensure` sau
  vài phút. Lỗi khởi chạy khác không được chờ và báo lỗi ngay.
- **Chạy tay `etl_pipeline run` sau tắt máy không sạch**: Phase 3 không có cơ chế chờ server khôi phục.
  Chạy `dwh_ops dwh-ensure` trong thư mục `ops` trước, đợi mã thoát 0, rồi mới chạy `etl_pipeline run`.
  Trong chuỗi hằng ngày, bước `etl` chạy sau `dwh-ensure` nên không cần thao tác này.
- **`postmaster.pid` cũ**: file còn lại trong data dir khi server không chạy. `etl_pipeline dwh-status`
  báo `STOPPED` khi PID trong file không còn là tiến trình `postgres`, và lần khởi chạy kế tiếp xử lý
  bình thường. Nếu khởi chạy vẫn báo lock file tồn tại, dùng `dwh-status` xác nhận không có tiến trình
  `postgres` nào dùng data dir, rồi mới tự xử lý riêng file đó. Không xóa data dir.
- **Run_Lock cũ**: khi `ops/local/chain.lock` thuộc tiến trình không còn chạy (PID không còn hoặc thời
  điểm tạo tiến trình khác), lệnh `run` tự đổi tên khóa cũ thành `chain.lock.stale-<run_id>`, tạo khóa
  mới và ghi lý do vào `ops/local/run.log`. Không cần xóa tay.
- Bước `etl` bị dừng giữa chừng không để lại dữ liệu dở: Phase 3 nạp mỗi bảng trong một transaction.

## 8. Vị trí log và file cục bộ

Toàn bộ file dưới đây là Local_Only_Artifact, bị `.gitignore` bỏ qua.

| File | Nội dung |
|---|---|
| `ops/local/run_history.jsonl` | Run_History, chỉ append, không tự xóa |
| `ops/local/runs/<run_id>/<bước>.attempt<N>.log` | Step_Log của từng Attempt, đã che Secret, host, IP và cổng |
| `ops/local/run.log` | Log của Ops_Tool |
| `ops/local/ops_report.md` | Ops_Report |
| `ops/local/source_reconciliation.json` | Source_Reconciliation_File |
| `ops/local/health.json` | Health_File |
| `ops/local/test_results.json`, `ops/local/tests/<phase>.log` | Test_Results_Marker và log của `test-all` |
| `ops/local/promotion_check.json` | Kết quả `promotion-check` |
| `ops/local/checkpoint_report_p5.md` | Checkpoint_Report_P5 |
| `ops/local/scheduler/` | Scheduler_Definition và Registration_Helper |
| `docs/OPERATION_GUIDE.md` | Hướng dẫn kèm chi tiết cục bộ |
| `etl/local/run.log` | Log của Phase 3 |
| `analytics/local/dashboard/index.html` | Dashboard_HTML, sinh lại mỗi lần chạy bước `analytics` (chứa tên thành viên, không chia sẻ ra ngoài máy) |
| `analytics/local/` | Báo cáo và Reconciliation_File của Phase 4 |

Ops_Tool không tự xóa Step_Log cũ. Health_Checker báo dung lượng `ops/local/`; Data_Engineer tự dọn
thư mục `ops/local/runs/` khi cần.

## 9. Đăng ký Scheduler_Definition

1. Sinh file: `dwh_ops scheduler --time 06:00` (giờ dạng `HH:MM` 24 giờ; tham số `--uv` để chỉ định
   `uv`). Lệnh ghi `ops/local/scheduler/dwh_daily_chain.xml` (Scheduler_Definition, UTF-16) và
   `ops/local/scheduler/register_task.ps1` (Registration_Helper). Ops_Tool không đăng ký.
2. Xem lệnh đăng ký: chạy `register_task.ps1` không tham số. Script chỉ in lệnh `Register-ScheduledTask`.
3. Đăng ký: chạy `register_task.ps1 -Register` dưới tài khoản Windows của Data_Engineer.

Tên tác vụ là `DWH Daily Chain <Env_Label>` và file nằm trong `ops/local[.<tên>]/scheduler/` của môi
trường hiện tại (mục 13). Scheduler_Definition chạy `dwh_ops run --job daily_chain --expect-env <môi
trường>` hằng ngày theo giờ đã chọn, dưới người dùng
đang đăng nhập (`InteractiveToken`), quyền thấp nhất (`LeastPrivilege`), bỏ lần chạy mới khi lần trước
chưa xong (`IgnoreNew`), giới hạn 8 giờ, không lưu mật khẩu. Hai file chứa đường dẫn tuyệt đối của máy
nên chỉ lưu cục bộ. Sinh lại file sau khi đổi vị trí Git_Repo hoặc `uv`.

Gỡ lịch: dùng Task Scheduler hoặc `Unregister-ScheduledTask` với tên và thư mục tác vụ in trong
Registration_Helper.

## 10. Ánh xạ Job_Definition sang Airflow

Phase 5 không tạo DAG Airflow. Khi triển khai trên server Linux, ánh xạ Job_Definition như sau:

| Job_Definition | Airflow |
|---|---|
| Job (`name`, `description`) | Một DAG (`dag_id`, `description`), `max_active_runs=1` thay cho Run_Lock |
| Mỗi phần tử `steps` | Một task (ví dụ `BashOperator` chạy đúng lệnh `command` trong thư mục `cwd`) |
| `depends_on` | Phụ thuộc thượng nguồn của task |
| `run_if: deps_succeeded` | `trigger_rule` `all_success` |
| `run_if: always` | `trigger_rule` `all_done` |
| `timeout_s` | `execution_timeout` |
| `retry.max_retries` | `retries` |
| `retry.base_delay_s`, `factor`, `max_delay_s` | `retry_delay`, `retry_exponential_backoff`, `max_retry_delay` |
| `retry.on_exit_codes` | Chỉ retry khi mã thoát thuộc tập này; mã khác cho task thất bại ngay không retry |
| Lịch của Scheduler_Definition | `schedule` của DAG |

Trên Linux, thay Persistent_DWH bằng đích PostgreSQL được quản lý theo `ops/PROMOTION_CHECKLIST.md`.

## 11. Giới hạn đã biết

- **Dòng bị xóa cứng ở nguồn (PA5-12, PA5-20)**: ETL theo watermark không phát hiện dòng bị xóa ở
  nguồn, nên dòng đó vẫn còn trong DWH. Khi DWH nhiều dòng hơn nguồn, `reconcile-source` kiểm mức khóa
  (đọc khóa nguồn theo trang qua lớp read-only và `sql_guard`, đọc khóa và số đo DWH read-only, chỉ
  ghi số đếm) và báo `SOURCE_DELETED` kèm `source_deleted_keys` khi chênh lệch chỉ do xóa ở nguồn. Đây
  là cảnh báo: DWH vẫn giữ lịch sử của dòng đã xóa. Phase 5 không đổi hành vi ETL; xác nhận với chủ dữ
  liệu nguồn trước khi xử lý. Bảng có hơn 500000 khóa không được kiểm mức khóa và giữ `FAIL`
  (`KEY_CHECK_SKIPPED`). Data_Engineer đã xác nhận giữ nguyên hành vi này (2026-11-30).
- **Độ trễ watermark trên DEV (PA5-13)**: dữ liệu DEV có ngày trong tương lai, nên độ trễ watermark so
  với thời điểm hiện tại không có ý nghĩa. Ngưỡng `max_watermark_lag_hours` mặc định là `null` (tắt);
  độ tươi được đo bằng tuổi Job_Run thành công gần nhất (ngưỡng 26 giờ). Đặt ngưỡng khi vận hành trên
  môi trường có dữ liệu thời gian thực.
- **Đích DWH quản lý bên ngoài**: spec dùng Supabase làm đích DWH đã hủy (2026-11-30) và mã của nó đã
  được gỡ; DWH là Persistent_DWH cục bộ. Khi `.env` đặt `DWH_DB_HOST`, các lệnh Phase 4 và Phase 5 từ
  chối chạy với lý do `EXTERNAL_TARGET_REFUSED` (PA5-08). Để dùng DWH cục bộ, để trống hoặc comment
  `DWH_DB_HOST` trong `.env`. Đích PostgreSQL được quản lý khi promote theo
  `ops/PROMOTION_CHECKLIST.md`.
- **Watermark của bảng không có Fact_Grain_Date**: bảng nguồn không có cột ngày quyết định việc nạp phải
  dùng watermark kiểu `TIMESTAMP`, vì câu tổng hợp nguồn của Phase 5 và câu trích xuất của Phase 3 so
  cột watermark với một giá trị ngày (Load_Start_Date).
- **Dòng nguồn được cập nhật muộn (chế độ `CAPTURE`)**: bước `etl` chạy `etl_pipeline run`, mặc định
  `--lookback-days 7` (cho phép 0..90). Bảng có Change_Column, hoặc có Fact_Grain_Date khi N > 0, được trích
  xuất ở chế độ `CAPTURE`: đọc lại dòng mới hơn watermark, dòng có ngày nghiệp vụ trong Lookback_Window và dòng
  có Change_Column mới hơn Change_Watermark, rồi nạp idempotent. Change_Watermark mỗi bảng lưu trong
  `etl.etl_change_watermark` (Migration_File `008`), ghi cùng transaction với watermark chính và chỉ
  tiến. Cập nhật cũ hơn Lookback_Window ở bảng không có Change_Column chỉ được sửa bằng backfill (mục 6).
  Logic đối soát của `reconcile-source` không đổi.
- **Một máy, một chuỗi**: Run_Lock và `IgnoreNew` chỉ chống chạy chồng trên cùng máy.

## 12. Xử lý sự cố theo mã thoát

Tra mã thoát cuối của bước trong Ops_Report, rồi đọc Step_Log của Attempt cuối.

### Phase 3: `etl_pipeline` (bước `etl`)

| Mã | Ops_Status | Ý nghĩa | Xử lý |
|---|---|---|---|
| 0 | `SUCCEEDED` | Thành công | — |
| 1 | `FAILED` | Lỗi khác, gồm lỗi khi nạp một bảng | Đọc Step_Log và `etl/local/run.log`; bảng lỗi được rollback, chạy lại chuỗi |
| 2 | `FAILED_INPUT` | Cấu hình hoặc đầu vào sai (tham số, biến `CCP_DB_*`/`DWH_DB_*`, Extract_Plan, khoảng ngày) | Kiểm `.env` (không in giá trị), Phase1_Snapshot và Source_Mapping_File |
| 3 | `FAILED_GUARD` | Guard từ chối (SQL guard, Git guard, đích trùng CCP_DB hoặc không loopback, yêu cầu đọc PII_Column) | Không nới guard; xem lại thay đổi cấu hình hoặc mã gần nhất |
| 4 | `FAILED_HYGIENE` | Vệ sinh công bố chưa đạt | Chạy `etl_pipeline hygiene --no-append` và sửa finding |
| 5 | `FAILED_NOT_IDEMPOTENT` | Checkpoint không idempotent (chỉ lệnh `checkpoint`) | Không xảy ra với `run`; xem Checkpoint_Report_P3 |
| 6 | `CCP_UNAVAILABLE` | CCP_DB không kết nối được hoặc không xác nhận read-only | Đã retry 3 lần; kiểm mạng/VPN tới DEV rồi chạy lại chuỗi |
| 7 | `DWH_UNAVAILABLE` | DWH_Target không dùng được (khởi chạy, phiên bản, Migration_Set, Schema_Manifest, dừng) | `dwh_ops dwh-ensure`, `etl_pipeline dwh-status`; xem mục 7 |

### Phase 4: `dwh_analytics` (bước `analytics`)

| Mã | Ops_Status | Ý nghĩa | Xử lý |
|---|---|---|---|
| 0 | `SUCCEEDED` | Thành công | — |
| 1 | `FAILED` | Lỗi không mong đợi | Đọc Step_Log và log trong `analytics/local/` |
| 2 | `FAILED_LINT` | Lint view thất bại | Chạy `dwh_analytics lint` và sửa view |
| 3 | `FAILED_REFUSED` | Bị từ chối hoặc thiếu đầu vào (gồm `EXTERNAL_TARGET_REFUSED`) | Kiểm `DWH_DB_*` trong `.env` (mục 11) và đầu vào Phase 4 |
| 4 | `FAILED_MART_APPLY` | `mart-apply` thất bại | Đọc Step_Log; kiểm schema `mart` |
| 5 | `FAILED_MISMATCHED` | Đối soát view có kết quả `MISMATCHED` | Đọc `analytics/local/reconciliation.json` |
| 6 | `DWH_UNAVAILABLE` | Persistent_DWH không khởi chạy được (không retry) | `dwh_ops dwh-ensure`; xem mục 7 |
| 7 | `FAILED_HYGIENE` | Vệ sinh công bố chưa đạt | Chạy `dwh_analytics hygiene --no-append` và sửa finding |

### Phase 5: `dwh_ops`

| Mã | Ops_Status | Lệnh | Ý nghĩa | Xử lý |
|---|---|---|---|---|
| 0 | `SUCCEEDED` | mọi lệnh | Thành công | — |
| 1 | `FAILED` | mọi lệnh | Lỗi không mong đợi, hoặc truy vấn CCP_DB quá hạn/lỗi | Đọc `ops/local/run.log` (chỉ có tên lớp ngoại lệ) |
| 2 | `FAILED_INPUT` | mọi lệnh | Job_Definition không hợp lệ, không tìm thấy `uv`, giờ `--time` sai, Extract_Plan hoặc Recon_Manifest sai, cột PII, kiểu khóa không hỗ trợ | Chạy `dwh_ops plan`; dùng `--uv`; kiểm Phase1_Snapshot và Source_Mapping_File |
| 3 | `FAILED_GUARD` | `run`, `dwh-ensure`, `reconcile-source`, `health` | `EXTERNAL_TARGET_REFUSED` khi `.env` đặt `DWH_DB_*`, guard SQL hoặc Git từ chối | Để trống `DWH_DB_HOST` (mục 11); không nới guard |
| 4 | `FAILED_HYGIENE` | `hygiene` | Vệ sinh công bố có finding | Sửa file theo `file:dòng:loại` |
| 5 | `FAILED_RECON` | `reconcile-source` | Có bảng không `PASS` hoặc DWH_Internal_Check không đạt | Đọc Source_Reconciliation_File (mục 5) |
| 6 | `CCP_UNAVAILABLE` | `reconcile-source` | CCP_DB không kết nối được hoặc không xác nhận read-only | Đã retry 3 lần trong chuỗi; kiểm mạng/VPN rồi chạy lại |
| 7 | `DWH_UNAVAILABLE` | `dwh-ensure`, `reconcile-source`, `health` | Persistent_DWH không khởi chạy được | Mục 7 |
| 8 | `FAILED_HEALTH` | `health` | Có kiểm tra `FAIL` | Đọc Health_File (mục 5) |
| 9 | `LOCKED` | `run` | Chuỗi khác đang chạy | Chờ chuỗi kia xong; không xóa khóa của tiến trình còn sống |
| 10 | `FAILED_CHAIN` | `run` | Có bước không `SUCCEEDED` | Đọc Ops_Report, tra mã thoát của bước lỗi |
| 11 | `NOT_READY` | `promotion-check` | Chưa đủ điều kiện promote | Đọc `ops/local/promotion_check.json` |
| 12 | `CHECKPOINT_INCOMPLETE` | `checkpoint` | Checkpoint chưa đủ điều kiện | Đọc `ops/local/checkpoint_report_p5.md` |
| 13 | `FAILED_TESTS` | `test-all` | Có bộ test thất bại hoặc quá hạn | Đọc `ops/local/tests/<phase>.log` |
| — | `TIMEOUT` | bước trong chuỗi | Bước chạy quá `timeout_s` | Đọc Step_Log; tăng `timeout_s` khi hợp lý rồi chạy `dwh_ops plan` |
| — | `SKIPPED` | bước trong chuỗi | Bước phụ thuộc không `SUCCEEDED` | Xử lý bước phụ thuộc trước |

Mã thoát không có trong bảng được ánh xạ thành `FAILED`.

## 13. Môi trường theo nhánh

Mỗi nhánh git của Git_Repo ứng với đúng một môi trường: `dev`, `stg` hoặc `uat`. Mã được phát triển trên
`feature/*` (hoặc `dev`), merge vào `dev`, rồi merge `dev` vào `stg` hay `uat`. Checkout nhánh nào thì mọi
CLI Phase 1–5 chạy với môi trường của nhánh đó. Tool không tạo, checkout, merge hay push nhánh nào;
Data_Engineer tự làm các việc này. Môi trường `prod` không được hỗ trợ.

### Environment_Map_File (`config/environments.json`)

File committable, nội dung giống nhau trên mọi nhánh nên merge không bao giờ conflict. File gồm
ánh xạ nhánh → môi trường và `lookback_days` của từng môi trường (mặc định của `etl_pipeline run` khi
không truyền `--lookback-days`, cho phép 0..90, hiện là 7 cho cả ba). File không chứa Secret, host hay
cổng; sửa file trên `dev` rồi merge như mã.

| Nhánh | Môi trường | Env_Label |
|---|---|---|
| `dev` | `dev` | `DEV` |
| `feature/*` (mọi nhánh bắt đầu bằng `feature/`) | `dev` | `DEV` |
| `stg` | `stg` | `STG` |
| `uat` | `uat` | `UAT` |
| nhánh khác (ví dụ `main`) | từ chối `ENV_BRANCH_UNMAPPED` | — |

- Tên nhánh khớp chính xác thắng mục tiền tố `<tiền tố>/*`; giữa các tiền tố, tiền tố dài nhất thắng.
  Mục tiền tố chỉ được ánh xạ tới `dev`, nên không nhánh lạ nào thành STG/UAT.
- Nhánh hiện tại được đọc trực tiếp từ file `.git/HEAD`, không gọi tiến trình git. HEAD tách rời
  (detached) bị từ chối `ENV_BRANCH_DETACHED`; `.git` không phải thư mục (worktree, submodule) bị từ chối
  `ENV_GIT_LAYOUT_UNSUPPORTED`.
- File có môi trường `prod` bị từ chối `ENV_PROD_UNSUPPORTED`.

### Env_Secret_File theo môi trường

| Môi trường | Env_Secret_File | `ENV_LABEL` trong file |
|---|---|---|
| `dev` | `.env.dev`; không có thì dùng `.env` | để trống hoặc `DEV` |
| `stg` | `.env.stg` (bắt buộc, không bao giờ dùng `.env`) | bắt buộc `STG` |
| `uat` | `.env.uat` (bắt buộc, không bao giờ dùng `.env`) | bắt buộc `UAT` |

- Các file nằm ở gốc Git_Repo, bị mẫu `.env.*` của `.gitignore` bỏ qua và không bao giờ được commit.
  Tool chỉ đọc giá trị vào bộ nhớ; không tạo, đổi tên hay ghi file này và không in giá trị nào.
- Thiếu `.env.stg`/`.env.uat` → `ENV_SECRET_FILE_MISSING`. `ENV_LABEL` sai hoặc thiếu (với `stg`/`uat`)
  → `ENV_LABEL_MISMATCH` (so không phân biệt hoa thường).
- Với `stg`/`uat`, bộ `CCP_DB_HOST`, `CCP_DB_PORT`, `CCP_DB_NAME` phải khác bộ tương ứng của Env_Secret_File
  DEV; trùng cả ba → `ENV_SOURCE_SAME_AS_DEV`. Kiểm tra này bắt lỗi sao chép file DEV mà quên sửa.
- Mọi kiểm tra trên chạy trước khi mở kết nối database và chỉ báo tên biến và mã lỗi.
- Đổi tên `.env` thành `.env.dev` là tùy chọn.

### Env_Local_Root theo môi trường

DEV giữ nguyên bố cục cũ (Legacy_Layout), không di chuyển dữ liệu. `stg`/`uat` dùng thư mục anh em có hậu
tố `.<tên>`, không lồng trong thư mục DEV:

| Thư mục | `dev` | `stg` | `uat` |
|---|---|---|---|
| Discovery output | `discovery/output/` | `discovery/output.stg/` | `discovery/output.uat/` |
| Warehouse (gồm `dwh_pg/`, `pg/`, `source_mapping.json`) | `warehouse/local/` | `warehouse/local.stg/` | `warehouse/local.uat/` |
| ETL | `etl/local/` | `etl/local.stg/` | `etl/local.uat/` |
| Analytics (gồm dashboard) | `analytics/local/` | `analytics/local.stg/` | `analytics/local.uat/` |
| Ops (gồm Run_History, Run_Lock, scheduler) | `ops/local/` | `ops/local.stg/` | `ops/local.uat/` |
| Tài liệu cục bộ | `docs/` | `docs.stg/` | `docs.uat/` |

Mọi đường dẫn `ops/local/...` ở các mục trên là của DEV; với `stg`/`uat` đọc là `ops/local.stg/...`,
`ops/local.uat/...`, tương tự cho các thư mục khác. Mọi thư mục này là Local_Only_Artifact, bị
`.gitignore` bỏ qua. Committable_File (Migration_Set, Schema_Manifest, View_Manifest, Job_Definition,
Health_Thresholds, Recon_Manifest) dùng chung cho mọi môi trường.

### Env_Marker (`.dwh_env.json`) và Env_Guard

Mỗi thư mục cục bộ mà tool ghi (trừ `docs/` của DEV vì có file được track) và data dir Persistent_DWH
có file `.dwh_env.json` ghi tên môi trường sở hữu. File được ghi một lần khi tool ghi lần đầu vào thư
mục rỗng; thư mục Legacy_Layout của DEV chưa có marker thì được nhận nuôi (ghi marker `dev`).

Mọi lệnh của Phase 1–5 chạy Env_Guard trước khi đọc đầu vào, mở kết nối hay ghi file. Đạt thì dòng đầu
output là `ENVIRONMENT <Env_Label> (branch <nhánh>)`. Từ chối thì tool in một dòng
`ENV_REFUSED <mã> <giải thích>`, thoát mã 3 và không tạo, ghi hay xóa file nào, không khởi chạy hay
dừng Persistent_DWH.

| Mã | Nguyên nhân | Xử lý |
|---|---|---|
| `ENV_MAP_MISSING`, `ENV_MAP_INVALID` | Thiếu hoặc sai `config/environments.json` | Khôi phục file từ nhánh `dev` |
| `ENV_PROD_UNSUPPORTED` | Map có môi trường `prod` | Bỏ `prod` khỏi map |
| `ENV_NAME_INVALID` | Tên môi trường ngoài `dev`, `stg`, `uat` | Sửa map |
| `ENV_GIT_LAYOUT_UNSUPPORTED` | `.git` không phải thư mục | Dùng một clone thường |
| `ENV_BRANCH_DETACHED`, `ENV_HEAD_INVALID` | HEAD tách rời hoặc không đọc được | Checkout một nhánh |
| `ENV_BRANCH_UNMAPPED` | Nhánh không khớp mục nào (ví dụ `main`) | Checkout `dev`, `feature/*`, `stg` hoặc `uat` |
| `ENV_EXPECTED_MISMATCH` | `DWH_ENV_EXPECTED` hoặc `--expect-env` khác môi trường của nhánh | Checkout đúng nhánh hoặc dùng đúng tác vụ lịch |
| `ENV_SECRET_FILE_MISSING` | Thiếu `.env.stg`/`.env.uat` | Tạo file (mục "Chạy lần đầu cho một môi trường") |
| `ENV_FILE_OVERRIDE_MISMATCH` | `dwh_discovery --env` trỏ tới file khác Env_Secret_File | Bỏ `--env` hoặc trỏ đúng file |
| `ENV_LABEL_MISMATCH` | `ENV_LABEL` thiếu hoặc khác Env_Label | Sửa `ENV_LABEL` trong Env_Secret_File |
| `ENV_SOURCE_SAME_AS_DEV` | CCP_DB của `stg`/`uat` trùng DEV | Sửa `CCP_DB_*` trong Env_Secret_File |
| `ENV_MARKER_MISSING` | Thư mục `stg`/`uat` không rỗng nhưng thiếu marker | Kiểm thư mục có bị sao chép không; không tự tạo marker |
| `ENV_MARKER_MISMATCH` | Marker thuộc môi trường khác | Checkout đúng nhánh; không sao chép thư mục giữa môi trường |
| `ENV_MARKER_INVALID` | Marker hỏng, quá 4096 byte hoặc không phải file | Xem file `.dwh_env.json` của thư mục được nêu |

### Kiểm tra môi trường: `dwh_ops env`

`dwh_ops env` chỉ đọc: in môi trường, Env_Label, nhánh, tên Env_Secret_File (chỉ tên file), mỗi thư mục
cục bộ (đường dẫn tương đối) và trạng thái Env_Marker của nó. Lệnh không ghi file, không kết nối
database. Chạy lệnh này sau mỗi lần checkout, trước khi chạy chuỗi.

### Chạy chuỗi gắn với một môi trường

- `dwh_ops run --job daily_chain --expect-env stg` chỉ chạy khi nhánh hiện tại là môi trường `stg`;
  khác thì thoát mã 3 trước khi chạy bước nào. Bỏ `--expect-env` thì chuỗi chạy với môi trường của nhánh.
- `dwh_ops run` đặt `DWH_ENV_EXPECTED=<môi trường>` cho mọi tiến trình bước. Nếu nhánh bị checkout sang
  môi trường khác giữa chừng chuỗi, các bước sau bị từ chối `ENV_EXPECTED_MISMATCH`.
- `dwh_ops scheduler` sinh tác vụ tên `DWH Daily Chain <Env_Label>` (ví dụ `DWH Daily Chain STG`), lệnh
  chạy có `--expect-env <môi trường>`, file ghi vào `ops/local[.<tên>]/scheduler/`. Tool không đăng ký
  tác vụ; đăng ký theo mục 9. Tác vụ của môi trường khác nhánh hiện tại sẽ bị từ chối khi tới giờ.
- Dashboard_HTML và Dashboard_Mockup có nhãn môi trường (Env_Badge) trong header; Checkpoint_Report,
  Ops_Report có dòng `Môi trường: <Env_Label>`.
- `promotion-check` có kiểm tra `PC_ENVIRONMENT`: đạt khi Env_Guard đạt và Env_Marker của `ops/local`,
  `warehouse/local` và `warehouse/local/dwh_pg` (theo môi trường) bằng môi trường của nhánh;
  Promotion_Check_File có khóa `environment`.

### Đổi nhánh trong một working copy

Một working copy chỉ chạy một môi trường tại một thời điểm. Trình tự đổi môi trường:

1. Đợi chuỗi đang chạy xong (không có Run_Lock của tiến trình còn sống).
2. Trong thư mục `etl`: `etl_pipeline dwh-stop` để dừng Persistent_DWH của môi trường hiện tại.
3. Checkout nhánh đích (`git checkout stg`, do Data_Engineer làm).
4. Trong thư mục `ops`: `dwh_ops env`, xác nhận môi trường, Env_Secret_File và trạng thái marker.
5. Chạy chuỗi: `dwh_ops run --job daily_chain --expect-env <môi trường>`.

Chạy song song hai môi trường cần hai clone riêng, mỗi clone checkout một nhánh.

### Chạy lần đầu cho một môi trường (`stg` hoặc `uat`)

STG/UAT chỉ được truy vấn sau khi checkout nhánh tương ứng và có Env_Secret_File của nó. Agent hỗ trợ
phát triển không kết nối STG/UAT; lần chạy đầu do Data_Engineer thực hiện.

1. Trên `dev`, bảo đảm mã đã sẵn sàng; merge `dev` vào `stg` (hoặc `uat`) và checkout nhánh đó.
2. Tạo `.env.stg` (hoặc `.env.uat`) ở gốc Git_Repo theo `.env.example`: điền `CCP_DB_*` của môi trường
   đó (khác DEV), `SOURCE_SCHEMA`, và `ENV_LABEL=STG` (hoặc `UAT`). Không commit file này.
3. `dwh_ops env`: môi trường đúng, `secret_file` là `.env.stg`, các thư mục `*.stg` ở trạng thái
   `ABSENT` hoặc `EMPTY`.
4. Trong thư mục `discovery`: chạy Discovery_Tool read-only (bỏ `--env`, tool tự chọn Env_Secret_File).
   Kết quả ghi vào `discovery/output.stg/` và `docs.stg/`.
5. Điền Confirmed_Meanings_File `discovery/output.stg/confirmed_meanings.json` và Source_Mapping_File
   `warehouse/local.stg/source_mapping.json` của môi trường đó (cùng cách đã làm cho DEV), rồi chạy lại
   Discovery_Tool với `--docs-only` nếu cần.
6. Trong thư mục `ops`: `dwh_ops run --job daily_chain --expect-env stg`. Lần đầu, Persistent_DWH mới được
   tạo tại `warehouse/local.stg/dwh_pg/` (không dùng chung data dir với DEV) và ETL_Tool ghi Env_Marker
   `stg` vào đó sau `initdb`.
7. Đọc `ops/local.stg/ops_report.md`; khi cần lập lịch, chạy `dwh_ops scheduler` trên nhánh này.
