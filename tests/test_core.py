from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_support import AuthenticatedTestClient

import app as m


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(m, 'DB', tmp_path / 'tests.sqlite3')
    monkeypatch.setattr(m, 'UPLOAD_DIR', tmp_path / 'uploads')
    m.init_db()
    with TestClient(m.app) as test:
        yield AuthenticatedTestClient(test)


def test_seed(client):
    s = client.get('/api/state').json()
    assert len(s['data_asset']) == 3
    assert len(s['quality_rule']) == 4
    assert len(s['lineage_edge']) == 2


def test_quality_scores(client, monkeypatch):
    # Контрольная дата соответствует исходной демонстрационной выборке.
    from datetime import datetime, timezone

    import data_engine

    class ReferenceDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
            return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

    monkeypatch.setattr(data_engine, 'datetime', ReferenceDatetime)
    result = client.post('/api/run/1', headers={'X-Demo-Role': 'steward'})
    assert result.status_code == 200
    s = client.get('/api/state').json()
    results = {x['rule_id']: x for x in s['rule_result']}
    assert [(results[x]['failed_rows']) for x in (1, 2, 3, 4)] == [4, 5, 3, 5]
    assert s['quality_run'][0]['status'] == 'FAILED'
    assert len(s['incident']) == 3
    assert 0.96 < s['quality_run'][0]['overall_score'] < 0.97


def test_access_controls(client):
    assert client.post('/api/run/1', headers={'X-Demo-Role': 'viewer'}).status_code == 403
    assert (
        client.post(
            '/api/lineage',
            json={'parent_asset_id': 3, 'child_asset_id': 1, 'transformation': 'loop'},
            headers={'X-Demo-Role': 'steward'},
        ).status_code
        == 403
    )


def test_cycle_rejected(client):
    res = client.post(
        '/api/lineage',
        json={'parent_asset_id': 3, 'child_asset_id': 1, 'transformation': 'Возврат назад'},
        headers={'X-Demo-Role': 'admin'},
    )
    assert res.status_code == 400


def test_create_rule_and_audit(client):
    res = client.post(
        '/api/rules',
        json={
            'asset_id': 1,
            'name': 'Уникальность customer_id',
            'rule_type': 'NOT_NULL',
            'field_name': 'customer_id',
            'threshold': 0.96,
        },
        headers={'X-Demo-Role': 'steward'},
    )
    assert res.status_code == 200
    s = client.get('/api/state').json()
    assert len(s['quality_rule']) == 5
    assert any(x['action'] == 'CREATE_RULE' for x in s['audit_event'])


def test_close_incident(client):
    client.post('/api/run/1', headers={'X-Demo-Role': 'steward'})
    s = client.get('/api/state').json()
    inc_id = s['incident'][0]['id']
    res = client.post(f'/api/incidents/{inc_id}/close', headers={'X-Demo-Role': 'steward'})
    assert res.status_code == 200
    assert (
        next(i for i in client.get('/api/state').json()['incident'] if i['id'] == inc_id)['status']
        == 'CLOSED'
    )


def test_csv_upload_profile_and_rule_results(client):
    sample = 'id;ФИО;balance;created_date\n1;Анна;100;2026-10-23\n2;Борис;-10;2026-10-24\n2;;нет;некорректно\n'
    r = client.post(
        '/api/datasets',
        files={'file': ('clients.csv', sample.encode('utf-8'), 'text/csv')},
        headers={'X-Demo-Role': 'steward'},
    )
    assert r.status_code == 201, r.text
    meta = r.json()
    asset_id = meta['asset_id']
    assert meta['rows'] == 3 and meta['columns'] == 4
    state = client.get('/api/state').json()
    record = next(d for d in state['datasets'] if d['asset_id'] == asset_id)
    assert record['columns'] == ['id', 'ФИО', 'balance', 'created_date']
    assert next(p for p in record['profile'] if p['name'] == 'ФИО')['missing'] == 1
    preview = client.get(f'/api/datasets/{asset_id}/preview').json()
    assert preview['rows'][0]['values']['ФИО'] == 'Анна'
    # Уникальность поля id предлагается автоматически, даже при дубликатах.
    assert any(
        r['field_name'] == 'id' and r['rule_type'] == 'UNIQUE'
        for r in state['quality_rule']
        if r['asset_id'] == asset_id
    )
    unique = client.post(
        '/api/rules',
        headers={'X-Demo-Role': 'steward'},
        json={
            'asset_id': asset_id,
            'name': 'Уникальность клиента',
            'rule_type': 'UNIQUE',
            'field_name': 'id',
            'threshold': 1,
            'params': {},
        },
    )
    assert unique.status_code == 200, unique.text
    nonnegative = client.post(
        '/api/rules',
        headers={'X-Demo-Role': 'steward'},
        json={
            'asset_id': asset_id,
            'name': 'Положительный баланс',
            'rule_type': 'NON_NEGATIVE',
            'field_name': 'balance',
            'threshold': 1,
            'params': {},
        },
    )
    assert nonnegative.status_code == 200
    run = client.post(f'/api/run/{asset_id}', headers={'X-Demo-Role': 'steward'})
    assert run.status_code == 200, run.text
    run_id = run.json()['run_id']
    results = client.get('/api/state').json()['rule_result']
    by_id = {x['rule_id']: x for x in results if x['run_id'] == run_id}
    assert by_id[unique.json()['id']]['failed_rows'] == 1
    assert by_id[nonnegative.json()['id']]['failed_rows'] == 2
    errors = client.get(f'/api/runs/{run_id}/violations?rule_id={unique.json()["id"]}').json()
    assert errors['rows'][0]['row_number'] == 4
    assert 'Повторяющееся' in errors['rows'][0]['reason']
    csv_report = client.get(f'/api/runs/{run_id}/violations.csv')
    assert csv_report.status_code == 200 and csv_report.content.startswith(b'\xef\xbb\xbf')


