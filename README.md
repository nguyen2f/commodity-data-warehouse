# Commodity Exchange & CCP Data Warehouse

Data Warehouse phục vụ phân tích dữ liệu giao dịch hàng hóa (Exchange) và bù trừ (CCP).
Mô hình Star Schema (Kimball) trên PostgreSQL, ETL bằng Python, trực quan hóa bằng Power BI.

## Lộ trình

| Phase | Nội dung | Trạng thái |
|---|---|---|
| 1 | Database Discovery & phân tích schema nguồn | Đang làm |
| 2 | Thiết kế Data Warehouse (Star Schema) | Chưa bắt đầu |
| 3 | Pipeline ETL Python (incremental, idempotent) | Chưa bắt đầu |
| 4 | Analytics queries & Power BI dashboard | Chưa bắt đầu |
| 5 | Tự động hóa, data quality, sẵn sàng production | Chưa bắt đầu |

## Cấu hình

Sao chép `.env.example` thành `.env` rồi điền thông tin kết nối. File `.env` không được commit.

Quyền trên database nguồn chỉ là read-only (SELECT).

## Chạy Discovery_Tool (Phase 1)

Discovery_Tool khảo sát **chỉ đọc** database nguồn CCP (schema theo biến `SOURCE_SCHEMA`) rồi sinh 4 tài liệu trong `docs/`.
Phiên kết nối bị khóa read-only phía client; tool chỉ gửi `SELECT`, `SHOW` và lệnh `SET` cho một số tham số session.

### Chuẩn bị

1. Cài `uv`. Không cần cài `psycopg2` global hay `psql`.
2. Sao chép `.env.example` thành `.env` ở thư mục gốc repo, rồi điền:
   - Biến bắt buộc: `CCP_DB_HOST`, `CCP_DB_PORT`, `CCP_DB_NAME`, `CCP_DB_USER`, `CCP_DB_PASSWORD`, `SOURCE_SCHEMA`.
   - Biến tùy chọn: `ENV_LABEL` (nhãn môi trường) và các mốc so sánh môi trường `CCP_BASELINE_TABLE_COUNT`, `BASELINE_PG_VERSION`, `PK_BASELINE`.
     `PK_BASELINE` có dạng `bang:cot1,cot2;bang2:` (bảng không có PK để trống danh sách cột).
     Giá trị mốc chỉ ghi trong `.env`, không ghi vào repo.
3. `EXCHANGE_DB_*` là Reserved_Variables cho phase sau. Phase 1 không dùng các biến này để kết nối, có thể để trống.

Giá trị dạng `<...>` được coi là chưa điền. Thiếu biến bắt buộc thì tool dừng và chỉ in tên biến.

### Lệnh chạy

Chạy trong thư mục `discovery`:

```powershell
# Khám phá + sinh tài liệu + quét Secret + Publication_Check + Checkpoint_Report
uv run --no-project --with psycopg2-binary==2.9.13 python -m dwh_discovery --env ..\.env

# Sinh lại tài liệu từ kết quả đã lưu và Confirmed_Meanings_File, không kết nối database
uv run --no-project --with psycopg2-binary==2.9.13 python -m dwh_discovery --env ..\.env --docs-only --meanings output\confirmed_meanings.json

# Chạy test
uv run --no-project --with psycopg2-binary==2.9.13 --with pytest==9.2.0 --with hypothesis==6.170.17 python -m pytest tests -q
```

Sau khi in Checkpoint_Report, tool dừng để Data_Engineer nghiệm thu. Tool không tự bắt đầu Phase 2.

### Giải nghĩa cột (Confirmed_Meanings_File)

Mỗi lần sinh tài liệu, tool ghi `discovery/output/confirmed_meanings.template.json`, liệt kê các cột gắn nhãn `CẦN XÁC NHẬN`.
Sao chép file này thành `discovery/output/confirmed_meanings.json`, điền diễn giải, rồi chạy lệnh `--docs-only` ở trên.
Bỏ `--meanings` thì tool dùng đường dẫn mặc định `output\confirmed_meanings.json`.

```json
{
  "format": "dwh-phase1-confirmed-meanings",
  "version": 1,
  "confirmed_by": "<tên hoặc mã Data_Engineer>",
  "confirmed_at": "<YYYY-MM-DD>",
  "columns": {
    "<table>.<column>": {
      "meaning": "<diễn giải nghiệp vụ>",
      "is_pii": false,
      "note": "<tùy chọn>"
    }
  }
}
```

