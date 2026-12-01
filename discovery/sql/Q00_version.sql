-- qid: Q00_version
-- purpose: Ghi nhận phiên bản PostgreSQL, tên database và thời điểm khám phá.
SELECT version() AS version, current_database() AS db_name, now() AS discovered_at;
