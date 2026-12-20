"""Security regression and historical rule-version tests (actual HTTP requests)."""

import pytest
from fastapi.testclient import TestClient

import app


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(app, 'DB', tmp_path / 'auth.sqlite3')
    monkeypatch.setattr(app, 'UPLOAD_DIR', tmp_path / 'uploads')
    app.init_db()
    with TestClient(app.app) as client:
        yield client


def setup(c):
    r = c.post(
        '/api/auth/setup', json={'username': 'admin', 'password': 'Super_Secure_Admin_Pass_2026'}
    )
    assert r.status_code == 201, r.text
    return r.json()['csrf_token']


def test_authentication_csrf_and_header_forgery(api):
    assert api.get('/api/state').status_code == 401
    assert api.post('/api/run/1', headers={'X-Demo-Role': 'admin'}).status_code == 401
    csrf = setup(api)
    assert (
        api.post(
            '/api/auth/setup', json={'username': 'evil', 'password': 'Enough_Length_12345'}
        ).status_code
        == 409
    )
    assert api.post('/api/run/1', headers={'X-Demo-Role': 'admin'}).status_code == 403
    assert api.post('/api/run/1', headers={'X-CSRF-Token': csrf}).status_code == 200
    assert (
        api.post(
            '/api/auth/users',
            headers={'X-CSRF-Token': csrf},
            json={
                'username': 'reader',
                'password': 'Viewer_Strong_Password_2026',
                'role': 'viewer',
            },
        ).status_code
        == 201
    )
    response = api.post(
        '/api/auth/login', json={'username': 'reader', 'password': 'Viewer_Strong_Password_2026'}
    )
    assert response.status_code == 200
    viewer_csrf = response.json()['csrf_token']
    assert (
        api.post(
            '/api/run/1', headers={'X-CSRF-Token': viewer_csrf, 'X-Demo-Role': 'admin'}
        ).status_code
        == 403
    )
    assert api.get('/api/auth/users', headers={'X-Demo-Role': 'admin'}).status_code == 403
    assert api.post('/api/auth/logout', headers={'X-CSRF-Token': viewer_csrf}).status_code == 200
    assert api.get('/api/state').status_code == 401


def test_rule_edit_and_immutable_history(api):
    csrf = setup(api)
    rule_data = {
        'asset_id': 1,
        'name': 'Проверка клиента (новая)',
        'rule_type': 'NOT_NULL',
        'field_name': 'customer_id',
        'threshold': 1.0,
        'params': {},
    }
    res = api.put('/api/rules/1', headers={'X-CSRF-Token': csrf}, json=rule_data)
    assert res.status_code == 200, res.text
    assert not res.json()['version_created']
    run = api.post('/api/run/1', headers={'X-CSRF-Token': csrf})
    assert run.status_code == 200, run.text
    rule_data['name'] = 'Клиент: новая версия v2'
    rule_data['threshold'] = 0.95
    updated = api.put('/api/rules/1', headers={'X-CSRF-Token': csrf}, json=rule_data)
    assert updated.status_code == 200, updated.text
    assert updated.json()['version_created']
    with app.conn() as c:
        old = c.execute('SELECT name,threshold,enabled FROM quality_rule WHERE id=1').fetchone()
        new = c.execute(
            'SELECT name,threshold,enabled,supersedes_rule_id FROM quality_rule WHERE id=?',
            (updated.json()['id'],),
        ).fetchone()
        assert old['threshold'] == 1.0 and old['enabled'] == 0
        assert new['threshold'] == 0.95 and new['enabled'] == 1 and new['supersedes_rule_id'] == 1
        assert c.execute('SELECT count(*) FROM rule_result WHERE rule_id=1').fetchone()[0] > 0
    bad = dict(rule_data, field_name='not_a_real_column')
    assert api.put('/api/rules/1', headers={'X-CSRF-Token': csrf}, json=bad).status_code == 400


def test_lockout_and_last_admin_guard(api):
    csrf = setup(api)
    for i in range(5):
        r = api.post(
            '/api/auth/login', json={'username': 'admin', 'password': 'Wrong_Password_012345'}
        )
        assert r.status_code == 401
    assert (
        api.post(
            '/api/auth/login',
            json={'username': 'admin', 'password': 'Super_Secure_Admin_Pass_2026'},
        ).status_code
        == 429
    )
    assert (
        api.patch('/api/auth/users/1?active=false', headers={'X-CSRF-Token': csrf}).status_code
        == 409
    )


def test_real_sql_view_and_scalar_function(api):
    setup(api)
    r = api.get('/api/database/sql-examples')
    assert r.status_code == 200, r.text
    data = r.json()
    assert data['queries'][0]['rows'][0]['passed_ratio'] == 0.9
    assert any(row['asset_id'] == 1 for row in data['queries'][1]['rows'])


def test_upgrading_an_existing_v5_sqlite_db(tmp_path, monkeypatch):
    import sqlite3
    from pathlib import Path

    # The old database can contain rules; migration must preserve them.
    dest = tmp_path / 'copied_v5.sqlite3'
    # Recreate the original pre-auth schema locally; no absolute source path required.
    with sqlite3.connect(dest) as old_db:
        old_db.executescript(
            (Path(__file__).resolve().parents[1] / 'app' / 'schema_sqlite.sql').read_text(
                encoding='utf-8'
            )
        )
        old_db.execute(
            "INSERT INTO data_source(id,code,name,system_type) VALUES(1,'legacy','Legacy','CSV')"
        )
        old_db.execute(
            "INSERT INTO data_asset(id,source_id,qualified_name,layer,owner,description) VALUES(1,1,'raw.legacy','RAW','owner','Legacy asset')"
        )
        old_db.execute(
            "INSERT INTO quality_rule(id,asset_id,name,rule_type,field_name,threshold) VALUES(1,1,'Legacy rule','NOT_NULL','id',0.95)"
        )
    monkeypatch.setattr(app, 'DB', dest)
    app.init_db()
    with app.conn() as c:
        assert c.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert c.execute('PRAGMA foreign_key_check').fetchall() == []
        assert c.execute('SELECT count(*) FROM auth_user').fetchone()[0] == 0
        assert c.execute('SELECT name FROM quality_rule WHERE id=1').fetchone()[0] == 'Legacy rule'
        assert any(
            x['name'] == 'supersedes_rule_id' for x in c.execute('PRAGMA table_info(quality_rule)')
        )
    with TestClient(app.app) as c:
        assert c.get('/api/state').status_code == 401
        assert (
            c.post(
                '/api/auth/setup',
                json={'username': 'admin', 'password': 'First_Time_Admin_Pass_2026'},
            ).status_code
            == 201
        )


def test_postgres_optional_does_not_fake_success(api, monkeypatch):
    csrf = setup(api)
    monkeypatch.delenv('BCHKV_PG_DSN', raising=False)
    response = api.post('/api/database/postgresql/self-test', headers={'X-CSRF-Token': csrf})
    assert response.status_code == 503
    assert 'не подключ' in response.json()['detail']
