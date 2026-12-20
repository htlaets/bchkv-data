-- Приёмочная проверка проектной модели PostgreSQL (16+).
-- Выполнить ПОСЛЕ сценариев 01, 02, 03. Требуется реальный сервер PostgreSQL.
-- Каждая проверка должна завершиться без исключения. Вся демо-запись откатывается.
BEGIN;
SET search_path TO governance, public;
DO $$
DECLARE v_source bigint; v_a bigint; v_b bigint; v_c bigint; v_rule bigint; v_run bigint;
        v_result bigint; v_incidents int; v_depth int; v_audit int; v_score numeric; v_cycle_blocked boolean := false;
BEGIN
    INSERT INTO data_source(source_code,source_name,system_type)
    VALUES ('acceptance_'||txid_current(),'Validation data','CSV') RETURNING source_id INTO v_source;
    INSERT INTO data_asset(source_id,qualified_name,data_layer,owner_name)
    VALUES(v_source,'raw.pg_test_'||txid_current(),'RAW','tester') RETURNING asset_id INTO v_a;
    INSERT INTO data_asset(source_id,qualified_name,data_layer,owner_name)
    VALUES(v_source,'stg.pg_test_'||txid_current(),'STAGING','tester') RETURNING asset_id INTO v_b;
    INSERT INTO data_asset(source_id,qualified_name,data_layer,owner_name)
    VALUES(v_source,'mart.pg_test_'||txid_current(),'MART','tester') RETURNING asset_id INTO v_c;
    INSERT INTO quality_rule(asset_id,rule_code,rule_name,rule_type,column_name,min_pass_ratio)
    VALUES(v_a,'test_'||txid_current(),'Missing field','NOT_NULL','id',0.95)
    RETURNING rule_id INTO v_rule;
    INSERT INTO quality_run(asset_id,examined_rows) VALUES(v_a,20) RETURNING run_id INTO v_run;
    INSERT INTO rule_result(run_id,rule_id,checked_rows,failed_rows,passed_ratio,is_passed)
    VALUES(v_run,v_rule,20,2,0,TRUE) RETURNING result_id INTO v_result;
    -- BEFORE trigger must recompute passed_ratio=0.9 and is_passed=false.
    SELECT passed_ratio INTO v_score FROM rule_result WHERE result_id=v_result;
    IF v_score<>0.900000 THEN RAISE EXCEPTION 'Ratio trigger failed: %', v_score; END IF;
    SELECT count(*) INTO v_incidents FROM quality_incident WHERE run_id=v_run;
    IF v_incidents<>1 THEN RAISE EXCEPTION 'Incident trigger failed'; END IF;
    CALL pr_finish_run(v_run);
    IF NOT EXISTS(SELECT 1 FROM quality_run WHERE run_id=v_run AND run_status='FAILED') THEN
        RAISE EXCEPTION 'Procedure pr_finish_run failed';
    END IF;
    INSERT INTO lineage_edge(upstream_asset_id,downstream_asset_id,transformation)
    VALUES(v_a,v_b,'clean'),(v_b,v_c,'aggregate');
    SELECT min(depth) INTO v_depth FROM fn_downstream_assets(v_a) WHERE asset_id=v_c;
    IF v_depth<>2 THEN RAISE EXCEPTION 'Downstream function failed, depth=%',v_depth; END IF;
    BEGIN
        INSERT INTO lineage_edge(upstream_asset_id,downstream_asset_id,transformation)
        VALUES(v_c,v_a,'invalid');
    EXCEPTION WHEN raise_exception THEN
        -- Accept only the expected error from the lineage trigger.
        v_cycle_blocked := position('cycle' in lower(SQLERRM))>0;
    END;
    IF NOT v_cycle_blocked THEN RAISE EXCEPTION 'Lineage guard failed'; END IF;
    UPDATE quality_rule SET is_enabled=false WHERE rule_id=v_rule;
    SELECT count(*) INTO v_audit FROM audit_event
    WHERE object_type='quality_rule' AND object_id=v_rule;
    IF v_audit<>1 THEN RAISE EXCEPTION 'Audit trigger failed: %',v_audit; END IF;
    RAISE NOTICE 'PASS: ratio, incident, finalize, downstream, cycle, audit';
END $$;
ROLLBACK;
