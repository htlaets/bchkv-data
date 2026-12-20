-- BCHKV_DATA: функции, процедуры, сложные и событийные триггеры для PostgreSQL 16+.
BEGIN;
SET search_path TO governance, public;

-- Сложный триггер 1: целостность результата с межтабличной проверкой,
-- оценкой порога и привязкой к действующему запуску.
CREATE OR REPLACE FUNCTION governance.fn_validate_rule_result() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE v_asset_run bigint; v_asset_rule bigint; v_status text; v_threshold numeric;
BEGIN
    SELECT asset_id,run_status INTO v_asset_run,v_status FROM governance.quality_run
    WHERE run_id=NEW.run_id FOR UPDATE;
    IF NOT FOUND OR v_status<>'RUNNING' THEN
        RAISE EXCEPTION 'Run % does not exist or has finished', NEW.run_id;
    END IF;
    SELECT asset_id,min_pass_ratio INTO v_asset_rule,v_threshold
    FROM governance.quality_rule WHERE rule_id=NEW.rule_id AND is_enabled;
    IF NOT FOUND OR v_asset_rule<>v_asset_run THEN
        RAISE EXCEPTION 'Rule % is inactive or belongs to another dataset', NEW.rule_id;
    END IF;
    IF NEW.checked_rows=0 THEN RAISE EXCEPTION 'checked_rows must be greater than zero'; END IF;
    NEW.passed_ratio:=round((NEW.checked_rows-NEW.failed_rows)::numeric / NEW.checked_rows,6);
    NEW.is_passed:=(NEW.passed_ratio>=v_threshold);
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_01_validate_result ON governance.rule_result;
CREATE TRIGGER trg_01_validate_result BEFORE INSERT OR UPDATE ON governance.rule_result
FOR EACH ROW EXECUTE FUNCTION governance.fn_validate_rule_result();

-- Сложный триггер 2: защита графа lineage от циклов, включая конкурентные вставки.
CREATE OR REPLACE FUNCTION governance.fn_guard_lineage() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE cycle_found boolean; old_edge_id bigint;
BEGIN
    PERFORM pg_advisory_xact_lock(2026,1);
    IF TG_OP='UPDATE' THEN old_edge_id:=OLD.edge_id; END IF;
    IF NEW.upstream_asset_id=NEW.downstream_asset_id THEN
        RAISE EXCEPTION 'Self-loop is prohibited';
    END IF;
    IF NOT EXISTS(SELECT 1 FROM governance.data_asset WHERE asset_id=NEW.upstream_asset_id AND is_active)
    OR NOT EXISTS(SELECT 1 FROM governance.data_asset WHERE asset_id=NEW.downstream_asset_id AND is_active) THEN
        RAISE EXCEPTION 'Lineage endpoints must be active assets';
    END IF;
    WITH RECURSIVE descendants(asset_id) AS (
        SELECT downstream_asset_id FROM governance.lineage_edge
    WHERE upstream_asset_id=NEW.downstream_asset_id AND (old_edge_id IS NULL OR edge_id<>old_edge_id)
        UNION
        SELECT e.downstream_asset_id FROM governance.lineage_edge e
        JOIN descendants d ON d.asset_id=e.upstream_asset_id
        WHERE (old_edge_id IS NULL OR e.edge_id<>old_edge_id)
    ) SELECT EXISTS(SELECT 1 FROM descendants WHERE asset_id=NEW.upstream_asset_id) INTO cycle_found;
    IF cycle_found THEN RAISE EXCEPTION 'Lineage cycle would be created'; END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trg_02_guard_lineage ON governance.lineage_edge;
CREATE TRIGGER trg_02_guard_lineage BEFORE INSERT OR UPDATE OF upstream_asset_id,downstream_asset_id
ON governance.lineage_edge FOR EACH ROW EXECUTE FUNCTION governance.fn_guard_lineage();

