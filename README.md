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