"""Loader: Staging_Table, upsert idempotent, SCD_Type_2, tổng hợp ngày và sổ sách ETL.

- ``common``: tên đích, kiểm tra định danh, ``Statement``, ``sql_text``, ``transaction``.
- ``staging``: ``create_staging``, ``copy_into_staging``, ``stage_rows``.
- ``upsert``: ``upsert_scd1``, ``upsert_fact`` (``ON CONFLICT (<khóa>) DO UPDATE``).
- ``scd2_load``: ``read_member_versions``, ``plan_scd2``, ``apply_scd2`` (``dim_member``).
- ``summary``: ``aggregate_summary`` (thuần), ``collect_affected_keys``, ``rebuild_summary``.
- ``bookkeeping``: ``start_job``, ``finish_job``, ``update_watermark``, ``save_watermark``,
  ``update_change_watermark``, ``save_change_watermark``, ``log_dq``.

Builder ``build_*`` là hàm thuần trả ``Statement``; executor nhận kết nối DB-API tới DWH_Target và
không commit (Pipeline quản lý transaction mỗi bảng).
"""
