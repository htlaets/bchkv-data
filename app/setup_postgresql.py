"""Установка и проверка SQL-компонентов PostgreSQL без сброса данных."""

import argparse
import sys
from pathlib import Path

import pg_bridge

SQL_DIR = Path(__file__).parent / 'sql'
FILES = (
    '01_schema_postgresql.sql',
    '02_logic_postgresql.sql',
    '03_extensions_postgresql_v4.sql',
    '05_integration_postgresql.sql',
    '06_roles_postgresql.sql',
)


def check_schema(pg):
    with pg.cursor() as cur:
        cur.execute("""
            SELECT to_regprocedure('governance.pr_finish_run(bigint)'),
                   to_regprocedure('governance.fn_run_score(bigint)'),
                   to_regprocedure('governance.fn_downstream_assets(bigint)'),
                   to_regclass('governance.integration_run'),
                   to_regclass('governance.v_quality_summary')
        """)
        if not all(cur.fetchone()):
            raise RuntimeError('Отсутствуют SQL-объекты; выполните --install')
        cur.execute("""
            SELECT t.tgname FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'governance' AND NOT t.tgisinternal
              AND t.tgenabled <> 'D'
        """)
        expected = {
            'trg_01_validate_result',
            'trg_02_guard_lineage',
            'trg_03_open_incident',
            'trg_04_audit_rule',
        }
        if not expected.issubset({row[0] for row in cur.fetchall()}):
            raise RuntimeError('Отсутствуют необходимые триггеры')
    print('PASS: функции, процедура, представление и четыре триггера PostgreSQL')


def main():
    parser = argparse.ArgumentParser(description='Настройка PostgreSQL для BCHKV_DATA')
    parser.add_argument('--install', action='store_true', help='Установить SQL-схему')
    parser.add_argument('--check', action='store_true', help='Проверить SQL-объекты')
    parser.add_argument(
        '--acceptance', action='store_true', help='Выполнить приёмочный SQL-сценарий'
    )
    args = parser.parse_args()
    if not (args.install or args.check or args.acceptance):
        parser.error('Укажите --install, --check или --acceptance')
    if not pg_bridge.configured():
        raise RuntimeError('Заполните .env в корне проекта')
    with pg_bridge.pg_connection() as pg:
        # Каждый установочный сценарий содержит собственную транзакцию.
        pg.autocommit = True
        if args.install:
            from psycopg import sql

            password = pg_bridge._envfile().get('BCHKV_PG_RUNTIME_PASSWORD')
            if (
                not password
                or password == 'REPLACE_WITH_ANOTHER_RANDOM_LONG_PASSWORD'
                or len(password) < 12
            ):
                raise RuntimeError(
                    'Задайте отдельный BCHKV_PG_RUNTIME_PASSWORD (от 12 символов) в .env'
                )
            if password == pg_bridge._envfile().get('BCHKV_PG_PASSWORD'):
                raise RuntimeError('Пароли владельца и bchkv_runtime должны различаться')
            for name in FILES:
                with pg.cursor() as cur:
                    cur.execute((SQL_DIR / name).read_text(encoding='utf-8'), prepare=False)
                print('Установлен:', name)
            with pg.cursor() as cur:
                cur.execute(
                    sql.SQL('ALTER ROLE bchkv_runtime LOGIN PASSWORD {}').format(
                        sql.Literal(password)
                    )
                )
                cur.execute('SELECT current_database()')
                db_name = cur.fetchone()[0]
                cur.execute(
                    sql.SQL('GRANT CONNECT ON DATABASE {} TO bchkv_runtime').format(
                        sql.Identifier(db_name)
                    )
                )
        check_schema(pg)
    for role in ('viewer', 'steward', 'admin'):
        with pg_bridge.runtime_connection(role) as runtime:
            with runtime.cursor() as cur:
                cur.execute("""SELECT current_user,
                    has_table_privilege('governance.integration_run', 'INSERT'),
                    has_function_privilege('governance.pr_finish_run(bigint)', 'EXECUTE'),
                    has_table_privilege('governance.quality_run', 'DELETE'),
                    has_schema_privilege('governance', 'CREATE')""")
                actual, writable, can_finish, can_delete, can_create = cur.fetchone()
                if (
                    actual != pg_bridge.SQL_ROLES[role]
                    or writable != (role != 'viewer')
                    or can_finish != (role != 'viewer')
                    or can_delete
                    or can_create
                ):
                    raise RuntimeError('SQL-права не соответствуют роли ' + role)
        print('PASS: PostgreSQL role', actual)
    if args.acceptance:
        with pg_bridge.runtime_connection('admin', autocommit=True) as pg:
            with pg.cursor() as cur:
                cur.execute(
                    (SQL_DIR / '04_acceptance_postgresql.sql').read_text(encoding='utf-8'),
                    prepare=False,
                )
        print('PASS: приёмочный сценарий PostgreSQL выполнен с ROLLBACK')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # Не печатаем строку подключения и сообщения драйвера с реквизитами.
        if isinstance(exc, RuntimeError):
            print('ERROR:', str(exc), file=sys.stderr)
        else:
            print('ERROR:', type(exc).__name__, file=sys.stderr)
        sys.exit(1)
