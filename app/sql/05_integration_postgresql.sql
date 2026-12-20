-- Permanent idempotent identity mapping from a local BCHKV_DATA instance to
-- its transactionally finalized PostgreSQL quality_run. Reconciliation after
-- a network timeout reuses the original pg_run rather than duplicating it.
BEGIN;
CREATE SCHEMA IF NOT EXISTS governance;
CREATE TABLE IF NOT EXISTS governance.integration_run (
        instance_uuid varchar(36) NOT NULL,
        local_run_id bigint NOT NULL,
        pg_run_id bigint NOT NULL UNIQUE REFERENCES governance.quality_run(run_id) ON DELETE RESTRICT,
        mirrored_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY(instance_uuid,local_run_id),
        CHECK(local_run_id>0)
);
COMMIT;
