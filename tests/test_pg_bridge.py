"""PostgreSQL bridge regression tests, runnable without a real PostgreSQL server.

A live PG integration acceptance remains necessary and is explicitly not
claimed by these tests.
"""

import sys
import types

import pg_bridge
import pytest
from fastapi.testclient import TestClient

import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app, 'DB', tmp_path / 'fresh.sqlite3')
    monkeypatch.setattr(app, 'UPLOAD_DIR', tmp_path / 'uploads')
    monkeypatch.delenv('BCHKV_PG_DSN', raising=False)
    monkeypatch.delenv('BCHKV_PG_PASSWORD', raising=False)
    # Existing .env is not created in the shipped archive.
    app.init_db()
    with TestClient(app.app) as c:
        tok = c.post(
            '/api/auth/setup', json={'username': 'admin', 'password': 'A_Very_Long_Password_2026'}
        ).json()['csrf_token']
        yield c, tok


def test_local_run_is_saved_without_postgres(client):
    c, tok = client
    x = c.post('/api/run/1', headers={'X-CSRF-Token': tok})
    assert x.status_code == 200, x.text
    run_id = x.json()['run_id']
    state = c.get('/api/database/postgresql/status')
    assert state.status_code == 200
    row = next(r for r in state.json()['runs'] if r['run_id'] == run_id)
    assert row['state'] == 'PENDING'
    assert (
        c.post(
            '/api/database/postgresql/sync/' + str(run_id), headers={'X-CSRF-Token': tok}
        ).status_code
        == 503
    )
    with app.conn() as db:
        assert (
            db.execute('SELECT count(*) FROM rule_result WHERE run_id=?', (run_id,)).fetchone()[0]
            == 4
        )


def test_mirror_retry_and_no_data_loss(client, monkeypatch):
    c, tok = client
    run_id = c.post('/api/run/1', headers={'X-CSRF-Token': tok}).json()['run_id']
    monkeypatch.setattr(pg_bridge, 'configured', lambda: True)

    def broken(snapshot):
        raise ConnectionError('fake unavailable')

    monkeypatch.setattr(pg_bridge, '_mirror', broken)
    failed = c.post('/api/database/postgresql/sync/' + str(run_id), headers={'X-CSRF-Token': tok})
    assert failed.status_code == 503
    with app.conn() as db:
        assert (
            db.execute('SELECT state FROM pg_sync_status WHERE run_id=?', (run_id,)).fetchone()[0]
            == 'FAILED'
        )
        assert (
            db.execute('SELECT status FROM quality_run WHERE id=?', (run_id,)).fetchone()[0]
            == 'FAILED'
        )
    seen = []

    def ok(snapshot):
        seen.append(snapshot)
        return {'pg_run_id': 31, 'pg_score': 0.953, 'pg_incidents': 3, 'idempotent': False}

    monkeypatch.setattr(pg_bridge, '_mirror', ok)
    fixed = c.post('/api/database/postgresql/sync/' + str(run_id), headers={'X-CSRF-Token': tok})
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()['pg_run_id'] == 31
    assert len(seen[0]['rules']) == 4
    with app.conn() as db:
        assert (
            db.execute('SELECT state FROM pg_sync_status WHERE run_id=?', (run_id,)).fetchone()[0]
            == 'SYNCED'
        )
        assert (
            db.execute('SELECT count(*) FROM rule_result WHERE run_id=?', (run_id,)).fetchone()[0]
            == 4
        )