- Khóa `<table>.<column>` không phân biệt hoa thường. `is_pii` là bắt buộc.
- `meaning` rỗng: cột giữ nhãn `CẦN XÁC NHẬN`.
- `is_pii` bằng `true`: cột được đánh dấu PII; giá trị mẫu, `min`/`max` và `most_common_vals` của cột bị xóa khỏi kết quả đã lưu.
- `is_pii` bằng `false` không gỡ cờ PII mà tool đã gán. Giá trị của cột đó chưa từng được thu thập; cần chạy lại lệnh khám phá.
- Khóa trỏ tới bảng hoặc cột không có trong kết quả khám phá được liệt kê trong `discovery/output/regeneration_result.json`.

### Exit code

| Code | Ý nghĩa |
|---|---|
| 0 | Thành công, Checkpoint_Report đã sinh |
| 1 | Lỗi khác (kể cả không append được file đã chấp nhận) |
| 2 | Lỗi cấu hình hoặc đầu vào (thiếu biến, Confirmed_Meanings_File sai định dạng, `--docs-only` không có kết quả đã lưu hợp lệ) |
| 3 | SQL guard hoặc Git guard từ chối câu lệnh |
| 4 | Quét Secret không đạt |
| 5 | Publication_Check không đạt |
| 6 | Không kết nối được CCP DB hoặc không xác nhận được read-only; không sinh tài liệu |

### File chỉ lưu cục bộ

Repo này là public. `.env`, `docs/*.md` và toàn bộ `discovery/output/` là Local_Only_Artifact, bị `.gitignore` bỏ qua vì chứa chi tiết schema nội bộ, giá trị mã và host nội bộ.
Sau mỗi lần sinh tài liệu, tool quét Secret và chạy Publication_Check bằng các lệnh git chỉ đọc (`git status`, `git check-ignore`, `git ls-files`).

Discovery_Tool không chạy `git add`, `git commit` hay `git push`. Data_Engineer tự quyết định commit và push các file được phép commit.

## Kiểm chứng DWH schema (Phase 2)

Warehouse_Tool (`warehouse/dwh_warehouse`) kiểm chứng Migration_Set trong `warehouse/migrations/` trên một PostgreSQL 16 tạm thời chạy từ gói Python `pgserver` (Embedded_PG), chỉ nghe địa chỉ loopback.
Tool đối chiếu catalog với `warehouse/schema_manifest.json`, kiểm tra dữ liệu tự sinh (Unknown_Member, `dim_date`, `dim_time`), áp dụng lại để xác nhận idempotent, dừng và xóa Embedded_PG, quét vệ sinh công bố rồi ghi báo cáo.
Tool không kết nối database nguồn, không chạy Docker, không cài đặt gì ở mức hệ thống và không chạy `git add`, `git commit` hay `git push`.

### Chuẩn bị

1. Cài `uv`. Mọi lệnh ghim Python 3.12 (gói `pgserver==0.1.4` chưa có wheel cho Python 3.13) và ghim phiên bản từng thư viện. Không cần cài PostgreSQL hay `psql`.
2. Đặt Source_Mapping_File tại `warehouse/local/source_mapping.json` (chỉ lưu cục bộ).
3. Bước quét vệ sinh đọc `.env` ở thư mục gốc repo để lấy giá trị mật khẩu và host vào bộ nhớ, chỉ dùng để so khớp; giá trị không được in, ghi log hay ghi ra file.

### Lệnh chạy

Chạy trong thư mục `warehouse`:

```powershell
# Kiểm chứng đầy đủ Phase 2 (Embedded_PG + Mapping_Checker + quét vệ sinh + Checkpoint_Report_P2)
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pyyaml==6.0.2 python -B -m dwh_warehouse verify

# Giữ lại data dir của Embedded_PG sau khi dừng (để xem log postgres)
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pyyaml==6.0.2 python -B -m dwh_warehouse verify --keep-data-dir

# Dừng (nếu còn chạy) và xóa mọi thư mục Embedded_PG có file đánh dấu trong warehouse/local/pg/
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pyyaml==6.0.2 python -B -m dwh_warehouse cleanup

# Chạy test
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pyyaml==6.0.2 --with pytest==8.3.4 --with hypothesis==6.122.3 python -B -m pytest tests -q

# Chạy test nhanh, bỏ test cần Embedded_PG và git thật
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pyyaml==6.0.2 --with pytest==8.3.4 --with hypothesis==6.122.3 python -B -m pytest tests -q -m "not embedded_pg and not git"
```

