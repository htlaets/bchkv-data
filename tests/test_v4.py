"""Regression & integration tests for BCHKV_DATA v4.
Run: python -m pytest -q tests.py test_v4.py
"""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_support import AuthenticatedTestClient

import app as core


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'DB', tmp_path / 'app.sqlite3')
    monkeypatch.setattr(core, 'UPLOAD_DIR', tmp_path / 'uploads')
    core.init_db()
    with TestClient(core.app) as client:
        yield AuthenticatedTestClient(client), tmp_path


H = {'X-Demo-Role': 'steward'}
A = {'X-Demo-Role': 'admin'}


def upload(c, name, content):
    r = c.post('/api/datasets', files={'file': (name, content)}, headers=H)
    assert r.status_code == 201, r.text
    return r.json()['asset_id']


@pytest.mark.parametrize(
    'name,content',
    [
        ('data.json', b'[{"id":1,"name":"M"},{"id":2,"name":null}]'),
        ('data.jsonl', b'{"id":1,"name":"A"}\n{"id":2,"name":"B"}\n'),
        ('data.ndjson', b'{"id":1,"name":"A"}\n{"id":2,"name":"B"}\n'),
        ('data.csv', b'id;name\n1;A\n2;B\n'),
    ],
)
def test_file_formats(ctx, name, content):
    c, _ = ctx
    asset = upload(c, name, content)
    j = c.get(f'/api/datasets/{asset}/preview').json()
    assert len(j['rows']) == 2 and j['columns'] == ['id', 'name']
    assert c.post(f'/api/run/{asset}', headers=H).status_code == 200


def test_sqlite_file_import(ctx):
    c, root = ctx
    file = root / 'source.db'
    with sqlite3.connect(file) as db:
        db.execute('CREATE TABLE people(uid INTEGER,name TEXT)')
        db.execute('INSERT INTO people VALUES (1,"Alpha"),(2,"Beta")')
    asset = upload(c, 'people.db', file.read_bytes())
    assert c.get(f'/api/datasets/{asset}/preview').json()['rows'][0]['values']['uid'] == '1'