def test_postgres_mirror_calls_real_sql_procedure(monkeypatch):
    # Exercise the full mirror's SQL command sequence against a fake DB-API
    # cursor. It verifies the CALL path, not PostgreSQL execution.
    executed = []

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, parameters=None):
            executed.append((sql, parameters))
            if 'SELECT b.pg_run_id' in sql:
                self.value = None
            elif 'RETURNING source_id' in sql:
                self.value = (11,)
            elif 'RETURNING asset_id' in sql:
                self.value = (12,)
            elif 'RETURNING rule_id' in sql:
                self.value = (13,)
            elif 'RETURNING run_id' in sql:
                self.value = (14,)
            elif 'SELECT qr.overall_score' in sql:
                self.value = (0.8, 'FAILED', 1)
            else:
                self.value = None

        def fetchone(self):
            return self.value

    class FakePG:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return FakeCursor()

    monkeypatch.setattr(pg_bridge, 'runtime_connection', lambda role: FakePG())
    monkeypatch.setattr(pg_bridge, '_require_matching_copy', lambda *args: None)
    fake_psycopg = types.ModuleType('psycopg')
    fake_types = types.ModuleType('psycopg.types')
    fake_json = types.ModuleType('psycopg.types.json')
    fake_json.Jsonb = lambda o: o
    monkeypatch.setitem(sys.modules, 'psycopg', fake_psycopg)
    monkeypatch.setitem(sys.modules, 'psycopg.types', fake_types)
    monkeypatch.setitem(sys.modules, 'psycopg.types.json', fake_json)
    snapshot = {
        'instance': '1234567890abcdef1234567890abcdef',
        'asset': {
            'id': 7,
            'local_source_id': 1,
            'source_name': 'CRM',
            'system_type': 'CSV',
            'layer': 'RAW',
            'owner': 'test',
            'description': 'demo',
        },
        'dataset': None,
        'run': {
            'id': 17,
            'asset_id': 7,
            'status': 'FAILED',
            'started_at': '2026-11-02T00:00:00+00:00',
            'examined_rows': 10,
            'violation_events': 2,
            'affected_cells': 2,
            'affected_rows': 2,
            'field_metrics_json': '{}',
            'quality_score': 0.8,
            'coverage_ratio': 1.0,
        },
        'rules': [
            {
                'rule_id': 9,
                'name': 'not null',
                'rule_type': 'NOT_NULL',
                'field_name': 'client',
                'threshold': 0.95,
                'params_json': '{}',
                'checked_rows': 10,
                'failed_rows': 2,
            }
        ],
        'violations': [],
    }
    answer = pg_bridge._mirror(snapshot)
    assert answer['pg_run_id'] == 14
    assert answer['pg_incidents'] == 1
    assert any('CALL governance.pr_finish_run(' in sql for sql, _ in executed)
    assert any('INSERT INTO governance.integration_run' in sql for sql, _ in executed)
    assert any('INSERT INTO governance.rule_result' in sql for sql, _ in executed)


def test_bridge_schema_contains_unique_link():
    from pathlib import Path

    sql = (
        Path(__file__).resolve().parents[1] / 'app' / 'sql' / '05_integration_postgresql.sql'
    ).read_text()
    assert 'PRIMARY KEY(instance_uuid,local_run_id)' in sql
    assert 'pg_run_id bigint NOT NULL UNIQUE' in sql


def test_async_sync_preserves_authenticated_role(client, monkeypatch):
    import time

    c, tok = client
    monkeypatch.setattr(pg_bridge, 'configured', lambda: True)
    observed = []

    def mirror(snapshot):
        observed.append(snapshot['role'])
        return {
            'pg_run_id': 81,
            'pg_score': snapshot['run']['overall_score'],
            'pg_incidents': len(snapshot['incident_rules']),
            'idempotent': False,
        }

    monkeypatch.setattr(pg_bridge, '_mirror', mirror)
    response = c.post('/api/run-async/1', headers={'X-CSRF-Token': tok})
    assert response.status_code == 202
    job_id = response.json()['job_id']
    for _ in range(200):
        job = c.get(f'/api/jobs/{job_id}').json()
        if job['status'] in ('FINISHED', 'FAILED'):
            break
        time.sleep(0.05)
    assert job['status'] == 'FINISHED', job
    assert observed == ['admin']


def test_snapshot_contains_every_saved_example(client):
    c, tok = client
    headers = {'X-CSRF-Token': tok}
    csv = ('id,amount\n' + '\n'.join('1,10' for _ in range(620)) + '\n').encode()
    uploaded = c.post(
        '/api/datasets', files={'file': ('many_violations.csv', csv)}, headers=headers
    )
    assert uploaded.status_code == 201
    run = c.post(f'/api/run/{uploaded.json()["asset_id"]}', headers=headers)
    assert run.status_code == 200
    run_id = run.json()['run_id']
    with app.conn() as db:
        snapshot = pg_bridge._snapshot(db, run_id)
        count = db.execute(
            'SELECT count(*) FROM quality_violation WHERE run_id=?', (run_id,)
        ).fetchone()[0]
    assert count > 500
    assert len(snapshot['violations']) == count


def test_viewer_can_read_report_but_cannot_retry(client, monkeypatch):
    c, tok = client
    headers = {'X-CSRF-Token': tok}
    run = c.post('/api/run/1', headers=headers).json()['run_id']
    response = c.post(
        '/api/auth/users',
        json={'username': 'readonly', 'password': 'Readonly_Test_Password_12345', 'role': 'viewer'},
        headers=headers,
    )
    assert response.status_code == 201
    login = c.post(
        '/api/auth/login', json={'username': 'readonly', 'password': 'Readonly_Test_Password_12345'}
    )
    assert login.status_code == 200
    viewer = {'X-CSRF-Token': login.json()['csrf_token']}
    monkeypatch.setattr(pg_bridge, 'configured', lambda: True)
    observed = []

    def read_report(conn, run_id, role):
        observed.append((run_id, role))
        return {'sql_role': pg_bridge.SQL_ROLES[role]}

    monkeypatch.setattr(pg_bridge, 'report', read_report)
    assert c.get(f'/api/database/postgresql/report/{run}').json()['sql_role'] == 'bchkv_pg_viewer'
    assert observed == [(run, 'viewer')]
    assert c.post(f'/api/database/postgresql/sync/{run}', headers=viewer).status_code == 403