Sau khi ghi Checkpoint_Report_P2, tool dừng để Data_Engineer nghiệm thu. Tool không tự bắt đầu Phase 3.

### Exit code

| Code | Ý nghĩa |
|---|---|
| 0 | Đạt, Checkpoint_Report_P2 ở trạng thái đạt |
| 1 | Lỗi không lường trước (traceback đã che giá trị nhạy cảm trong `warehouse/local/run.log`) |
| 2 | Lỗi đầu vào: file đầu vào thiếu hoặc sai định dạng, tên Migration_File sai hoặc trùng số, lint Migration_File không đạt, không append được file đã chấp nhận |
| 3 | Guard từ chối: đích kết nối không phải loopback hoặc Git guard từ chối lệnh |
| 4 | Quét vệ sinh không đạt (Secret, IP, host, tên nguồn, literal mã, trạng thái git) |
| 5 | Kiểm chứng không đạt (Migration_File, Schema_Manifest, dữ liệu sinh, ràng buộc, idempotent, Mapping_Checker, Design_Doc, Compose_File) |
| 6 | Embedded_PG không khởi chạy được, major version khác 16, hoặc không xác nhận được chỉ nghe loopback |

### Compose_File

`docker-compose.yml` định nghĩa `postgres_dwh` (PostgreSQL 16, cổng 5433 trên địa chỉ loopback) và `pgadmin` cho phase sau.
Phase 2 chưa chạy Compose_File và không chạy lệnh `docker`; Warehouse_Tool chỉ phân tích file này như YAML.
Các biến `DWH_DB_*` và `PGADMIN_DEFAULT_*` có trong `.env.example` với placeholder `<...>`; giá trị thật chỉ điền trong `.env`.

### File chỉ lưu cục bộ của Phase 2

Các file sau chứa ánh xạ nguồn hoặc kết quả kiểm chứng và bị `.gitignore` bỏ qua:

- `warehouse/local/source_mapping.json` (Source_Mapping_File)
- `warehouse/local/pg/run-<run_id>/` (data dir tạm của Embedded_PG)
- `warehouse/local/verification_report.json` (Verification_Report)
- `warehouse/local/checkpoint_report_p2.md` (Checkpoint_Report_P2)
- `warehouse/local/run.log`
- `docs/DATA_WAREHOUSE_DESIGN.md` (Design_Doc, thuộc mẫu `docs/*.md`)

Tool kiểm tra trạng thái này bằng các lệnh git chỉ đọc (`git status`, `git ls-files`, `git check-ignore`).
Data_Engineer tự quyết định commit và push các file được phép commit.

## Pipeline ETL nạp DWH (Phase 3)

ETL_Tool (`etl/etl_pipeline`) đọc CCP_DB DEV qua phiên read-only của Phase 1, biến đổi dữ liệu, tra Surrogate_Key rồi nạp vào DWH đích theo Star_Schema của Phase 2.
Pipeline chạy tăng dần theo watermark (`etl.etl_watermark`) hoặc backfill theo khoảng ngày, chạy lại cùng cửa sổ cho cùng nội dung DWH, ghi `etl.etl_job_log` cho mỗi lần chạy và `etl.data_quality_log` cho mỗi ngoại lệ dữ liệu.
Tool không ghi vào database nguồn, không chạy Docker và không chạy `git add`, `git commit` hay `git push`.

### Chuẩn bị

1. Cài `uv`. Mọi lệnh ghim Python 3.12 và phiên bản từng thư viện; không cần cài PostgreSQL.
2. Điền `CCP_DB_*` trong `.env` (xem `.env.example`).
3. DWH đích mặc định là Embedded_PG bền, data dir `warehouse/local/dwh_pg/`, chỉ nghe địa chỉ loopback và không bị xóa khi dừng.
   Khi đặt đủ `DWH_DB_HOST`, `DWH_DB_PORT`, `DWH_DB_NAME`, `DWH_DB_USER`, `DWH_DB_PASSWORD`, ETL_Tool nạp vào PostgreSQL đó; tool từ chối đích trùng host và cổng của CCP_DB.

