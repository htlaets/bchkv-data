"""Передача завершённых проверок из SQLite в PostgreSQL.

Повторная отправка использует идентификатор экземпляра и локального запуска.
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent


def _envfile():
    result = {}
    for path in (BASE.parent / '.env', BASE / '.env'):
        if not path.is_file():
            continue
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            result[key.strip()] = value.strip().strip('"').strip("'")
    result.update(os.environ)
    return result


def configured():
    e = _envfile()
    return bool(
        e.get('BCHKV_PG_RUNTIME_DSN')
        or e.get('BCHKV_PG_DSN')
        or (
            e.get('BCHKV_PG_PASSWORD')
            and e['BCHKV_PG_PASSWORD'] != 'REPLACE_WITH_RANDOM_LONG_PASSWORD'
        )
        or (
            e.get('BCHKV_PG_RUNTIME_PASSWORD')
            and e['BCHKV_PG_RUNTIME_PASSWORD'] != 'REPLACE_WITH_ANOTHER_RANDOM_LONG_PASSWORD'
        )
    )


def pg_connection():
    """Читаем параметры подключения из окружения и локального .env."""
    try:
        import psycopg
    except ImportError as exc:
        raise RuntimeError('Не установлен psycopg: pip install psycopg[binary]') from exc
    e = _envfile()
    dsn = e.get('BCHKV_PG_DSN')
    if dsn:
        return psycopg.connect(dsn, connect_timeout=5, options='-c statement_timeout=45000')
    password = e.get('BCHKV_PG_PASSWORD')
    if not password or password == 'REPLACE_WITH_RANDOM_LONG_PASSWORD':
        raise RuntimeError('Задайте BCHKV_PG_PASSWORD в файле .env или BCHKV_PG_DSN')
    return psycopg.connect(
        host=e.get('BCHKV_PG_HOST', '127.0.0.1'),
        port=int(e.get('BCHKV_PG_PORT', '55432')),
        dbname=e.get('BCHKV_PG_DATABASE', 'bchkv'),
        user=e.get('BCHKV_PG_USER', 'bchkv'),
        password=password,
        connect_timeout=5,
        options='-c statement_timeout=45000',
    )


# Только серверный контекст определяет SQL-роль; фоновые задания имеют права steward.
SQL_ROLES = {
    'viewer': 'bchkv_pg_viewer',
    'steward': 'bchkv_pg_steward',
    'admin': 'bchkv_pg_admin',
    'scheduler': 'bchkv_pg_steward',
    'background_worker': 'bchkv_pg_steward',
}


@contextmanager
def runtime_connection(role, *, autocommit=False):
    import psycopg
    from psycopg import sql

    e = _envfile()
    sql_role = SQL_ROLES[role]
    password = e.get('BCHKV_PG_RUNTIME_PASSWORD')
    dsn = e.get('BCHKV_PG_RUNTIME_DSN')
    options = dict(connect_timeout=5, options='-c statement_timeout=45000')
    if dsn:
        connection = psycopg.connect(dsn, **options)
    else:
        if not password or password == 'REPLACE_WITH_ANOTHER_RANDOM_LONG_PASSWORD':
            raise RuntimeError(
                'Задайте BCHKV_PG_RUNTIME_PASSWORD и выполните setup_postgresql.py --install'
            )
        if e.get('BCHKV_PG_DSN'):
            connection = psycopg.connect(
                e['BCHKV_PG_DSN'], user='bchkv_runtime', password=password, **options
            )
        else:
            connection = psycopg.connect(
                host=e.get('BCHKV_PG_HOST', '127.0.0.1'),
                port=int(e.get('BCHKV_PG_PORT', '55432')),
                dbname=e.get('BCHKV_PG_DATABASE', 'bchkv'),
                user='bchkv_runtime',
                password=password,
                **options,
            )
    with connection as pg:
        pg.autocommit = autocommit
        with pg.cursor() as cur:
            cur.execute(
                'SELECT session_user, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls, rolinherit FROM pg_roles WHERE rolname=session_user'
            )
            identity = cur.fetchone()
            if identity[0] != 'bchkv_runtime' or any(identity[1:]):
                raise RuntimeError('Приложение должно подключаться как ограниченный bchkv_runtime')
            # Соединение создаётся на одну операцию, поэтому роль не попадёт в другой запрос.
            cur.execute(sql.SQL('SET ROLE {}').format(sql.Identifier(sql_role)))
        yield pg


def init_sqlite(c):
    c.executescript("""