-- Событийный триггер 3: регистрировать инцидент после записи неуспешного результата.
CREATE OR REPLACE FUNCTION governance.fn_open_incident() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NOT NEW.is_passed THEN
    INSERT INTO governance.quality_incident(run_id,rule_id,severity,description)
    VALUES (NEW.run_id,NEW.rule_id,
    CASE WHEN NEW.failed_rows>10 THEN 'HIGH' ELSE 'MEDIUM' END,
    format('Rule %s failed for %s out of %s rows',NEW.rule_id,NEW.failed_rows,NEW.checked_rows))
    ON CONFLICT(run_id,rule_id) DO UPDATE SET
    severity=EXCLUDED.severity, description=EXCLUDED.description,
    incident_status='OPEN',closed_at=NULL;
    END IF;
    RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS trg_03_open_incident ON governance.rule_result;
CREATE TRIGGER trg_03_open_incident AFTER INSERT OR UPDATE ON governance.rule_result
FOR EACH ROW EXECUTE FUNCTION governance.fn_open_incident();

-- Событийный триггер 4: аудит изменения конфигурации правила.
CREATE OR REPLACE FUNCTION governance.fn_audit_rule() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO governance.audit_event(actor_name,action_type,object_type,object_id,change_payload)
    VALUES (current_user,TG_OP,'quality_rule',NEW.rule_id,
    jsonb_build_object('old',to_jsonb(OLD),'new',to_jsonb(NEW)));
    RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS trg_04_audit_rule ON governance.quality_rule;
CREATE TRIGGER trg_04_audit_rule AFTER UPDATE ON governance.quality_rule
FOR EACH ROW EXECUTE FUNCTION governance.fn_audit_rule();

-- Скалярная функция: среднее качество по правилам с одинаковыми весами.
CREATE OR REPLACE FUNCTION governance.fn_run_score(p_run_id bigint) RETURNS numeric
LANGUAGE sql STABLE AS $$
    SELECT round(avg(passed_ratio),6) FROM governance.rule_result WHERE run_id=p_run_id
$$;

-- Табличная функция: все нижележащие активы, исключая повторные узлы.
CREATE OR REPLACE FUNCTION governance.fn_downstream_assets(p_asset_id bigint)
RETURNS TABLE(asset_id bigint, depth integer)
LANGUAGE sql STABLE AS $$
    WITH RECURSIVE nodes(asset_id,depth) AS (
    SELECT p_asset_id,0
    UNION
    SELECT e.downstream_asset_id,n.depth+1 FROM nodes n
    JOIN governance.lineage_edge e ON e.upstream_asset_id=n.asset_id
    WHERE n.depth < 50
    ) SELECT asset_id, MIN(depth)::integer FROM nodes
    WHERE asset_id<>p_asset_id GROUP BY asset_id ORDER BY 2,1
$$;

-- Процедура финализации проверочного запуска, вызывается через CALL.
CREATE OR REPLACE PROCEDURE governance.pr_finish_run(p_run_id bigint)
LANGUAGE plpgsql AS $$
DECLARE v_results int; v_failed int;
BEGIN
    PERFORM 1 FROM governance.quality_run WHERE run_id=p_run_id AND run_status='RUNNING' FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Run % cannot be finalized',p_run_id; END IF;
    SELECT count(*),count(*) FILTER (WHERE NOT is_passed)
    INTO v_results,v_failed FROM governance.rule_result WHERE run_id=p_run_id;
    IF v_results=0 THEN RAISE EXCEPTION 'No results for run %',p_run_id; END IF;
    UPDATE governance.quality_run SET
    run_status=CASE WHEN v_failed>0 THEN 'FAILED' ELSE 'SUCCESS' END,
    overall_score=governance.fn_run_score(p_run_id),finished_at=now()
    WHERE run_id=p_run_id;
END $$;

CREATE OR REPLACE VIEW governance.v_recent_run AS
SELECT DISTINCT ON (asset_id) run_id,asset_id,started_at,finished_at,run_status,overall_score
FROM governance.quality_run ORDER BY asset_id,started_at DESC,run_id DESC;
CREATE OR REPLACE VIEW governance.v_quality_summary AS
SELECT a.qualified_name,r.run_id,r.run_status,r.overall_score,
    count(rr.result_id) AS rule_count,
    count(rr.result_id) FILTER(WHERE NOT rr.is_passed) AS failed_rule_count
FROM governance.data_asset a JOIN governance.v_recent_run r ON a.asset_id=r.asset_id
LEFT JOIN governance.rule_result rr ON rr.run_id=r.run_id
GROUP BY a.qualified_name,r.run_id,r.run_status,r.overall_score;
COMMIT;