### Lệnh chạy

Chạy trong thư mục `etl`:

```powershell
# Khởi chạy / xem trạng thái / dừng Embedded_PG bền (không nạp dữ liệu)
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m etl_pipeline dwh-start
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m etl_pipeline dwh-status
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m etl_pipeline dwh-stop

# Chạy ETL tăng dần theo watermark
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m etl_pipeline run

# Backfill theo khoảng ngày (không lùi watermark đã lưu)
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m etl_pipeline backfill --start-date 2026-01-01 --end-date 2026-12-31

# Quét vệ sinh công bố cho etl/ và append phần còn thiếu của .gitignore, .env.example, README.md
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m etl_pipeline hygiene

# Chạy test đầy đủ (gồm integration test khởi chạy Embedded_PG trên nguồn tổng hợp)
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pytest==8.3.4 --with hypothesis==6.122.3 python -B -m pytest tests -q

# Chạy test nhanh, bỏ test cần Embedded_PG
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pytest==8.3.4 --with hypothesis==6.122.3 python -B -m pytest tests -q -m "not embedded_pg"
```

Test không kết nối CCP_DB: integration test dùng nguồn tổng hợp trong Embedded_PG.

### File chỉ lưu cục bộ của Phase 3

Các file sau chứa tên nguồn hoặc kết quả chạy và bị `.gitignore` bỏ qua:

- `etl/local/extract_plan.json` (Extract_Plan)
- `etl/local/checkpoint_report_p3.md` (Checkpoint_Report_P3)
- `etl/local/run.log`
- `warehouse/local/dwh_pg/` (data dir của Embedded_PG bền)

Tool kiểm tra trạng thái này bằng các lệnh git chỉ đọc (`git status`, `git ls-files`, `git check-ignore`).
Data_Engineer tự quyết định chạy lên database thật, commit và push.

### Bắt cập nhật muộn (chế độ CAPTURE)

Lệnh `run` dùng chế độ trích xuất `CAPTURE` cho bảng có watermark khi bảng đó có cột ngày nghiệp vụ hoặc cột thời điểm cập nhật trong Extract_Plan.
Chế độ này đọc lại dòng mới theo watermark, dòng có ngày nghiệp vụ trong Lookback_Window và dòng có thời điểm cập nhật sau Change_Watermark, nên bắt được dòng nguồn bị sửa sau lần nạp trước.
Bảng không có cả hai cột vẫn chạy `INCREMENTAL` như cũ.

```powershell
# Chạy ETL tăng dần với Lookback_Window N ngày (mặc định 7, cho phép 0..90; giá trị sai trả mã thoát 2)
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m etl_pipeline run --lookback-days 7
```

- Change_Watermark mỗi bảng lưu trong `etl.etl_change_watermark` (Migration_File `warehouse/migrations/008_create_change_watermark.sql`), ghi cùng transaction với watermark chính và chỉ tiến.
- `backfill` không đổi watermark chính hay Change_Watermark.
- Checkpoint_Report_P3 (Local_Only_Artifact) ghi Capture_Policy, chế độ đã dùng và Change_Watermark của từng bảng.
- `warehouse/migrations/009_widen_source_key_columns.sql` nới `dwh.fact_trades.order_id` lên `character varying(100)` (bằng `dwh.fact_orders.order_id`) vì nguồn đã nới cột mã lệnh; Mapping_Checker của Phase 2 chấp nhận cột `character varying` của DWH rộng hơn nguồn.

## Phân tích và Power BI (Phase 4)

Analytics_Tool (`analytics/dwh_analytics`) tạo schema `mart` với các Analytics_View tính sẵn KPI (`warehouse/migrations/007_create_analytics_views.sql`), đối soát mọi view với một mô hình Python độc lập tính từ bảng Fact, và sinh mẫu Power BI cùng một mockup dashboard tĩnh.
Tool chỉ kết nối DWH cục bộ (Embedded_PG bền `warehouse/local/dwh_pg/`, địa chỉ loopback); không kết nối CCP_DB, không chạy lại ETL và không chạy `git add`, `git commit` hay `git push`.
Khi `.env` đặt `DWH_DB_*`, lệnh `mart-apply` và `reconcile` từ chối chạy.

