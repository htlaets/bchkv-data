-- BCHKV_DATA 4.0 — ПРОЕКТНОЕ расширение физической модели PostgreSQL.
-- Для применения после 01_schema_postgresql.sql; не заменяет SQLite в работающем прототипе.
BEGIN;
SET search_path TO governance, public;
ALTER TABLE quality_run ADD COLUMN IF NOT EXISTS quality_score numeric(7,6)
    CHECK(quality_score BETWEEN 0 AND 1);
ALTER TABLE quality_run ADD COLUMN IF NOT EXISTS coverage_ratio numeric(7,6)
    CHECK(coverage_ratio BETWEEN 0 AND 1);
-- Ограничения совместимы с 01_schema_postgresql.sql из BCHKV_DATA 5.0.

CREATE TABLE IF NOT EXISTS dataset_transform (
    transform_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_asset_id bigint NOT NULL REFERENCES data_asset(asset_id),
    result_asset_id bigint NOT NULL UNIQUE REFERENCES data_asset(asset_id),
    steps jsonb NOT NULL,
    operation_log jsonb NOT NULL,
    source_rows integer NOT NULL CHECK(source_rows>=0),
    result_rows integer NOT NULL CHECK(result_rows>=0),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK(source_asset_id<>result_asset_id)
);
CREATE TABLE IF NOT EXISTS column_lineage (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_asset_id bigint NOT NULL REFERENCES data_asset(asset_id),
    source_field varchar(128) NOT NULL,
    result_asset_id bigint NOT NULL REFERENCES data_asset(asset_id),
    result_field varchar(128) NOT NULL,
    transformation text NOT NULL,
    UNIQUE(source_asset_id,source_field,result_asset_id,result_field)
);
CREATE TABLE IF NOT EXISTS run_schedule (
    schedule_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    asset_id bigint NOT NULL REFERENCES data_asset(asset_id),
    interval_minutes integer NOT NULL CHECK(interval_minutes BETWEEN 1 AND 10080),
    is_enabled boolean NOT NULL DEFAULT true,
    last_run_at timestamptz,
    next_run_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS notification (
    notification_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    asset_id bigint NOT NULL REFERENCES data_asset(asset_id),
    run_id bigint REFERENCES quality_run(run_id),
    level varchar(12) NOT NULL,
    message text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    acknowledged boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS background_job (
    job_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    asset_id bigint NOT NULL REFERENCES data_asset(asset_id),
    job_status varchar(20) NOT NULL CHECK(job_status IN ('QUEUED','RUNNING','FINISHED','FAILED')),
    created_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    run_id bigint REFERENCES quality_run(run_id),
    error_message text NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_col_lineage_source ON column_lineage(source_asset_id);
CREATE INDEX IF NOT EXISTS idx_transform_source ON dataset_transform(source_asset_id);
CREATE INDEX IF NOT EXISTS idx_schedule_due ON run_schedule(is_enabled,next_run_at);
COMMIT;
