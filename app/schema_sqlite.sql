CREATE TABLE IF NOT EXISTS data_source(
    id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL, system_type TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS data_asset(
    id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL REFERENCES data_source(id),
    qualified_name TEXT NOT NULL UNIQUE, layer TEXT NOT NULL CHECK(layer IN ('RAW','STAGING','MART')),
    owner TEXT NOT NULL, description TEXT NOT NULL, is_active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS quality_rule(
    id INTEGER PRIMARY KEY, asset_id INTEGER NOT NULL REFERENCES data_asset(id),
    name TEXT NOT NULL, rule_type TEXT NOT NULL CHECK(rule_type IN ('NOT_NULL','NON_NEGATIVE','UNIQUE','FRESHNESS','NUMERIC','DATE_VALID','RANGE','ALLOWED_VALUES','FIELD_COMPARE','MAPPING')),
    field_name TEXT NOT NULL, threshold REAL NOT NULL CHECK(threshold>=0 AND threshold<=1),
    enabled INTEGER NOT NULL DEFAULT 1, params_json TEXT NOT NULL DEFAULT '{}',
    supersedes_rule_id INTEGER REFERENCES quality_rule(id));
CREATE TABLE IF NOT EXISTS quality_run(
    id INTEGER PRIMARY KEY, asset_id INTEGER NOT NULL REFERENCES data_asset(id), started_at TEXT NOT NULL,
    finished_at TEXT, status TEXT NOT NULL CHECK(status IN ('RUNNING','SUCCESS','FAILED')),
    overall_score REAL CHECK(overall_score>=0 AND overall_score<=1), examined_rows INTEGER NOT NULL DEFAULT 0,
    violation_events INTEGER, affected_cells INTEGER, affected_rows INTEGER, field_metrics_json TEXT);
CREATE TABLE IF NOT EXISTS rule_result(
    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES quality_run(id), rule_id INTEGER NOT NULL REFERENCES quality_rule(id),
    checked_rows INTEGER NOT NULL CHECK(checked_rows>=0), failed_rows INTEGER NOT NULL CHECK(failed_rows>=0 AND failed_rows<=checked_rows),
    passed_ratio REAL NOT NULL CHECK(passed_ratio>=0 AND passed_ratio<=1), passed INTEGER NOT NULL,
    UNIQUE(run_id,rule_id));
CREATE TABLE IF NOT EXISTS lineage_edge(
    id INTEGER PRIMARY KEY, parent_asset_id INTEGER NOT NULL REFERENCES data_asset(id),
    child_asset_id INTEGER NOT NULL REFERENCES data_asset(id), transformation TEXT NOT NULL,
    created_at TEXT NOT NULL, UNIQUE(parent_asset_id,child_asset_id), CHECK(parent_asset_id<>child_asset_id));
CREATE TABLE IF NOT EXISTS incident(
    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES quality_run(id),
    rule_id INTEGER NOT NULL REFERENCES quality_rule(id),
    severity TEXT NOT NULL CHECK(severity IN ('LOW','MEDIUM','HIGH')),
    status TEXT NOT NULL CHECK(status IN ('OPEN','CLOSED')), description TEXT NOT NULL,
    created_at TEXT NOT NULL, closed_at TEXT, UNIQUE(run_id,rule_id));
CREATE TABLE IF NOT EXISTS audit_event(
    id INTEGER PRIMARY KEY, actor_role TEXT NOT NULL, action TEXT NOT NULL,
    object_type TEXT NOT NULL, object_id INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_rule_asset ON quality_rule(asset_id);
CREATE INDEX IF NOT EXISTS idx_run_asset_date ON quality_run(asset_id,started_at DESC);
CREATE INDEX IF NOT EXISTS idx_edge_parent ON lineage_edge(parent_asset_id);
CREATE INDEX IF NOT EXISTS idx_incident_status ON incident(status,severity);
CREATE TRIGGER IF NOT EXISTS trg_no_cycle_insert
BEFORE INSERT ON lineage_edge
BEGIN
    SELECT CASE WHEN EXISTS(
    WITH RECURSIVE descendants(id) AS (
        SELECT child_asset_id FROM lineage_edge WHERE parent_asset_id=NEW.child_asset_id
        UNION SELECT le.child_asset_id FROM lineage_edge le JOIN descendants d ON le.parent_asset_id=d.id
    ) SELECT 1 FROM descendants WHERE id=NEW.parent_asset_id
    ) THEN RAISE(ABORT,'lineage cycle') END;
END;
CREATE TRIGGER IF NOT EXISTS trg_no_cycle_update
BEFORE UPDATE OF parent_asset_id,child_asset_id ON lineage_edge
BEGIN
    SELECT CASE WHEN EXISTS(
    WITH RECURSIVE descendants(id) AS (
        SELECT child_asset_id FROM lineage_edge WHERE parent_asset_id=NEW.child_asset_id AND id<>OLD.id
        UNION SELECT le.child_asset_id FROM lineage_edge le JOIN descendants d ON le.parent_asset_id=d.id WHERE le.id<>OLD.id
    ) SELECT 1 FROM descendants WHERE id=NEW.parent_asset_id
    ) THEN RAISE(ABORT,'lineage cycle') END;
END;
