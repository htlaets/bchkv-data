-- BCHKV_DATA. Проектная физическая схема PostgreSQL 16+ (дополнительная, не основной backend).
-- Этот сценарий предназначен для отдельного развёртывания PostgreSQL, не SQLite-прототипа.
BEGIN;
CREATE SCHEMA IF NOT EXISTS governance;
SET search_path TO governance, public;

CREATE TABLE IF NOT EXISTS data_source (
    source_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_code varchar(60) NOT NULL UNIQUE,
    source_name varchar(160) NOT NULL,
    system_type varchar(30) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS data_asset (
    asset_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES data_source(source_id) ON DELETE RESTRICT,
    qualified_name varchar(240) NOT NULL UNIQUE,
    data_layer varchar(10) NOT NULL CHECK (data_layer IN ('RAW','STAGING','MART')),
    owner_name varchar(120) NOT NULL,
    description text NOT NULL DEFAULT '',
    is_active boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS asset_column (
    column_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    asset_id bigint NOT NULL REFERENCES data_asset(asset_id) ON DELETE CASCADE,
    column_name varchar(128) NOT NULL,
    data_type varchar(80) NOT NULL,
    is_nullable boolean NOT NULL DEFAULT true,
    UNIQUE(asset_id,column_name)
);
CREATE TABLE IF NOT EXISTS quality_rule (
    rule_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    asset_id bigint NOT NULL REFERENCES data_asset(asset_id) ON DELETE RESTRICT,
    rule_code varchar(30) NOT NULL UNIQUE,
    rule_name varchar(180) NOT NULL,
    rule_type varchar(25) NOT NULL CHECK (rule_type IN ('NOT_NULL','NON_NEGATIVE','UNIQUE','FRESHNESS','NUMERIC','DATE_VALID','RANGE','ALLOWED_VALUES','FIELD_COMPARE','MAPPING')),
    column_name varchar(128) NOT NULL,
    min_pass_ratio numeric(7,6) NOT NULL CHECK (min_pass_ratio BETWEEN 0 AND 1),
    is_enabled boolean NOT NULL DEFAULT true,
    rule_params jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS quality_run (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    asset_id bigint NOT NULL REFERENCES data_asset(asset_id) ON DELETE RESTRICT,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    run_status varchar(12) NOT NULL DEFAULT 'RUNNING' CHECK (run_status IN ('RUNNING','SUCCESS','FAILED')),
    examined_rows integer NOT NULL DEFAULT 0 CHECK(examined_rows>=0),
    overall_score numeric(7,6) CHECK(overall_score BETWEEN 0 AND 1),
    violation_events bigint CHECK(violation_events>=0),
    affected_cells bigint CHECK(affected_cells>=0),
    affected_rows integer CHECK(affected_rows>=0 AND affected_rows<=examined_rows),
    field_metrics_json jsonb,
    CHECK(finished_at IS NULL OR finished_at>=started_at)
);
CREATE TABLE IF NOT EXISTS rule_result (
    result_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES quality_run(run_id) ON DELETE CASCADE,
    rule_id bigint NOT NULL REFERENCES quality_rule(rule_id) ON DELETE RESTRICT,
    checked_rows integer NOT NULL CHECK (checked_rows>=0),
    failed_rows integer NOT NULL CHECK (failed_rows>=0 AND failed_rows<=checked_rows),
    passed_ratio numeric(7,6) NOT NULL CHECK(passed_ratio BETWEEN 0 AND 1),
    is_passed boolean NOT NULL,
    UNIQUE(run_id,rule_id)
);
CREATE TABLE IF NOT EXISTS lineage_edge (
    edge_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    upstream_asset_id bigint NOT NULL REFERENCES data_asset(asset_id) ON DELETE RESTRICT,
    downstream_asset_id bigint NOT NULL REFERENCES data_asset(asset_id) ON DELETE RESTRICT,
    transformation varchar(255) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(upstream_asset_id,downstream_asset_id),
    CHECK(upstream_asset_id<>downstream_asset_id)
);
CREATE TABLE IF NOT EXISTS quality_incident (
    incident_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES quality_run(run_id) ON DELETE CASCADE,
    rule_id bigint NOT NULL REFERENCES quality_rule(rule_id) ON DELETE RESTRICT,
    severity varchar(10) NOT NULL CHECK (severity IN ('LOW','MEDIUM','HIGH')),
    incident_status varchar(10) NOT NULL DEFAULT 'OPEN' CHECK(incident_status IN ('OPEN','CLOSED')),
    description text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz,
    UNIQUE(run_id,rule_id),
    CHECK ((incident_status='OPEN' AND closed_at IS NULL) OR (incident_status='CLOSED' AND closed_at IS NOT NULL))
);
-- Метаданные о загруженном файле и автоматический профиль колонок.
-- Содержимое CSV/XLSX остаётся в файловом хранилище; в БД — описание.
CREATE TABLE IF NOT EXISTS imported_dataset (
    dataset_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    asset_id bigint NOT NULL UNIQUE REFERENCES data_asset(asset_id) ON DELETE RESTRICT,
    original_filename varchar(220) NOT NULL,
    storage_key varchar(160) NOT NULL UNIQUE,
    file_format varchar(10) NOT NULL CHECK (file_format IN ('CSV','XLSX','JSON','JSONL','NDJSON','PARQUET','SQLITE','DB')),
    sheet_name varchar(100) NOT NULL DEFAULT '',
    row_count integer NOT NULL CHECK (row_count>=1),
    column_names jsonb NOT NULL,
    column_profile jsonb NOT NULL,
    sha256 varchar(64) NOT NULL,
    uploaded_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS quality_violation (
    violation_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES quality_run(run_id) ON DELETE CASCADE,
    rule_id bigint NOT NULL REFERENCES quality_rule(rule_id) ON DELETE RESTRICT,
    row_number integer NOT NULL CHECK(row_number>=2),
    column_name varchar(128) NOT NULL,
    value_preview varchar(180) NOT NULL DEFAULT '',
    error_reason text NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_quality_violation_run ON quality_violation(run_id,rule_id);
CREATE TABLE IF NOT EXISTS audit_event (
    audit_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_name varchar(120) NOT NULL,
    action_type varchar(60) NOT NULL,
    object_type varchar(40) NOT NULL,
    object_id bigint NOT NULL,
    event_time timestamptz NOT NULL DEFAULT now(),
    change_payload jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS ix_quality_rule_asset ON quality_rule(asset_id);
CREATE INDEX IF NOT EXISTS ix_quality_run_asset_started ON quality_run(asset_id,started_at DESC);
CREATE INDEX IF NOT EXISTS ix_rule_result_run ON rule_result(run_id);
CREATE INDEX IF NOT EXISTS ix_lineage_downstream ON lineage_edge(downstream_asset_id);
CREATE INDEX IF NOT EXISTS ix_incident_status_created ON quality_incident(incident_status, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_audit_object ON audit_event(object_type,object_id,event_time DESC);
COMMIT;