CREATE TABLE IF NOT EXISTS pg_bridge_instance (
 id INTEGER PRIMARY KEY CHECK(id=1), instance_uuid TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS pg_sync_status (
 run_id INTEGER PRIMARY KEY REFERENCES quality_run(id) ON DELETE CASCADE,
 state TEXT NOT NULL CHECK(state IN ('PENDING','SYNCED','FAILED')),
 pg_run_id INTEGER, pg_score REAL, pg_incidents INTEGER,
 detail TEXT NOT NULL DEFAULT '', last_attempt TEXT);
CREATE INDEX IF NOT EXISTS idx_pg_sync_state ON pg_sync_status(state,run_id);
""")
    if not c.execute('SELECT 1 FROM pg_bridge_instance WHERE id=1').fetchone():
        c.execute(
            'INSERT INTO pg_bridge_instance(id,instance_uuid) VALUES (1,?)', (uuid.uuid4().hex,)
        )


def enqueue(c, run_id):
    c.execute(
        """INSERT INTO pg_sync_status(run_id,state)
                 VALUES(?,'PENDING') ON CONFLICT(run_id) DO NOTHING""",
        (run_id,),
    )


def _snapshot(c, run_id):
    """Собирает локальный снимок завершённого запуска для передачи или сверки."""
    run = c.execute('SELECT * FROM quality_run WHERE id=?', (run_id,)).fetchone()
    if run is None or run['status'] == 'RUNNING':
        raise ValueError('Для PostgreSQL доступен только завершённый запуск')
    asset = c.execute(
        """SELECT a.*,s.id AS local_source_id,s.name AS source_name,
                  s.system_type FROM data_asset a JOIN data_source s ON s.id=a.source_id
                  WHERE a.id=?""",
        (run['asset_id'],),
    ).fetchone()
    dataset = c.execute(
        'SELECT * FROM imported_dataset WHERE asset_id=?', (run['asset_id'],)
    ).fetchone()
    rules = c.execute(
        """SELECT rr.*,q.asset_id,q.name,q.rule_type,q.field_name,
              q.threshold,q.params_json FROM rule_result rr
              JOIN quality_rule q ON q.id=rr.rule_id WHERE rr.run_id=? ORDER BY rr.rule_id""",
        (run_id,),
    ).fetchall()
    if not rules:
        raise ValueError('Нет результатов правил')
    # Передаём все сохранённые примеры. Ограничение количества действует только при первичной проверке.
    violations = c.execute(
        """SELECT rule_id,row_number,field_name,value_preview,reason
                   FROM quality_violation WHERE run_id=? ORDER BY id""",
        (run_id,),
    ).fetchall()
    return {
        'instance': c.execute('SELECT instance_uuid FROM pg_bridge_instance WHERE id=1').fetchone()[
            0
        ],
        'run': dict(run),
        'asset': dict(asset),
        'dataset': dict(dataset) if dataset else None,
        'rules': [dict(x) for x in rules],
        'violations': [dict(x) for x in violations],
        'incident_rules': [
            row[0] for row in c.execute('SELECT rule_id FROM incident WHERE run_id=?', (run_id,))
        ],
    }


def _compare_results(cur, snapshot, pg_run_id):
    """Сверка истории: агрегаты, каждое правило и все сохранённые примеры."""
    run = snapshot['run']
    prefix = 'b' + snapshot['instance'][:12] + 'r'
    cur.execute(
        """SELECT run_status, overall_score, examined_rows, violation_events,
        affected_cells, affected_rows, quality_score, coverage_ratio, field_metrics_json,
        governance.fn_run_score(run_id), finished_at IS NOT NULL
        FROM governance.quality_run WHERE run_id=%s""",
        (pg_run_id,),
    )
    actual = cur.fetchone()
    if actual is None:
        raise ValueError('Связанный запуск PostgreSQL отсутствует')

    def number(value):
        return round(float(value), 6) if value is not None else None

    metrics = (
        'overall_score',
        'examined_rows',
        'violation_events',
        'affected_cells',
        'affected_rows',
        'quality_score',
        'coverage_ratio',
    )
    aggregate_ok = (
        actual[0] == run['status']
        and actual[10]
        and all(number(actual[i + 1]) == number(run[key]) for i, key in enumerate(metrics))
        and actual[8] == json.loads(run['field_metrics_json'] or '{}')
        and number(actual[9]) == number(run['overall_score'])
    )
    cur.execute(
        """SELECT q.rule_code, rr.checked_rows, rr.failed_rows, rr.passed_ratio, rr.is_passed
        FROM governance.rule_result rr JOIN governance.quality_rule q ON q.rule_id=rr.rule_id
        WHERE rr.run_id=%s ORDER BY q.rule_code""",
        (pg_run_id,),
    )
    pg_rules = sorted(
        (code, checked, failed, number(ratio), bool(passed))
        for code, checked, failed, ratio, passed in cur.fetchall()
    )
    local_rules = sorted(
        (
            prefix + str(rr['rule_id']),
            rr['checked_rows'],
            rr['failed_rows'],
            number(rr['passed_ratio']),
            bool(rr['passed']),
        )
        for rr in snapshot['rules']
    )
    cur.execute(
        """SELECT q.rule_code FROM governance.quality_incident i
        JOIN governance.quality_rule q ON q.rule_id=i.rule_id WHERE i.run_id=%s""",
        (pg_run_id,),
    )
    pg_incidents = sorted(row[0] for row in cur.fetchall())
    local_incidents = sorted(prefix + str(rule_id) for rule_id in snapshot['incident_rules'])
    cur.execute(
        """SELECT q.rule_code, v.row_number, v.column_name, v.value_preview, v.error_reason
        FROM governance.quality_violation v JOIN governance.quality_rule q ON q.rule_id=v.rule_id
        WHERE v.run_id=%s""",
        (pg_run_id,),
    )
    pg_examples = sorted(cur.fetchall())
    local_examples = sorted(
        (
            prefix + str(v['rule_id']),
            v['row_number'],
            v['field_name'],
            str(v['value_preview'])[:180],
            v['reason'],
        )
        for v in snapshot['violations']
    )
    return {
        'aggregates_match': aggregate_ok,
        'rules_match': pg_rules == local_rules,
        'incidents_match': pg_incidents == local_incidents,
        'examples_match': pg_examples == local_examples,
        'pg_status': actual[0],
        'pg_score': number(actual[9]),
        'rules_local': len(local_rules),
        'rules_pg': len(pg_rules),
        'incidents_local': len(local_incidents),
        'incidents_pg': len(pg_incidents),
        'examples_local': len(local_examples),
        'examples_pg': len(pg_examples),
    }


def _require_matching_copy(cur, snapshot, pg_run_id):
    comparison = _compare_results(cur, snapshot, pg_run_id)
    if not all(
        comparison[key]
        for key in ('aggregates_match', 'rules_match', 'incidents_match', 'examples_match')
    ):
        raise ValueError('Копия PostgreSQL не совпадает с локальным запуском')


def report(local_connection_factory, run_id, role):
    with local_connection_factory() as c:
        snapshot = _snapshot(c, run_id)
    with runtime_connection(role) as pg:
        with pg.cursor() as cur:
            cur.execute("""SELECT current_user, session_user,
                has_table_privilege('governance.integration_run', 'INSERT'),
                has_function_privilege('governance.pr_finish_run(bigint)', 'EXECUTE')""")
            effective_role, login, can_insert, can_finish = cur.fetchone()
            cur.execute(
                """SELECT pg_run_id, executed_as FROM governance.integration_run
                WHERE instance_uuid=%s AND local_run_id=%s""",
                (snapshot['instance'], run_id),
            )
            mapping = cur.fetchone()
            if mapping is None:
                raise ValueError('Запуск ещё не передан в PostgreSQL')
            result = _compare_results(cur, snapshot, mapping[0])
            return {
                **result,
                'pg_run_id': mapping[0],
                'executed_as': mapping[1],
                'sql_role': effective_role,
                'sql_login': login,
                'can_insert': can_insert,
                'can_finish': can_finish,
                'consistent': all(
                    result[k]
                    for k in (
                        'aggregates_match',
                        'rules_match',
                        'incidents_match',
                        'examples_match',
                    )
                ),
            }


def _mirror(snapshot):
    """Передаёт снимок в одной транзакции; существующую копию сверяет вместо повторной вставки."""
    from psycopg.types.json import Jsonb

    s = snapshot
    a = s['asset']
    r = s['run']
    inst = s['instance']
    with runtime_connection(s.get('role', 'steward')) as pg:
        with pg.cursor() as cur:
            # Если подтверждение потерялось после COMMIT, возвращаем уже созданный запуск.
            cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', (f'{inst}:{r["id"]}',))
            cur.execute(
                """SELECT b.pg_run_id,qr.overall_score,
                       (SELECT count(*) FROM governance.quality_incident qi WHERE qi.run_id=b.pg_run_id), b.executed_as
                       FROM governance.integration_run b
                       JOIN governance.quality_run qr ON qr.run_id=b.pg_run_id
                       WHERE b.instance_uuid=%s AND b.local_run_id=%s""",
                (inst, r['id']),
            )
            old = cur.fetchone()
            if old:
                # Даже старую копию нельзя считать полной без сверки.
                _require_matching_copy(cur, s, old[0])
                return {
                    'pg_run_id': old[0],
                    'pg_score': float(old[1]),
                    'pg_incidents': old[2],
                    'idempotent': True,
                    'executed_as': old[3],
                }
            source_code = f'bridge_{inst[:16]}_{a["local_source_id"]}'
            cur.execute(
                """INSERT INTO governance.data_source(source_code,source_name,system_type)
                VALUES(%s,%s,%s) ON CONFLICT(source_code) DO UPDATE SET
                source_name=EXCLUDED.source_name RETURNING source_id""",
                (source_code, str(a['source_name'])[:160], str(a['system_type'])[:30]),
            )
            sid = cur.fetchone()[0]
            qualified = f'bridge.{inst[:16]}.asset_{a["id"]}'
            cur.execute(
                """INSERT INTO governance.data_asset(source_id,qualified_name,data_layer,owner_name,description)
                VALUES(%s,%s,%s,%s,%s) ON CONFLICT(qualified_name) DO UPDATE SET
                description=EXCLUDED.description,owner_name=EXCLUDED.owner_name,
                is_active=true RETURNING asset_id""",
                (sid, qualified, a['layer'], str(a['owner'])[:120], str(a['description'])),
            )
            aid = cur.fetchone()[0]
            d = s['dataset']
            if d:
                headers = json.loads(d['columns_json'])
                profile = json.loads(d['profile_json'])
                profile_by_name = (
                    {item['name']: item for item in profile}
                    if isinstance(profile, list)
                    else profile
                )
                cur.execute(
                    """INSERT INTO governance.imported_dataset
                   (asset_id,original_filename,storage_key,file_format,sheet_name,
                    row_count,column_names,column_profile,sha256)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT(asset_id) DO UPDATE SET column_profile=EXCLUDED.column_profile,
                   row_count=EXCLUDED.row_count""",
                    (
                        aid,
                        str(d['original_name'])[:220],
                        f'{inst[:32]}_{a["id"]}',
                        str(d['file_format']).upper(),
                        str(d['sheet_name'])[:100],
                        d['row_count'],
                        Jsonb(headers),
                        Jsonb(profile),
                        d['sha256'],
                    ),
                )
                for name in headers:
                    if len(name) > 128:
                        raise ValueError('Имя столбца длиннее 128 символов: ' + name[:60])
                    cur.execute(
                        """INSERT INTO governance.asset_column(asset_id,column_name,data_type)
                      VALUES(%s,%s,%s) ON CONFLICT(asset_id,column_name) DO NOTHING""",
                        (aid, name, str(profile_by_name.get(name, {}).get('type', 'TEXT'))[:80]),
                    )
            rule_ids = {}
            for rr in s['rules']:
                rule_code = f'b{inst[:12]}r{rr["rule_id"]}'
                cur.execute(
                    """INSERT INTO governance.quality_rule
                  (asset_id,rule_code,rule_name,rule_type,column_name,min_pass_ratio,
                   is_enabled,rule_params)
                  VALUES(%s,%s,%s,%s,%s,%s,true,%s)
                  ON CONFLICT(rule_code) DO UPDATE SET
                   rule_name=EXCLUDED.rule_name,rule_type=EXCLUDED.rule_type,
                   column_name=EXCLUDED.column_name,min_pass_ratio=EXCLUDED.min_pass_ratio,
                   is_enabled=true,rule_params=EXCLUDED.rule_params RETURNING rule_id""",
                    (
                        aid,
                        rule_code,
                        str(rr['name'])[:180],
                        rr['rule_type'],
                        rr['field_name'],
                        rr['threshold'],
                        Jsonb(json.loads(rr['params_json'] or '{}')),
                    ),
                )
                rule_ids[rr['rule_id']] = cur.fetchone()[0]
            cur.execute(
                """INSERT INTO governance.quality_run
                (asset_id,started_at,examined_rows,violation_events,affected_cells,
                 affected_rows,field_metrics_json,quality_score,coverage_ratio)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING run_id""",
                (
                    aid,
                    r['started_at'],
                    r['examined_rows'],
                    r['violation_events'],
                    r['affected_cells'],
                    r['affected_rows'],
                    Jsonb(json.loads(r['field_metrics_json'] or '{}')),
                    r['quality_score'],
                    r['coverage_ratio'],
                ),
            )
            pg_run_id = cur.fetchone()[0]
            for rr in s['rules']:
                # PostgreSQL пересчитывает долю прохождения и регистрирует инцидент триггером.
                cur.execute(
                    """INSERT INTO governance.rule_result
                  (run_id,rule_id,checked_rows,failed_rows,passed_ratio,is_passed)
                  VALUES(%s,%s,%s,%s,0,true)""",
                    (pg_run_id, rule_ids[rr['rule_id']], rr['checked_rows'], rr['failed_rows']),
                )
            if s['violations']:
                cur.executemany(
                    """INSERT INTO governance.quality_violation
                    (run_id,rule_id,row_number,column_name,value_preview,error_reason)
                    VALUES(%s,%s,%s,%s,%s,%s)""",
                    [
                        (
                            pg_run_id,
                            rule_ids[v['rule_id']],
                            v['row_number'],
                            v['field_name'],
                            str(v['value_preview'])[:180],
                            v['reason'],
                        )
                        for v in s['violations']
                    ],
                )
            # Завершение запуска выполняется хранимой процедурой.
            cur.execute('CALL governance.pr_finish_run(%s)', (pg_run_id,))
            cur.execute(
                """SELECT qr.overall_score,qr.run_status,
                (SELECT count(*) FROM governance.quality_incident qi WHERE qi.run_id=qr.run_id)
                FROM governance.quality_run qr WHERE qr.run_id=%s""",
                (pg_run_id,),
            )
            score, status, incidents = cur.fetchone()
            if status != r['status']:
                raise ValueError('Итоговый статус PostgreSQL не совпадает с SQLite')
            if (
                r.get('overall_score') is not None
                and abs(float(score) - r['overall_score']) > 0.0000011
            ):
                raise ValueError('Средний балл правил PostgreSQL не совпадает с SQLite')
            if all('passed' in rr for rr in s['rules']) and incidents != sum(
                not rr['passed'] for rr in s['rules']
            ):
                raise ValueError('Число инцидентов PostgreSQL не совпадает с результатами SQLite')
            # До COMMIT проверяем весь результат, а не только общий балл.
            _require_matching_copy(cur, s, pg_run_id)
            cur.execute(
                """INSERT INTO governance.integration_run
                 (instance_uuid,local_run_id,pg_run_id,executed_as)
                 VALUES(%s,%s,%s,current_user)""",
                (inst, r['id'], pg_run_id),
            )
            return {
                'pg_run_id': pg_run_id,
                'pg_score': float(score),
                'pg_incidents': incidents,
                'idempotent': False,
                'executed_as': SQL_ROLES[s.get('role', 'steward')],
                'sql_called': 'CALL governance.pr_finish_run(...)',
            }


def sync_run(local_connection_factory, run_id, role='steward'):
    """Синхронизируем завершённый запуск без изменения локального результата."""
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    with local_connection_factory() as c:
        try:
            snap = _snapshot(c, run_id)
            snap['role'] = role
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        enqueue(c, run_id)
    try:
        answer = _mirror(snap)
    except Exception as exc:
        # Текст ошибки драйвера может содержать параметры соединения.
        message = {
            'type': type(exc).__name__,
            'sqlstate': getattr(exc, 'sqlstate', None),
            'message': str(exc)[:200]
            if isinstance(exc, ValueError)
            else 'Проверьте доступность PostgreSQL и схему governance',
        }
        with local_connection_factory() as c:
            c.execute(
                """UPDATE pg_sync_status SET state='FAILED',detail=?,last_attempt=?
                         WHERE run_id=? AND state <> 'SYNCED' """,
                (json.dumps(message, ensure_ascii=False), now, run_id),
            )
        code = getattr(exc, 'sqlstate', None)
        detail = f'{type(exc).__name__}, SQLSTATE {code}' if code else type(exc).__name__
        raise RuntimeError(f'Синхронизация не выполнена ({detail})') from exc
    with local_connection_factory() as c:
        c.execute(
            """UPDATE pg_sync_status SET state='SYNCED',pg_run_id=?,pg_score=?,
                   pg_incidents=?,detail='',last_attempt=? WHERE run_id=?""",
            (answer['pg_run_id'], answer['pg_score'], answer['pg_incidents'], now, run_id),
        )
    return answer


def status(c):
    data = [
        dict(row)
        for row in c.execute("""SELECT q.id AS run_id,q.asset_id,q.status AS run_status,
                  s.state,s.pg_run_id,s.pg_score,s.pg_incidents,s.last_attempt,s.detail
             FROM pg_sync_status s JOIN quality_run q ON q.id=s.run_id
             ORDER BY s.run_id DESC LIMIT 20""")
    ]
    return {
        'configured': configured(),
        'runs': data,
        'sql_procedure': 'governance.pr_finish_run',
        'notes': 'SQLite — основной контур, PostgreSQL — транзакционная копия завершённых проверок.',
    }
