"""Analytics_Tool Phase 4: Analytics_View (schema ``mart``), đối soát KPI, sản phẩm Power BI.

Chạy bằng ``python -B -m dwh_analytics <lệnh>`` từ thư mục ``analytics/``. Package chỉ kết nối
Persistent_DWH (Embedded_PG bền, loopback) và Throwaway_PG của test; không kết nối CCP_DB.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.4.0"