### Chuẩn bị

1. Cài `uv`. Mọi lệnh ghim Python 3.12 và phiên bản từng thư viện; không cần cài PostgreSQL.
2. DWH cục bộ đã được Phase 3 nạp dữ liệu.
3. Power BI Desktop (nếu có) chạy trên cùng máy; xem `analytics/powerbi/README.md`.

### Lệnh chạy

Chạy trong thư mục `analytics`:

```powershell
# Lint tĩnh View_Migration và mẫu Power BI (không cần database)
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics lint

# Áp dụng Migration_Set (gồm 007) lên DWH cục bộ; số dòng mọi bảng phải không đổi
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics mart-apply

# Đối soát read-only mọi Analytics_View với mô hình tham chiếu
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics reconcile

# Sinh mockup dashboard, hướng dẫn Power BI cục bộ, quét vệ sinh công bố và báo cáo
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics mockup
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics guide
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics hygiene
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics report

# Chuỗi đầy đủ: lint, mart-apply, reconcile, mockup, guide, hygiene, report
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_analytics run

# Chạy test đầy đủ (gồm integration test trên Embedded_PG tạm với dữ liệu tổng hợp)
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pyyaml==6.0.2 --with pytest==8.3.4 --with hypothesis==6.122.3 python -B -m pytest tests -q

# Chạy test nhanh, bỏ test cần Embedded_PG và git thật
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pyyaml==6.0.2 --with pytest==8.3.4 --with hypothesis==6.122.3 python -B -m pytest tests -q -m "not embedded_pg and not git"
```

### File chỉ lưu cục bộ của Phase 4

Các file sau chứa số liệu hoặc giá trị kết nối cục bộ và bị `.gitignore` bỏ qua:

- `analytics/local/kpi_results.json` (KPI_Results_File)
- `analytics/local/reconciliation.json` (Reconciliation_File)
- `analytics/local/checkpoint_report_p4.md` (Checkpoint_Report_P4)
- `analytics/local/mockup/index.html` (Dashboard_Mockup)
- `docs/POWER_BI_GUIDE.md` (hướng dẫn Power BI kèm giá trị kết nối cục bộ)

Tool kiểm tra trạng thái này bằng các lệnh git chỉ đọc (`git status`, `git ls-files`, `git check-ignore`).
Data_Engineer tự quyết định commit, push và dựng file Power BI.

## Vận hành (Phase 5)

Ops_Tool (`ops/dwh_ops`) chạy chuỗi vận hành hằng ngày khai báo trong `ops/jobs/daily_chain.json` (`dwh-ensure` → `etl` → `analytics` → `reconcile-source` → `health`) bằng subprocess với đúng lệnh `uv run` đã ghim của từng phase, có retry giới hạn khi CCP_DB không kết nối được, timeout mỗi bước, khóa chống chạy chồng và lịch sử chạy cục bộ.
Ops_Tool chỉ đọc CCP_DB DEV qua lớp read-only của Phase 1, chỉ đọc DWH cục bộ (dữ liệu chỉ đổi qua lệnh Phase 3/Phase 4), không kết nối STG/UAT/PROD, không đăng ký Task Scheduler và không chạy `git add`, `git commit` hay `git push`. Khi `.env` đặt `DWH_DB_*`, lệnh `run`, `dwh-ensure`, `reconcile-source` và `health` từ chối chạy.
Hướng dẫn vận hành và xử lý sự cố: `ops/README.md`; danh mục promote: `ops/PROMOTION_CHECKLIST.md`.

### Lệnh chạy

Chạy trong thư mục `ops` (PowerShell: đặt `$env:PYTHONIOENCODING = "utf-8"` trước):

