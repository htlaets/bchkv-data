"""Приёмка веб-интерфейса с настоящим PostgreSQL и отдельной SQLite.

Запускать только на изолированной тестовой БД: один сценарий временно отзывает право INSERT.
Playwright и Chromium устанавливаются отдельно. Скриншоты создаются в docs.
"""

import argparse
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pg_bridge
from playwright.sync_api import expect, sync_playwright

BASE = Path(__file__).resolve().parent


def change_insert_permission(grant):
    command = (
        'GRANT INSERT ON governance.integration_run TO bchkv_pg_steward'
        if grant
        else 'REVOKE INSERT ON governance.integration_run FROM bchkv_pg_steward'
    )
    with pg_bridge.pg_connection() as pg:
        with pg.cursor() as cur:
            cur.execute(command)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chromium', help='Путь к установленному Chromium (необязательно)')
    parser.add_argument('--output', type=Path, default=BASE.parent / 'docs' / 'browser')
    parser.add_argument(
        '--test-db',
        action='store_true',
        required=True,
        help='Подтверждение, что БД изолирована и предназначена для тестирования',
    )
    args = parser.parse_args()
    expect.set_options(timeout=60_000)
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    password = secrets.token_urlsafe(24)
    with tempfile.TemporaryDirectory(prefix='bchkv_browser_') as tmp:
        path = Path(tmp)
        local_db = path / 'browser.sqlite3'
        sample = path / 'retry_sample.csv'
        sample.write_text('id,amount\n' + '1,10\n' * 620, encoding='utf-8')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        url = f'http://127.0.0.1:{port}'
        env = {**os.environ, 'DATAQ_DB': str(local_db), 'DATAQ_UPLOAD_DIR': str(path / 'uploads')}
        with (args.output / 'http_server.log').open('w', encoding='utf-8') as log:
            server = subprocess.Popen(
                [
                    sys.executable,
                    '-m',
                    'uvicorn',
                    'app:app',
                    '--host',
                    '127.0.0.1',
                    '--port',
                    str(port),
                ],
                cwd=BASE,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
            try:
                with httpx.Client(trust_env=False) as http:
                    for _ in range(120):
                        try:
                            if http.get(url).status_code == 200:
                                break
                        except httpx.HTTPError:
                            pass
                        time.sleep(0.25)
                    else:
                        raise RuntimeError('FastAPI не запустился')
                with sync_playwright() as pw:
                    launch = {'args': ['--no-sandbox', '--disable-dev-shm-usage', '--no-zygote']}
                    if args.chromium:
                        launch['executable_path'] = args.chromium
                    browser = pw.chromium.launch(**launch)
                    page = browser.new_page(
                        viewport={'width': 1600, 'height': 1050},
                        device_scale_factor=1,
                        locale='ru-RU',
                    )
                    page.set_default_timeout(30_000)
                    page_errors = []
                    page.on('pageerror', lambda error: page_errors.append(str(error)))
                    page.goto(url)

                    def login(username):
                        expect(page.locator('#auth-wall')).to_be_visible()
                        page.locator('#auth-username').fill(username)
                        page.locator('#auth-password').fill(password)
                        page.locator('#auth-button').click()
                        expect(page.locator('#auth-wall')).to_be_hidden()
                        expect(page.locator('#login-identity')).to_contain_text(username)
                        page.wait_for_function('STATE !== null')

                    def menu(view):
                        page.locator(f'[data-view="{view}"]').click()

                    def snapshot(run_id):
                        with sqlite3.connect(local_db) as db:
                            db.row_factory = sqlite3.Row
                            return pg_bridge._snapshot(db, run_id)

                    def run_file(file):
                        menu('upload')
                        page.locator('#dataset-file').set_input_files(file)
                        expect(page.locator('#file-label')).to_contain_text(file.name)
                        page.locator('#upload-button').click()
                        try:
                            expect(page.locator('#location-name')).to_have_text(
                                'Каталог наборов', timeout=20_000
                            )
                        except AssertionError:
                            print(
                                'Upload failure:',
                                page.locator('#content').inner_text(),
                                page_errors,
                                flush=True,
                            )
                            page.screenshot(path=args.output / 'debug.png')
                            raise
                        menu('rules')
                        page.get_by_role('button', name='Выполнить проверку').click()
                        expect(page.locator('#location-name')).to_have_text('Результаты проверок')
                        with sqlite3.connect(local_db) as db:
                            return db.execute('SELECT max(id) FROM quality_run').fetchone()[0]

                    def pg_row(run_id):
                        return page.locator('#pg-bridge tr').filter(has_text=f'RUN-{run_id}').first

                    def reconcile(run_id):
                        pg_row(run_id).get_by_role('button', name='Сверить').click()
                        expect(page.locator('#pg-report')).to_contain_text(
                            'SQLite и PostgreSQL совпадают'
                        )

                    def capture(name):
                        pg_panel = page.locator('.panel').filter(
                            has=page.get_by_role(
                                'heading', name='PostgreSQL · реальные функции, триггеры и CALL'
                            )
                        )
                        page.locator('#toast').wait_for(state='hidden')
                        pg_panel.screenshot(path=args.output / name, animations='disabled')

                    login('admin')
                    menu('users')
                    for role in ('steward', 'viewer'):
                        page.locator('#new-user-name').fill(role)
                        page.locator('#new-user-role').select_option(role)
                        page.locator('#new-user-password').fill(password)
                        page.get_by_role('button', name='Создать', exact=True).click()
                        expect(page.locator('#user-list')).to_contain_text(role)
                    page.get_by_role('button', name='Выйти').click()
                    login('steward')
                    run_id = run_file(BASE / 'examples' / 'orders_quality.csv')
                    main_snapshot = snapshot(run_id)
                    assert main_snapshot['run']['examined_rows'] == 620
                    assert main_snapshot['rules']
                    assert main_snapshot['violations'] and main_snapshot['incident_rules']
                    menu('database')
                    expect(pg_row(run_id)).to_contain_text('SYNCED')
                    reconcile(run_id)
                    result = pg_bridge.report(lambda: local_connection(local_db), run_id, 'steward')
                    assert result['sql_role'] == 'bchkv_pg_steward' and result['consistent']
                    capture('01_quality_run_steward.png')

                    # Реальный отказ на последнем INSERT и откат всей транзакции.
                    change_insert_permission(False)
                    try:
                        retry_id = run_file(sample)
                        before = snapshot(retry_id)
                        menu('database')
                        expect(pg_row(retry_id)).to_contain_text('SQLSTATE 42501')
                        expect(
                            pg_row(retry_id).get_by_role('button', name='Синхронизировать')
                        ).to_be_enabled()
                        capture('02_sync_failed.png')
                    finally:
                        change_insert_permission(True)
                    pg_row(retry_id).get_by_role('button', name='Синхронизировать').click()
                    expect(pg_row(retry_id)).to_contain_text('SYNCED')
                    expect(page.locator('#pg-report')).to_contain_text(
                        'SQLite и PostgreSQL совпадают'
                    )
                    first = pg_bridge.report(
                        lambda: local_connection(local_db), retry_id, 'steward'
                    )
                    capture('03_sync_recovered.png')
                    pg_row(retry_id).get_by_role('button', name='Проверить повтор').click()
                    expect(page.locator('#toast')).to_contain_text('без дублей')
                    expect(pg_row(retry_id)).to_contain_text('SYNCED')
                    second = pg_bridge.report(
                        lambda: local_connection(local_db), retry_id, 'steward'
                    )
                    assert first == second and before == snapshot(retry_id)
                    assert first['consistent']
                    with pg_bridge.runtime_connection('viewer') as pg:
                        with pg.cursor() as cur:
                            cur.execute(
                                """SELECT count(*) FROM governance.quality_run
                                WHERE asset_id=(SELECT asset_id FROM governance.quality_run WHERE run_id=%s)""",
                                (second['pg_run_id'],),
                            )
                            assert cur.fetchone()[0] == 1
                            cur.execute(
                                """SELECT count(*) FROM governance.integration_run
                                WHERE instance_uuid=%s AND local_run_id=%s""",
                                (before['instance'], retry_id),
                            )
                            assert cur.fetchone()[0] == 1
                    # Полный экран сохраняет уведомление о повторе без обрезания.
                    page.locator('#pg-report').scroll_into_view_if_needed()
                    page.screenshot(
                        path=args.output / '04_sync_repeated.png', animations='disabled'
                    )

                    page.get_by_role('button', name='Выйти').click()
                    login('viewer')
                    menu('database')
                    reconcile(run_id)
                    expect(page.locator('#pg-report')).to_contain_text('bchkv_pg_viewer')
                    expect(page.locator('#pg-report')).to_contain_text('INSERT: Нет · CALL: Нет')
                    expect(
                        pg_row(run_id).get_by_role('button', name='Проверить повтор')
                    ).to_be_disabled()
                    viewer_result = pg_bridge.report(
                        lambda: local_connection(local_db), run_id, 'viewer'
                    )
                    assert not viewer_result['can_insert'] and not viewer_result['can_finish']
                    capture('05_viewer_permissions.png')
                    browser.close()
                    assert not page_errors, page_errors

                    with local_connection(local_db) as db:
                        diagnostics = {
                            'integrity': db.execute('PRAGMA integrity_check').fetchone()[0],
                            'foreign_key_issues': len(
                                db.execute('PRAGMA foreign_key_check').fetchall()
                            ),
                        }
                    assert diagnostics == {'integrity': 'ok', 'foreign_key_issues': 0}
                    evidence = {
                        'dataset': 'orders_quality.csv',
                        'quality_run': main_snapshot['run'],
                        'quality_report': result,
                        'viewer_report': viewer_result,
                        'retry_report': second,
                        'retry_same_pg_id': first['pg_run_id'] == second['pg_run_id'],
                        'retry_local_unchanged': before == snapshot(retry_id),
                        'retry_pg_run_count': 1,
                        'retry_mapping_count': 1,
                        'sqlite_diagnostics': diagnostics,
                        'browser_errors': page_errors,
                    }
                    (args.output / 'browser_acceptance.json').write_text(
                        json.dumps(evidence, ensure_ascii=False, indent=2), encoding='utf-8'
                    )
                    print(json.dumps(evidence, ensure_ascii=False, indent=2))
                    print(
                        'PASS: Chromium → HTTP → FastAPI → PostgreSQL; восстановление и повтор без дублей'
                    )
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()


@contextmanager
def local_connection(path):
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
    finally:
        connection.close()


if __name__ == '__main__':
    main()
