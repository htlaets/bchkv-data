"""Регрессия для исправлений версии 6.2."""

import json
import sqlite3

import pytest
from data_engine import DatasetError, pass_ratio
from extend_engine import read_json_table, transform
from fastapi.testclient import TestClient
from test_support import AuthenticatedTestClient

import app


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(app, 'DB', tmp_path / 'revision.sqlite3')
    monkeypatch.setattr(app, 'UPLOAD_DIR', tmp_path / 'uploads')
    with TestClient(app.app) as client:
        yield AuthenticatedTestClient(client)


EDIT = {'X-Demo-Role': 'steward'}
ADMIN = {'X-Demo-Role': 'admin'}


def upload(api, name='test.csv'):
    response = api.post(
        '/api/datasets', files={'file': (name, b'id,value\n1,ok\n2,\n')}, headers=EDIT
    )
    assert response.status_code == 201, response.text
    return response.json()['asset_id']


def test_normalized_json_keys_keep_values(tmp_path):
    path = tmp_path / 'test.json'
    path.write_text(json.dumps([{' id ': 7, ' amount ': 12}]), encoding='utf-8')
    headers, rows, _ = read_json_table(path)
    assert headers == ['id', 'amount']
    assert rows == [{'id': '7', 'amount': '12'}]


def test_rename_rejects_casefold_duplicate():
    with pytest.raises(DatasetError):
        transform(
            ['id', 'amount'],
            [{'id': '1', 'amount': '2'}],
            [
                {'operation': 'rename', 'field': 'amount', 'params': {'new_name': 'ID'}},
            ],
        )


def test_ratio_uses_postgresql_rounding(api):
    assert pass_ratio(128, 127) == 0.007813
    assert pass_ratio(0, 0) is None
    assert pass_ratio(10, 11) is None
    with app.conn() as db:
        assert db.execute('SELECT dq_pass_ratio(128,127)').fetchone()[0] == 0.007813


def test_catalog_search_is_case_insensitive_and_literal(api):
    aid = upload(api, 'Данные_2026.csv')
    matches = api.get('/api/catalog', params={'search': 'ДАННЫЕ_2026'}).json()
    assert matches['total'] == 1
    assert matches['entries'][0]['dataset']['asset_id'] == aid
    assert api.get('/api/catalog', params={'search': '%'}).json()['total'] == 0
    assert api.delete(f'/api/datasets/{aid}', headers=ADMIN).status_code == 200
    assert api.get('/api/catalog', params={'search': 'ДАННЫЕ_2026'}).json()['total'] == 0


def test_rule_versions_and_sql_history_guard(api):
    assert api.post('/api/run/1', headers=EDIT).status_code == 200
    payload = {
        'asset_id': 1,
        'name': 'Новая версия',
        'rule_type': 'NOT_NULL',
        'field_name': 'customer_id',
        'threshold': 0.95,
        'params': {},
    }
    assert api.put('/api/rules/1', headers=EDIT, json=payload).status_code == 200
    assert api.patch('/api/rules/1?enabled=true', headers=EDIT).status_code == 409
    with app.conn() as db:
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            db.execute('UPDATE rule_result SET passed=1 WHERE rule_id=1')
        with pytest.raises(sqlite3.IntegrityError, match='new version'):
            db.execute('UPDATE quality_rule SET threshold=0.1 WHERE id=1')
        assert db.execute('SELECT count(*) FROM rule_result WHERE rule_id=1').fetchone()[0] == 1
        assert (
            db.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger'").fetchone()[0] == 9
        )


def test_archived_asset_cannot_be_reactivated_indirectly(api):
    aid = upload(api)
    state = api.get('/api/state').json()
    rid = next(rule['id'] for rule in state['quality_rule'] if rule['asset_id'] == aid)
    schedule = api.post(
        '/api/schedules', json={'asset_id': aid, 'interval_minutes': 60}, headers=EDIT
    ).json()['id']
    assert api.delete(f'/api/datasets/{aid}', headers=ADMIN).status_code == 200
    assert api.patch(f'/api/rules/{rid}?enabled=true', headers=EDIT).status_code == 409
    assert api.patch(f'/api/schedules/{schedule}?enabled=true', headers=EDIT).status_code == 409
    assert (
        api.post(
            '/api/lineage',
            json={'parent_asset_id': 1, 'child_asset_id': aid, 'transformation': 'Проверка'},
            headers=ADMIN,
        ).status_code
        == 409
    )


def test_modified_file_is_rejected(api):
    aid = upload(api)
    with app.conn() as db:
        row = db.execute('SELECT * FROM imported_dataset WHERE asset_id=?', (aid,)).fetchone()
        path = app.dataset_path(row)
    path.write_bytes(b'id,value\n1,changed\n')
    response = api.post(f'/api/run/{aid}', headers=EDIT)
    assert response.status_code == 409


def test_static_files_and_api_contract(api):
    assert api.get('/static/app.js').status_code == 200
    assert api.get('/static/styles.css').status_code == 200
    schema = api.get('/openapi.json').json()
    params = schema['paths']['/api/run/{asset_id}']['post'].get('parameters', [])
    assert not any(
        param['in'] == 'header' and param['name'].lower() == 'x-demo-role' for param in params
    )
