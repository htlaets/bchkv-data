"""Сквозная приёмка на изолированной тестовой БД PostgreSQL 16+.

Включается только BCHKV_LIVE_PG_TEST=1. Проверяет настоящие транзакции,
а не замену SQL-драйвера. Один тест временно отзывает право записи у steward.
"""

import json
import os
import socket
import time

import pg_bridge
import pytest
from fastapi.testclient import TestClient

import app

pytestmark = pytest.mark.skipif(
    os.environ.get('BCHKV_LIVE_PG_TEST') != '1',
    reason='Требуется изолированная тестовая БД PostgreSQL',
)

PASSWORD = 'Local_Test_Account_Only_12345'


def login(client, role):
    response = client.post('/api/auth/login', json={'username': role, 'password': PASSWORD})
    assert response.status_code == 200, response.text
    return {'X-CSRF-Token': response.json()['csrf_token']}


@pytest.fixture
def api(tmp_path, monkeypatch):
    assert pg_bridge.configured(), 'Сначала настройте PostgreSQL и выполните --install --check'
    monkeypatch.setattr(app, 'DB', tmp_path / 'live.sqlite3')
    monkeypatch.setattr(app, 'UPLOAD_DIR', tmp_path / 'uploads')
    with TestClient(app.app) as client:
        setup = client.post('/api/auth/setup', json={'username': 'admin', 'password': PASSWORD})
        assert setup.status_code == 201, setup.text
        headers = {'X-CSRF-Token': setup.json()['csrf_token']}
        for role in ('steward', 'viewer'):
            response = client.post(
                '/api/auth/users',
                json={'username': role, 'password': PASSWORD, 'role': role},
                headers=headers,
            )
            assert response.status_code == 201, response.text
        yield client


def upload(client, headers, rows=3):
    # Повторяющийся id даёт гарантированное нарушение UNIQUE, независимо от даты.
    content = ('id,amount\n' + '\n'.join('1,10' for _ in range(rows)) + '\n').encode()
    response = client.post(
        '/api/datasets', files={'file': ('pg_test.csv', content)}, headers=headers
    )
    assert response.status_code == 201, response.text
    return response.json()['asset_id']


def run_async(client, asset_id, headers):
    response = client.post(f'/api/run-async/{asset_id}', headers=headers)
    assert response.status_code == 202, response.text
    job_id = response.json()['job_id']
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        job = client.get(f'/api/jobs/{job_id}').json()
        if job['status'] in ('FINISHED', 'FAILED'):
            assert job['status'] == 'FINISHED', job
            return job['run_id']
        time.sleep(0.1)
    pytest.fail('Фоновая проверка не завершилась')


def local_snapshot(run_id):
    with app.conn() as db:
        snapshot = pg_bridge._snapshot(db, run_id)
        assert snapshot['run']['status'] == 'FAILED'
        assert snapshot['rules'] and snapshot['violations'] and snapshot['incident_rules']
        return snapshot


def sync_status(client, run_id):
    response = client.get('/api/database/postgresql/status')
    assert response.status_code == 200, response.text
    return next(row for row in response.json()['runs'] if row['run_id'] == run_id)


def report(client, run_id):
    response = client.get(f'/api/database/postgresql/report/{run_id}')
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['consistent'], result
    assert result['sql_login'] == 'bchkv_runtime', result
    return result


