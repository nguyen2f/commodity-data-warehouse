"""Ops_Tool Phase 5: Orchestrator, đối soát nguồn, giám sát sức khỏe và chuẩn bị promote.

Chạy bằng ``python -B -m dwh_ops <lệnh>`` từ thư mục ``ops/``. Package chỉ đọc CCP_DB DEV qua lớp
read-only của Phase 1 (``reconcile-source``) và chỉ đọc Persistent_DWH (loopback); dữ liệu DWH chỉ
đổi qua Step ``etl_pipeline run`` và ``dwh_analytics run`` chạy bằng subprocess.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.5.0"