def test_excel_upload_and_non_admin_rejection(client):
    from io import BytesIO

    from openpyxl import Workbook

    book = Workbook()
    ws = book.active
    ws.title = 'Продажи'
    ws.append(['item', 'price', 'sold_at'])
    ws.append(['Кофе', 125.5, '01.10.2026'])
    ws.append(['Чай', None, '02.10.2026'])
    data = BytesIO()
    book.save(data)
    file = {
        'file': (
            'sales.xlsx',
            data.getvalue(),
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
    }
    assert (
        client.post('/api/datasets', files=file, headers={'X-Demo-Role': 'viewer'}).status_code
        == 403
    )
    r = client.post(
        '/api/datasets',
        files=file,
        data={'sheet_name': 'Продажи'},
        headers={'X-Demo-Role': 'steward'},
    )
    assert r.status_code == 201, r.text
    meta = r.json()
    assert meta['sheet'] == 'Продажи' and meta['rows'] == 2
    assert (
        client.get(f'/api/datasets/{meta["asset_id"]}/preview').json()['profile'][1]['missing'] == 1
    )


def test_upload_invalid_format_and_column_mismatch(client):
    h = {'X-Demo-Role': 'steward'}
    r = client.post(
        '/api/datasets', files={'file': ('table.txt', b'[{"a":1}]', 'text/plain')}, headers=h
    )
    assert r.status_code == 400
    r = client.post(
        '/api/datasets',
        files={'file': ('bad.csv', b'id,name\n1,A\n2,B,extra', 'text/csv')},
        headers=h,
    )
    assert r.status_code == 400


def test_impact_default_graph(client):
    r = client.get('/api/impact/1')
    assert r.status_code == 200
    assert {a['id'] for a in r.json()['downstream']} == {2, 3}


def test_existing_sqlite_v1_is_migrated_without_losing_results(tmp_path, monkeypatch):
    import sqlite3

    db = tmp_path / 'legacy.sqlite3'
    schema = (Path(m.__file__).parent / 'schema_sqlite.sql').read_text(encoding='utf-8')
    schema = schema.replace(
        "'FRESHNESS','NUMERIC','DATE_VALID','RANGE','ALLOWED_VALUES','FIELD_COMPARE','MAPPING'",
        "'FRESHNESS'",
    )
    schema = schema.replace(", params_json TEXT NOT NULL DEFAULT '{}'", '')
    c = sqlite3.connect(db)
    c.executescript(schema)
    c.execute("INSERT INTO data_source(id,code,name,system_type) VALUES(1,'old','Legacy','CSV')")
    c.execute(
        "INSERT INTO data_asset(id,source_id,qualified_name,layer,owner,description) VALUES(1,1,'raw.legacy','RAW','owner','test')"
    )
    c.execute(
        "INSERT INTO quality_rule(id,asset_id,name,rule_type,field_name,threshold) VALUES(1,1,'Quality','NOT_NULL','id',.8)"
    )
    c.execute(
        "INSERT INTO quality_run(id,asset_id,started_at,status) VALUES(1,1,'2026-01-01','SUCCESS')"
    )
    c.execute(
        'INSERT INTO rule_result(id,run_id,rule_id,checked_rows,failed_rows,passed_ratio,passed) VALUES(1,1,1,10,0,1,1)'
    )
    c.commit()
    c.close()
    monkeypatch.setattr(m, 'DB', db)
    m.init_db()
    with m.conn() as c:
        assert c.execute('PRAGMA foreign_key_check').fetchall() == []
        assert c.execute('SELECT count(*) FROM rule_result').fetchone()[0] == 1
        c.execute(
            "INSERT INTO quality_rule(asset_id,name,rule_type,field_name,threshold) VALUES(1,'numeric','NUMERIC','id',.9)"
        )
        assert c.execute('SELECT count(*) FROM quality_rule').fetchone()[0] == 2


def test_all_columns_get_rules_without_sixteen_limit(client):
    cols = [f'column_{i}' for i in range(30)]
    csv_data = ','.join(cols) + '\n' + ','.join(['text'] * 30) + '\n'
    r = client.post(
        '/api/datasets',
        files={'file': ('wide.csv', csv_data.encode(), 'text/csv')},
        headers={'X-Demo-Role': 'steward'},
    )
    assert r.status_code == 201, r.text
    asset_id = r.json()['asset_id']
    active = [
        q for q in client.get('/api/state').json()['quality_rule'] if q['asset_id'] == asset_id
    ]
    assert len(active) >= 30 and {x['field_name'] for x in active} == set(cols)


def test_domain_ranges_and_distinct_counts(client):
    data = (
        'record_id;lat;lon;relative_humidity;precipitation_mm;temperature_c\n'
        'a;55;32;70;0;20\n'
        'a;105;180;145;-2;sensor_error\n'
        'c;;wrong;;-3;\n'
        'd;-95;-181;-5;4;22\n'
    )
    response = client.post(
        '/api/datasets',
        files={'file': ('weather.csv', data.encode('utf-8'), 'text/csv')},
        headers={'X-Demo-Role': 'steward'},
    )
    assert response.status_code == 201, response.text
    asset_id = response.json()['asset_id']
    st = client.get('/api/state').json()
    rules = [x for x in st['quality_rule'] if x['asset_id'] == asset_id]
    assert any(r['field_name'] == 'lat' and r['rule_type'] == 'RANGE' for r in rules)
    assert any(r['field_name'] == 'lon' and r['rule_type'] == 'RANGE' for r in rules)
    assert any(r['field_name'] == 'relative_humidity' and r['rule_type'] == 'RANGE' for r in rules)
    assert any(
        r['field_name'] == 'precipitation_mm' and r['rule_type'] == 'NON_NEGATIVE' for r in rules
    )
    assert any(r['field_name'] == 'record_id' and r['rule_type'] == 'UNIQUE' for r in rules)
    rr = client.post(f'/api/run/{asset_id}', headers={'X-Demo-Role': 'steward'})
    assert rr.status_code == 200, rr.text
    rid = rr.json()['run_id']
    state = client.get('/api/state').json()
    run = next(x for x in state['quality_run'] if x['id'] == rid)
    assert run['violation_events'] > run['affected_cells']
    assert run['affected_rows'] == 3
    assert run['affected_cells'] <= run['examined_rows'] * 6
    import json

    fields = json.loads(run['field_metrics_json'])
    assert fields['lat']['cells'] == 3  # 105, пусто, -95
    assert fields['relative_humidity']['cells'] == 3
    assert fields['precipitation_mm']['cells'] == 2
    assert run['affected_cells'] == sum(x['cells'] for x in fields.values())
    assert run['violation_events'] == sum(x['violations'] for x in fields.values())
    v = client.get(f'/api/runs/{rid}/violations?limit=1000').json()['rows']
    assert len(v) == run['violation_events']
    # Пропуск - одна проблема NOT_NULL, а не дублирующаяся NUMERIC/RANGE.
    assert len([x for x in v if x['row_number'] == 4 and x['field_name'] == 'lat']) == 1
    assert any(
        x['row_number'] == 3 and x['field_name'] == 'lat' and 'максимума' in x['reason'] for x in v
    )


def test_legacy_run_new_metrics_remain_null(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(m, 'DB', tmp_path / 'previous.sqlite3')
    # Исходная версия таблицы качества до добавления трёх новых показателей.
    sql = (Path(m.__file__).parent / 'schema_sqlite.sql').read_text(encoding='utf-8')
    sql = sql.replace(
        ',\n violation_events INTEGER, affected_cells INTEGER, affected_rows INTEGER, field_metrics_json TEXT',
        '',
    )
    with sqlite3.connect(m.DB) as conn:
        conn.executescript(sql)
        conn.execute("INSERT INTO data_source VALUES (1,'old','Old','CSV')")
        conn.execute(
            "INSERT INTO data_asset(id,source_id,qualified_name,layer,owner,description) VALUES(1,1,'raw.old','RAW','test','old')"
        )
        conn.execute(
            "INSERT INTO quality_run(id,asset_id,started_at,status) VALUES(1,1,'2026-01-01','SUCCESS')"
        )
    m.init_db()
    with m.conn() as conn:
        row = conn.execute(
            'SELECT violation_events,affected_cells,affected_rows FROM quality_run WHERE id=1'
        ).fetchone()
        assert list(row) == [None, None, None]