def test_cleaning_version_preserves_original_and_records_lineage(ctx):
    c, root = ctx
    data = b'order_id,amount,client\n1," 12,2 ",a\n1,garbage,b\n2,,c\n3,30,d\n'
    a = upload(c, 'orders.csv', data)
    r1 = c.post(f'/api/run/{a}', headers=H)
    assert r1.status_code == 200, r1.text
    orig = c.get(f'/api/datasets/{a}/download').content
    resp = c.post(
        f'/api/datasets/{a}/transform',
        headers=H,
        json={
            'name': 'result.csv',
            'steps': [
                {'operation': 'remove_duplicates', 'field': 'order_id', 'params': {}},
                {'operation': 'to_number', 'field': 'amount', 'params': {}},
                {'operation': 'fill_missing', 'field': 'amount', 'params': {'strategy': 'median'}},
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    result = resp.json()
    b = result['asset_id']
    assert b != a and result['rows_after'] == 3
    assert c.get(f'/api/datasets/{a}/download').content == orig
    preview = c.get(f'/api/datasets/{b}/preview').json()
    assert preview['rows'][1]['values']['amount'] == '21.1'
    assert len(c.get(f'/api/impact/{a}/details').json()['direct_column_lineage']) == 3
    assert any(x['child_asset_id'] == b for x in c.get('/api/state').json()['lineage_edge'])
    assert c.post(f'/api/run/{b}', headers=H).status_code == 200
    assert len(c.get(f'/api/trends/{b}').json()['history']) == 1
    assert c.get(f'/api/datasets/{b}/recommendations').status_code == 200
    assert c.get(f'/api/datasets/{b}/download').status_code == 200


def test_transform_invalid_ops_do_not_create_assets(ctx):
    c, _ = ctx
    a = upload(c, 'a.csv', b'id,val\n1,10\n2,20\n')
    before = len(c.get('/api/state').json()['datasets'])
    for steps in (
        [{'operation': 'exec', 'field': 'id'}],
        [{'operation': 'filter_range', 'field': 'val', 'params': {'min_value': 100}}],
        [{'operation': 'rename', 'field': 'id', 'params': {'new_name': 'val'}}],
    ):
        r = c.post(f'/api/datasets/{a}/transform', headers=H, json={'steps': steps})
        assert r.status_code == 400, r.text
    assert len(c.get('/api/state').json()['datasets']) == before


def test_roles_protect_mutations(ctx):
    c, _ = ctx
    assert c.post('/api/datasets', files={'file': ('x.csv', b'id\n1\n')}).status_code == 403
    assert c.post('/api/schedules', json={'asset_id': 1, 'interval_minutes': 1}).status_code == 403


def test_cross_field_mapping_and_quality_score(ctx):
    c, _ = ctx
    a = upload(c, 'a.csv', b'code,title,qty\n1,Fire,10\n1,Wrong,7\n2,Flood,3\n')
    r = c.post(
        '/api/rules',
        headers=H,
        json={
            'asset_id': a,
            'name': 'Category code match',
            'rule_type': 'MAPPING',
            'field_name': 'code',
            'threshold': 1,
            'params': {'other_field': 'title', 'mapping': {'1': 'Fire', '2': 'Flood'}},
        },
    )
    assert r.status_code == 200, r.text
    run_id = c.post(f'/api/run/{a}', headers=H).json()['run_id']
    rr = c.get('/api/state').json()
    rec = [x for x in rr['quality_run'] if x['id'] == run_id][0]
    assert 0 < rec['quality_score'] < 1
    assert 0 < rec['coverage_ratio'] <= 1
    assert rec['affected_cells'] > 0
    results = [x for x in rr['rule_result'] if x['run_id'] == run_id]
    assert any(r['failed_rows'] == 1 for r in results)


def test_schedule_tick_and_notification(ctx):
    c, _ = ctx
    a = upload(c, 'a.csv', b'id,lat\n1,120\n2,30\n')
    sch = c.post('/api/schedules', headers=H, json={'asset_id': a, 'interval_minutes': 1}).json()[
        'id'
    ]
    assert c.post('/api/schedules/tick', headers=A).json()['executed'] == 0
    with core.conn() as db:
        db.execute(
            'UPDATE run_schedule SET next_run_at=? WHERE id=?', ('2000-01-01T00:00:00+00:00', sch)
        )
    assert c.post('/api/schedules/tick', headers=A).json()['executed'] == 1
    state = c.get('/api/state').json()
    assert any(x['asset_id'] == a for x in state['notification'])
    note = state['notification'][0]
    assert c.patch('/api/notifications/' + str(note['id']), headers=H).status_code == 200
    assert c.patch(f'/api/schedules/{sch}?enabled=false', headers=H).status_code == 200


def test_json_injection_and_path_protection(ctx):
    c, _ = ctx
    for name, content in [
        ('bad.json', b'{"unexpected": 1}'),
        ('bad.jsonl', b'[1,2]'),
        ('bad.db', b'not sqlite'),
    ]:
        r = c.post('/api/datasets', files={'file': (name, content)}, headers=H)
        assert r.status_code == 400, (name, r.text)
    a = upload(c, 'x.csv', b'id\n1\n2\n')
    assert c.get('/api/datasets/999999/download').status_code == 400
    assert c.get(f'/api/datasets/{a}/download').status_code == 200


def test_migrate_existing_demo_db(tmp_path, monkeypatch):
    """Миграция старой схемы не должна зависеть от локальной demo.sqlite3."""
    db = tmp_path / 'legacy.sqlite3'
    old_schema = (Path(__file__).resolve().parents[1] / 'app' / 'schema_sqlite.sql').read_text(
        encoding='utf-8'
    )
    old_schema = old_schema.replace(",'FIELD_COMPARE','MAPPING'", '')
    old_schema = old_schema.replace(
        ", params_json TEXT NOT NULL DEFAULT '{}',\n    supersedes_rule_id INTEGER REFERENCES quality_rule(id)",
        '',
    )
    with sqlite3.connect(db) as c:
        c.executescript(old_schema)
        c.execute("INSERT INTO data_source VALUES (1,'legacy','Legacy','CSV')")
        c.execute("INSERT INTO data_asset VALUES (42,1,'raw.legacy','RAW','owner','Legacy',1)")
        c.execute("INSERT INTO quality_rule VALUES (42,42,'Legacy rule','NOT_NULL','id',0.95,1)")
        c.execute(
            "INSERT INTO quality_run(id,asset_id,started_at,status,examined_rows,overall_score) VALUES (19,42,'2026-01-01','SUCCESS',1,1)"
        )
        c.execute('INSERT INTO rule_result VALUES (12,19,42,1,0,1,1)')
    monkeypatch.setattr(core, 'DB', db)
    core.init_db()
    with sqlite3.connect(db) as c:
        assert c.execute('SELECT id,name FROM quality_rule').fetchall() == [(42, 'Legacy rule')]
        assert c.execute('SELECT run_id,rule_id FROM rule_result').fetchall() == [(19, 42)]
        assert (
            'MAPPING'
            in c.execute("SELECT sql FROM sqlite_master WHERE name='quality_rule'").fetchone()[0]
        )
        assert c.execute('PRAGMA foreign_key_check').fetchall() == []


def test_background_job_and_preview(ctx):
    c, _ = ctx
    a = upload(c, 'values.csv', b'id,amount\n1,10\n2,bad\n3,30\n')
    prev = c.post(
        f'/api/datasets/{a}/transform/preview',
        headers=H,
        json={'steps': [{'operation': 'replace_invalid_number', 'field': 'amount', 'params': {}}]},
    )
    assert prev.status_code == 200, prev.text
    assert prev.json()['changes'][0]['changed_cells'] == 1
    j = c.post(f'/api/run-async/{a}', headers=H)
    assert j.status_code == 202, j.text
    import time

    for _ in range(100):
        state = c.get(f'/api/jobs/{j.json()["job_id"]}').json()
        if state['status'] in ('FINISHED', 'FAILED'):
            break
        time.sleep(0.05)
    assert state['status'] == 'FINISHED', state
    assert state['run_id'] is not None
    assert c.get(f'/api/trends/{a}').json()['history']