def retry(client, run_id, headers):
    response = client.post(f'/api/database/postgresql/sync/{run_id}', headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def pg_counts(snapshot):
    """Счётчики всего экземпляра, включая записи без строки integration_run."""
    inst = snapshot['instance']
    asset_id = snapshot['asset']['id']
    name = f'bridge.{inst[:16]}.asset_{asset_id}'
    source_code = f'bridge_{inst[:16]}_{snapshot["asset"]["local_source_id"]}'
    with pg_bridge.runtime_connection('viewer') as pg:
        with pg.cursor() as cur:
            cur.execute(
                """SELECT
                (SELECT count(*) FROM governance.data_source WHERE source_code=%s),
                (SELECT count(*) FROM governance.data_asset WHERE qualified_name=%s),
                (SELECT count(*) FROM governance.quality_run r JOIN governance.data_asset a USING(asset_id) WHERE a.qualified_name=%s),
                (SELECT count(*) FROM governance.integration_run WHERE instance_uuid=%s AND local_run_id=%s),
                (SELECT count(*) FROM governance.rule_result rr JOIN governance.quality_run r USING(run_id) JOIN governance.data_asset a USING(asset_id) WHERE a.qualified_name=%s),
                (SELECT count(*) FROM governance.quality_incident i JOIN governance.quality_run r USING(run_id) JOIN governance.data_asset a USING(asset_id) WHERE a.qualified_name=%s),
                (SELECT count(*) FROM governance.quality_violation v JOIN governance.quality_run r USING(run_id) JOIN governance.data_asset a USING(asset_id) WHERE a.qualified_name=%s)""",
                (source_code, name, name, inst, snapshot['run']['id'], name, name, name),
            )
            return cur.fetchone()


def assert_single_copy(snapshot):
    expected = (
        1,
        1,
        1,
        1,
        len(snapshot['rules']),
        len(snapshot['incident_rules']),
        len(snapshot['violations']),
    )
    assert pg_counts(snapshot) == expected, (pg_counts(snapshot), expected)


def test_gui_roles_and_server_logic(api):
    """Запуск из GUI/API под steward, затем чтение PostgreSQL под viewer."""
    admin = login(api, 'admin')
    response = api.post('/api/database/postgresql/self-test', headers=admin)
    assert response.status_code == 200 and response.json()['passed'], response.text
    headers = login(api, 'steward')
    asset = upload(api, headers, rows=620)
    run_id = run_async(api, asset, headers)
    snapshot = local_snapshot(run_id)
    assert len(snapshot['violations']) > 500
    assert sync_status(api, run_id)['state'] == 'SYNCED'
    result = report(api, run_id)
    assert result['executed_as'] == result['sql_role'] == 'bchkv_pg_steward'
    assert result['can_insert'] and result['can_finish']
    assert_single_copy(snapshot)

    viewer = login(api, 'viewer')
    readonly = report(api, run_id)
    assert readonly['sql_role'] == 'bchkv_pg_viewer'
    assert not readonly['can_insert'] and not readonly['can_finish']
    assert api.post(f'/api/run-async/{asset}', headers=viewer).status_code == 403
    assert api.post(f'/api/database/postgresql/sync/{run_id}', headers=viewer).status_code == 403
    assert api.post('/api/database/postgresql/self-test', headers=viewer).status_code == 403

    # Запрет подтверждается самим сервером PostgreSQL, а не только HTTP 403.
    from psycopg.errors import InsufficientPrivilege

    for command in (
        'UPDATE governance.quality_run SET overall_score=0 WHERE run_id=%s',
        'CALL governance.pr_finish_run(%s)',
    ):
        with pytest.raises(InsufficientPrivilege) as error:
            with pg_bridge.runtime_connection('viewer') as pg:
                with pg.cursor() as cur:
                    cur.execute(command, (result['pg_run_id'],))
        assert error.value.sqlstate == '42501'
    assert_single_copy(snapshot)
    assert local_snapshot(run_id) == snapshot
    print('GUI/API: steward → SQL triggers + CALL → viewer SELECT; 403 and SQLSTATE 42501')
    print('PG reconciliation:', json.dumps(readonly, ensure_ascii=False))


def test_retry_after_connection_failure(api, monkeypatch):
    """Действительное подключение к недоступному TCP-порту, затем нормальная передача."""
    headers = login(api, 'steward')
    asset = upload(api, headers)
    with socket.socket() as blocked:
        blocked.bind(('127.0.0.1', 0))
        port = blocked.getsockname()[1]
        # Сокет занят, но не слушает. Соединение PostgreSQL не установится.
        with monkeypatch.context() as fault:
            fault.setenv(
                'BCHKV_PG_RUNTIME_DSN', f'postgresql://bchkv_runtime:unused@127.0.0.1:{port}/bchkv'
            )
            run_id = run_async(api, asset, headers)
            assert sync_status(api, run_id)['state'] == 'FAILED'
    snapshot = local_snapshot(run_id)
    assert pg_counts(snapshot) == (0, 0, 0, 0, 0, 0, 0)
    first = retry(api, run_id, headers)
    assert first['idempotent'] is False
    assert sync_status(api, run_id)['state'] == 'SYNCED'
    assert report(api, run_id)['consistent']
    again = retry(api, run_id, headers)
    assert again['idempotent'] is True and again['pg_run_id'] == first['pg_run_id']
    assert_single_copy(snapshot)
    assert local_snapshot(run_id) == snapshot
    print(
        f'Connection failure: FAILED → SYNCED, repeat PG ID={again["pg_run_id"]}, counts={pg_counts(snapshot)}'
    )


def test_retry_after_transaction_rollback(api):
    """Отказ INSERT в integration_run в конце настоящей транзакции PostgreSQL."""
    headers = login(api, 'steward')
    asset = upload(api, headers)
    # Временно отзываем право на последнюю запись, после CALL и создания инцидентов.
    with pg_bridge.pg_connection() as owner:
        with owner.cursor() as cur:
            cur.execute('REVOKE INSERT ON governance.integration_run FROM bchkv_pg_steward')
    try:
        run_id = run_async(api, asset, headers)
        state = sync_status(api, run_id)
        assert state['state'] == 'FAILED', state
        assert json.loads(state['detail'])['sqlstate'] == '42501', state
        snapshot = local_snapshot(run_id)
        assert pg_counts(snapshot) == (0, 0, 0, 0, 0, 0, 0)
    finally:
        with pg_bridge.pg_connection() as owner:
            with owner.cursor() as cur:
                cur.execute('GRANT INSERT ON governance.integration_run TO bchkv_pg_steward')
    first = retry(api, run_id, headers)
    assert first['idempotent'] is False
    assert report(api, run_id)['consistent']
    assert_single_copy(snapshot)
    assert local_snapshot(run_id) == snapshot
    print(
        f'SQLSTATE 42501: rollback before COMMIT, retry PG ID={first["pg_run_id"]}, counts={pg_counts(snapshot)}'
    )


def test_retry_after_commit_confirmation_lost(api, monkeypatch):
    """COMMIT реально выполняется. Имитируем только потерю подтверждения на стороне клиента."""
    headers = login(api, 'steward')
    asset = upload(api, headers)
    mirror = pg_bridge._mirror
    committed = []

    def lose_confirmation(snapshot):
        result = mirror(snapshot)  # Выход из контекста psycopg уже зафиксировал транзакцию.
        committed.append(result['pg_run_id'])
        raise ConnectionError('Test: commit acknowledgement lost')

    with monkeypatch.context() as fault:
        fault.setattr(pg_bridge, '_mirror', lose_confirmation)
        run_id = run_async(api, asset, headers)
        assert sync_status(api, run_id)['state'] == 'FAILED'
    snapshot = local_snapshot(run_id)
    assert len(committed) == 1
    assert_single_copy(snapshot)
    first_counts = pg_counts(snapshot)
    repeated = retry(api, run_id, headers)
    assert repeated['idempotent'] is True and repeated['pg_run_id'] == committed[0]
    assert sync_status(api, run_id)['state'] == 'SYNCED'
    assert report(api, run_id)['consistent']
    assert retry(api, run_id, headers)['pg_run_id'] == committed[0]
    assert pg_counts(snapshot) == first_counts
    assert local_snapshot(run_id) == snapshot
    print(f'Lost acknowledgement: preserved PG ID={committed[0]}, counts={first_counts}')


def test_success_run_and_rule_audit(api):
    """Два штатных запуска под steward: сервер завершает их и ведёт аудит правил."""
    headers = login(api, 'steward')
    data = b'id,amount\n1,10\n2,20\n3,30\n'
    response = api.post('/api/datasets', files={'file': ('pg_clean.csv', data)}, headers=headers)
    assert response.status_code == 201, response.text
    asset = response.json()['asset_id']
    first_id = run_async(api, asset, headers)
    second_id = run_async(api, asset, headers)
    first, second = report(api, first_id), report(api, second_id)
    assert first['pg_run_id'] != second['pg_run_id']
    for result in (first, second):
        assert result['pg_status'] == 'SUCCESS' and result['pg_score'] == 1
        assert result['incidents_pg'] == result['examples_pg'] == 0
        assert result['executed_as'] == 'bchkv_pg_steward'
    with pg_bridge.runtime_connection('viewer') as pg:
        with pg.cursor() as cur:
            cur.execute(
                """SELECT count(*) FROM governance.audit_event a
                JOIN governance.rule_result rr ON a.object_id=rr.rule_id
                WHERE rr.run_id=%s AND a.object_type='quality_rule'
                  AND a.action_type='UPDATE' AND a.actor_name='bchkv_pg_steward'""",
                (second['pg_run_id'],),
            )
            assert cur.fetchone()[0] == second['rules_pg']
    print(
        f'SUCCESS: two distinct runs {first["pg_run_id"]}, {second["pg_run_id"]}; rule audit confirmed'
    )


def test_simultaneous_retry(api, monkeypatch):
    """Два запроса повторной передачи одного запуска не создают две копии."""
    from concurrent.futures import ThreadPoolExecutor

    headers = login(api, 'steward')
    asset = upload(api, headers)
    with socket.socket() as blocked:
        blocked.bind(('127.0.0.1', 0))
        port = blocked.getsockname()[1]
        with monkeypatch.context() as fault:
            fault.setenv(
                'BCHKV_PG_RUNTIME_DSN', f'postgresql://bchkv_runtime:unused@127.0.0.1:{port}/bchkv'
            )
            run_id = run_async(api, asset, headers)
            assert sync_status(api, run_id)['state'] == 'FAILED'
    snapshot = local_snapshot(run_id)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: retry(api, run_id, headers), range(2)))
    assert results[0]['pg_run_id'] == results[1]['pg_run_id']
    assert sorted(result['idempotent'] for result in results) == [False, True]
    assert sync_status(api, run_id)['state'] == 'SYNCED'
    assert report(api, run_id)['consistent']
    assert_single_copy(snapshot)
    assert local_snapshot(run_id) == snapshot
    print(f'Concurrent retry: one PG ID={results[0]["pg_run_id"]}, counts={pg_counts(snapshot)}')
