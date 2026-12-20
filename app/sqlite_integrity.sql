-- BCHKV_DATA — ограничения целостности и аудит SQLite.
-- Идемпотентная установка при каждом старте, без потери пользовательских данных.
CREATE TRIGGER IF NOT EXISTS trg_rule_result_guard_insert
BEFORE INSERT ON rule_result
BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM quality_run r JOIN quality_rule q ON q.id=NEW.rule_id
        WHERE r.id=NEW.run_id AND r.asset_id=q.asset_id
        AND r.status='RUNNING' AND q.enabled=1)
    THEN RAISE(ABORT,'rule result: run not active or rule belongs to another asset') END;
    SELECT CASE WHEN NEW.checked_rows=0 OR ABS(NEW.passed_ratio -
        CAST(NEW.checked_rows-NEW.failed_rows AS REAL)/NEW.checked_rows)>0.0000011
    THEN RAISE(ABORT,'rule result: invalid ratio or zero rows') END;
    SELECT CASE WHEN NEW.passed <> (
        SELECT CASE WHEN NEW.passed_ratio >= q.threshold THEN 1 ELSE 0 END
        FROM quality_rule q WHERE q.id=NEW.rule_id)
    THEN RAISE(ABORT,'rule result: passed flag inconsistent with rule threshold') END;
END;
CREATE TRIGGER IF NOT EXISTS trg_result_incident_insert
AFTER INSERT ON rule_result WHEN NEW.passed=0
BEGIN
    INSERT INTO incident(run_id,rule_id,severity,status,description,created_at)
    SELECT NEW.run_id,NEW.rule_id,
    CASE WHEN NEW.failed_rows>10 THEN 'HIGH' ELSE 'MEDIUM' END,
    'OPEN','Нарушено правило «'||q.name||'»: '||NEW.failed_rows||' из '||NEW.checked_rows,
    (SELECT started_at FROM quality_run WHERE id=NEW.run_id)
    FROM quality_rule q WHERE q.id=NEW.rule_id;
END;
CREATE TRIGGER IF NOT EXISTS trg_quality_rule_audit_update
AFTER UPDATE OF enabled ON quality_rule WHEN OLD.enabled<>NEW.enabled
BEGIN
    INSERT INTO audit_event(actor_role,action,object_type,object_id,created_at)
    VALUES('db_trigger','SQL_RULE_ENABLE_CHANGED','quality_rule',NEW.id,
    strftime('%Y-%m-%dT%H:%M:%SZ','now'));
END;
CREATE TRIGGER IF NOT EXISTS trg_incident_audit_close
AFTER UPDATE OF status ON incident WHEN OLD.status='OPEN' AND NEW.status='CLOSED'
BEGIN
    INSERT INTO audit_event(actor_role,action,object_type,object_id,created_at)
    VALUES('db_trigger','SQL_INCIDENT_CLOSED','incident',NEW.id,
    strftime('%Y-%m-%dT%H:%M:%SZ','now'));
END;
CREATE TRIGGER IF NOT EXISTS trg_incident_state_guard
BEFORE UPDATE ON incident
WHEN (NEW.status='CLOSED' AND NEW.closed_at IS NULL)
    OR (NEW.status='OPEN' AND NEW.closed_at IS NOT NULL)
BEGIN SELECT RAISE(ABORT,'incident: invalid closed_at/status pairing'); END;

-- Read-only analytical SQL VIEW: latest run and rule coverage per data asset.
CREATE VIEW IF NOT EXISTS v_quality_dashboard AS
SELECT a.id AS asset_id,a.qualified_name,a.layer,
       r.id AS latest_run_id,r.status,r.quality_score,r.coverage_ratio,r.started_at,
       (SELECT COUNT(*) FROM quality_rule q WHERE q.asset_id=a.id AND q.enabled=1) AS enabled_rule_count
FROM data_asset a
LEFT JOIN quality_run r ON r.id=(SELECT id FROM quality_run WHERE asset_id=a.id ORDER BY id DESC LIMIT 1)
WHERE a.is_active=1;

-- Исторический результат не редактируется: для новых данных нужен новый запуск.
CREATE TRIGGER IF NOT EXISTS trg_result_immutable_update
BEFORE UPDATE ON rule_result
BEGIN
    SELECT RAISE(ABORT, 'rule result: historical result is immutable');
END;

-- Использованное правило можно отключить, но нельзя менять его условие задним числом.
CREATE TRIGGER IF NOT EXISTS trg_rule_definition_immutable_update
BEFORE UPDATE OF asset_id, name, rule_type, field_name, threshold, params_json, supersedes_rule_id ON quality_rule
WHEN EXISTS (SELECT 1 FROM rule_result WHERE rule_id = OLD.id)
    AND (NEW.asset_id IS NOT OLD.asset_id
         OR NEW.name IS NOT OLD.name
         OR NEW.rule_type IS NOT OLD.rule_type
         OR NEW.field_name IS NOT OLD.field_name
         OR NEW.threshold IS NOT OLD.threshold
         OR NEW.params_json IS NOT OLD.params_json
         OR NEW.supersedes_rule_id IS NOT OLD.supersedes_rule_id)
BEGIN
    SELECT RAISE(ABORT, 'quality rule: create a new version instead');
END;