```powershell
# Kiểm Job_Definition và in kế hoạch (không chạy bước nào, không kết nối database)
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops plan

# Chạy chuỗi hằng ngày
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops run --job daily_chain

# Từng bước riêng
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops dwh-ensure
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops reconcile-source
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops health

# Sinh Scheduler_Definition và script đăng ký (không đăng ký)
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops scheduler --time 06:00

# Chạy test Phase 2–5, kiểm điều kiện promote, hướng dẫn cục bộ, vệ sinh công bố, báo cáo
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops test-all
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops promotion-check
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops guide
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops hygiene
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 python -B -m dwh_ops checkpoint

# Chạy test đầy đủ (gồm integration test trên Embedded_PG tạm với dữ liệu tổng hợp)
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pyyaml==6.0.2 --with pytest==8.3.4 --with hypothesis==6.122.3 python -B -m pytest tests -q

# Chạy test nhanh, bỏ test cần Embedded_PG và git thật
uv run --no-project --python 3.12 --with pgserver==0.1.4 --with psycopg2-binary==2.9.10 --with pyyaml==6.0.2 --with pytest==8.3.4 --with hypothesis==6.122.3 python -B -m pytest tests -q -m "not embedded_pg and not git"
```

### File chỉ lưu cục bộ của Phase 5

Các file sau chứa số liệu, log hoặc đường dẫn của máy và bị `.gitignore` bỏ qua:

- `ops/local/run_history.jsonl` (Run_History)
- `ops/local/runs/` (Step_Log của từng lần chạy)
- `ops/local/ops_report.md`, `ops/local/run.log` (Ops_Report, log của Ops_Tool)
- `ops/local/source_reconciliation.json` (Source_Reconciliation_File)
- `ops/local/health.json` (Health_File)
- `ops/local/test_results.json`, `ops/local/tests/` (Test_Results_Marker và log test)
- `ops/local/promotion_check.json` (Promotion_Check_File)
- `ops/local/scheduler/dwh_daily_chain.xml`, `ops/local/scheduler/register_task.ps1` (Scheduler_Definition, Registration_Helper)
- `ops/local/checkpoint_report_p5.md` (Checkpoint_Report_P5)
- `docs/OPERATION_GUIDE.md` (hướng dẫn vận hành kèm chi tiết cục bộ)

Tool kiểm tra trạng thái này bằng các lệnh git chỉ đọc (`git status`, `git ls-files`, `git check-ignore`).
Data_Engineer tự quyết định commit, push và việc đăng ký Task Scheduler.

## Môi trường theo nhánh

Mỗi nhánh git ứng với đúng một môi trường, theo file committable `config/environments.json` (giống nhau trên mọi nhánh):

| Nhánh | Môi trường |
|---|---|
| `dev`, `feature/*` | `dev` (DEV) |
| `stg` | `stg` (STG) |
| `uat` | `uat` (UAT) |
| nhánh khác, ví dụ `main` | bị từ chối |

- Phát triển trên `feature/*`, merge vào `dev`, rồi merge `dev` vào `stg` hoặc `uat`. Checkout nhánh nào thì mọi CLI Phase 1–5 chạy với môi trường của nhánh đó; nhánh được đọc từ `.git/HEAD`.
- Secret theo môi trường: `.env.dev` (không có thì dùng `.env`), `.env.stg`, `.env.uat`; không bao giờ commit. `ENV_LABEL` bắt buộc là `STG`/`UAT` trong `.env.stg`/`.env.uat`, và CCP_DB của STG/UAT phải khác DEV.
- DEV giữ nguyên thư mục cục bộ hiện có; `stg`/`uat` dùng thư mục anh em có hậu tố (`discovery/output.stg/`, `warehouse/local.stg/`, `etl/local.stg/`, `analytics/local.stg/`, `ops/local.stg/`, `docs.stg/`, tương tự cho `uat`). Mỗi thư mục có Env_Marker `.dwh_env.json`; thư mục thuộc môi trường khác bị từ chối.
- Mọi lệnh in dòng đầu `ENVIRONMENT <Env_Label> (branch <nhánh>)`; khi môi trường không rõ hoặc không khớp, lệnh in `ENV_REFUSED <mã>` và thoát mã 3.
- Kiểm tra sau khi checkout: `dwh_ops env` (chỉ đọc). Chạy chuỗi gắn môi trường: `dwh_ops run --job daily_chain --expect-env stg`.
- `prod` không được hỗ trợ. STG/UAT chỉ được truy vấn sau khi checkout nhánh tương ứng với Env_Secret_File của nó; lần chạy đầu do Data_Engineer thực hiện. Tool không tạo, checkout hay đổi nhánh.

Quy trình đầy đủ, mã từ chối và cách chạy lần đầu cho một môi trường: mục "Môi trường theo nhánh" trong `ops/README.md`.
