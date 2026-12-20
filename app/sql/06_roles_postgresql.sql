-- Роли приложения отделены от владельца схемы. Установку выполняет администратор БД.
BEGIN;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='bchkv_pg_viewer') THEN
        CREATE ROLE bchkv_pg_viewer NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='bchkv_pg_steward') THEN
        CREATE ROLE bchkv_pg_steward NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='bchkv_pg_admin') THEN
        CREATE ROLE bchkv_pg_admin NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='bchkv_runtime') THEN
        CREATE ROLE bchkv_runtime NOLOGIN NOINHERIT;
    END IF;
END $$;
ALTER ROLE bchkv_pg_viewer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE bchkv_pg_steward NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE bchkv_pg_admin NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
ALTER ROLE bchkv_runtime NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
GRANT bchkv_pg_viewer, bchkv_pg_steward, bchkv_pg_admin TO bchkv_runtime WITH ADMIN FALSE, INHERIT FALSE, SET TRUE;

REVOKE ALL ON SCHEMA governance FROM PUBLIC, bchkv_runtime, bchkv_pg_viewer, bchkv_pg_steward, bchkv_pg_admin;
REVOKE ALL ON ALL TABLES IN SCHEMA governance FROM PUBLIC, bchkv_runtime, bchkv_pg_viewer, bchkv_pg_steward, bchkv_pg_admin;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA governance FROM PUBLIC, bchkv_runtime, bchkv_pg_viewer, bchkv_pg_steward, bchkv_pg_admin;
REVOKE EXECUTE ON ALL ROUTINES IN SCHEMA governance FROM PUBLIC, bchkv_runtime, bchkv_pg_viewer, bchkv_pg_steward, bchkv_pg_admin;

GRANT USAGE ON SCHEMA governance TO bchkv_pg_viewer, bchkv_pg_steward, bchkv_pg_admin;
GRANT SELECT ON ALL TABLES IN SCHEMA governance TO bchkv_pg_viewer, bchkv_pg_steward, bchkv_pg_admin;
GRANT EXECUTE ON FUNCTION governance.fn_run_score(bigint), governance.fn_downstream_assets(bigint)
    TO bchkv_pg_viewer, bchkv_pg_steward, bchkv_pg_admin;

-- Для передачи запуска достаточно INSERT и нескольких UPDATE. Удаление истории не разрешено.
GRANT INSERT ON governance.data_source, governance.data_asset, governance.imported_dataset,
    governance.asset_column, governance.quality_rule, governance.quality_run,
    governance.rule_result, governance.quality_violation, governance.quality_incident,
    governance.audit_event, governance.integration_run TO bchkv_pg_steward, bchkv_pg_admin;
GRANT UPDATE (source_name) ON governance.data_source TO bchkv_pg_steward, bchkv_pg_admin;
GRANT UPDATE (description, owner_name, is_active) ON governance.data_asset TO bchkv_pg_steward, bchkv_pg_admin;
GRANT UPDATE (column_profile, row_count) ON governance.imported_dataset TO bchkv_pg_steward, bchkv_pg_admin;
GRANT UPDATE (rule_name, rule_type, column_name, min_pass_ratio, is_enabled, rule_params)
    ON governance.quality_rule TO bchkv_pg_steward, bchkv_pg_admin;
GRANT UPDATE (run_status, overall_score, finished_at) ON governance.quality_run TO bchkv_pg_steward, bchkv_pg_admin;
GRANT UPDATE (severity, description, incident_status, closed_at) ON governance.quality_incident TO bchkv_pg_steward, bchkv_pg_admin;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA governance TO bchkv_pg_steward, bchkv_pg_admin;
GRANT EXECUTE ON PROCEDURE governance.pr_finish_run(bigint) TO bchkv_pg_steward, bchkv_pg_admin;

-- Администратор дополнительно запускает SQL-приёмку с проверкой lineage.
GRANT INSERT ON governance.lineage_edge TO bchkv_pg_admin;
ALTER TABLE governance.integration_run ADD COLUMN IF NOT EXISTS executed_as text;
COMMIT;
