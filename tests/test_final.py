"""Проверки SQL-триггеров, безопасного архивирования и московского времени."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_support import AuthenticatedTestClient

import app as core


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(core, 'DB', tmp_path / 'integration.sqlite3')
    monkeypatch.setattr(core, 'UPLOAD_DIR', tmp_path / 'uploads')
    core.init_db()
    with TestClient(core.app) as c:
        yield AuthenticatedTestClient(c)


def test_database_selftest(client):
    assert client.post('/api/database/self-test').status_code == 403
    response = client.post('/api/database/self-test', headers={'X-Demo-Role': 'steward'})
    assert response.status_code == 200, response.text
    d = response.json()
    assert d['all_passed'], d
    assert len(d['results']) == 5
    diag = client.get('/api/database/diagnostics').json()
    assert diag['trigger_count'] >= 7
    assert diag['foreign_key_issues'] == 0
    assert diag['integrity_check'] == 'ok'


def test_incident_audit_and_new_sql_guards(client):
    response = client.post('/api/run/1', headers={'X-Demo-Role': 'steward'})
    assert response.status_code == 200, response.text
    state = client.get('/api/state').json()
    run_id = response.json()['run_id']
    incidents = [v for v in state['incident'] if v['run_id'] == run_id]
    assert incidents
    with core.conn() as c:
        for inc in incidents:
            assert (
                c.execute('SELECT count(*) FROM incident WHERE id=?', (inc['id'],)).fetchone()[0]
                == 1
            )
        # Invalid cross-asset insertion should be rejected by SQL, not Python.
        c.execute(
            "INSERT INTO quality_run(asset_id,started_at,status) VALUES(2,'2026-01-01','RUNNING')"
        )
        run2 = c.execute('SELECT max(id) FROM quality_run').fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(
                'INSERT INTO rule_result(run_id,rule_id,checked_rows,failed_rows,passed_ratio,passed) VALUES(?,?,10,0,1.0,1)',
                (run2, 1),
            )
    update = client.patch('/api/rules/1?enabled=false', headers={'X-Demo-Role': 'steward'})
    assert update.status_code == 200
    state = client.get('/api/state').json()
    assert any(r['action'] == 'SQL_RULE_ENABLE_CHANGED' for r in state['audit_event'])


def test_soft_archive_preserves_files_and_history(client):
    r = client.post(
        '/api/datasets',
        files={'file': ('to_archive.csv', b'id,name\n1,a\n2,b\n')},
        headers={'X-Demo-Role': 'steward'},
    )
    assert r.status_code == 201
    asset = r.json()['asset_id']
    assert (
        client.delete(f'/api/datasets/{asset}', headers={'X-Demo-Role': 'viewer'}).status_code
        == 403
    )
    assert (
        client.delete(f'/api/datasets/{asset}', headers={'X-Demo-Role': 'admin'}).status_code == 200
    )
    s = client.get('/api/state').json()
    assert not any(x['asset_id'] == asset for x in s['datasets'])
    assert client.get(f'/api/datasets/{asset}/download').status_code == 200
    assert client.post(f'/api/run/{asset}', headers={'X-Demo-Role': 'steward'}).status_code == 409
    assert any(
        x['action'] == 'ARCHIVE_DATASET' and x['object_id'] == asset for x in s['audit_event']
    )


def test_moscow_timezone_string():
    html = (Path(core.__file__).parent / 'index.html').read_text(encoding='utf-8')
    script = (Path(core.__file__).parent / 'static' / 'app.js').read_text(encoding='utf-8')
    assert 'Europe/Moscow' in script
    assert '/static/app.js' in html
    assert 'data-view="database"' in html
