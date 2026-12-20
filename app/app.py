"""BCHKV_DATA — локальная система управления качеством и происхождением данных.

CSV/XLSX/JSON/JSONL/Parquet/SQLite хранятся локально; API защищён серверными сессиями.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Thread

import pg_bridge
import security
from data_engine import (
    MAX_FILE_BYTES,
    DatasetError,
    build_profile,
    check_row,
    check_value,
    pass_ratio,
    read_dataset,
    suggest_rules,
    utc_today,
    validate_params,
)
from extend_engine import recommend, transform, write_csv
from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE = Path(__file__).resolve().parent
DB = Path(os.environ.get('DATAQ_DB', str(BASE / 'demo.sqlite3')))
UPLOAD_DIR = Path(os.environ.get('DATAQ_UPLOAD_DIR', str(BASE / 'uploads')))
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(application):
    init_db()
    with conn() as c:
        c.execute(
            """UPDATE background_job
               SET status='FAILED', error='Прервано перезапуском процесса', finished_at=?
               WHERE status IN ('QUEUED','RUNNING')""",
            (now_iso(),),
        )
    _start_scheduler()
    try:
        yield
    finally:
        _stop_scheduler()


app = FastAPI(title='BCHKV_DATA · Data Quality & Lineage', version='6.4', lifespan=lifespan)
app.mount('/static', StaticFiles(directory=BASE / 'static'), name='static')


class RulePayload(BaseModel):
    asset_id: int
    name: str = Field(min_length=3, max_length=100)
    rule_type: str
    field_name: str = Field(min_length=1, max_length=120)
    threshold: float = Field(ge=0, le=1, multiple_of=0.000001, default=0.98)
    params: dict = Field(default_factory=dict)


class EdgePayload(BaseModel):
    parent_asset_id: int
    child_asset_id: int
    transformation: str = Field(min_length=3, max_length=180)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class DatabaseConnection(sqlite3.Connection):
    # Обычный контекстный менеджер sqlite3 завершает транзакцию, но не закрывает БД.
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def conn():
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=30, factory=DatabaseConnection)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    c.create_function('dq_pass_ratio', 2, pass_ratio, deterministic=True)
    c.create_function(
        'dq_casefold', 1, lambda value: str(value or '').casefold(), deterministic=True
    )
    return c


def file_sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def dataset_path(record):
    if record['is_demo']:
        return BASE / 'demo_orders.csv'
    return UPLOAD_DIR / Path(record['stored_filename']).name


def init_db(reset=False):
    if reset and DB.exists():
        DB.unlink()
    with conn() as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.executescript((BASE / 'schema_sqlite.sql').read_text(encoding='utf-8'))
        # SQLite не умеет удалять CHECK: переносим правила в таблицу с новым
        # списком типов без сброса существующих запусков и инцидентов.
        old_sql = c.execute("SELECT sql FROM sqlite_master WHERE name='quality_rule'").fetchone()[0]
        if 'FIELD_COMPARE' not in old_sql:
            cols = {x['name'] for x in c.execute('PRAGMA table_info(quality_rule)')}
            params_expression = 'params_json' if 'params_json' in cols else "'{}'"
            c.execute('PRAGMA foreign_keys=OFF')
            try:
                c.executescript(
                    """BEGIN;
CREATE TABLE quality_rule_v2 (
 id INTEGER PRIMARY KEY,
 asset_id INTEGER NOT NULL REFERENCES data_asset(id),
 name TEXT NOT NULL,
 rule_type TEXT NOT NULL CHECK(rule_type IN
 ('NOT_NULL','NON_NEGATIVE','UNIQUE','FRESHNESS','NUMERIC','DATE_VALID','RANGE','ALLOWED_VALUES','FIELD_COMPARE','MAPPING')),
 field_name TEXT NOT NULL,
 threshold REAL NOT NULL CHECK(threshold>=0 AND threshold<=1),
 enabled INTEGER NOT NULL DEFAULT 1,
 params_json TEXT NOT NULL DEFAULT '{}'
);
"""
                    + f"""INSERT INTO quality_rule_v2
 SELECT id,asset_id,name,rule_type,field_name,threshold,enabled,{params_expression} FROM quality_rule;
DROP TABLE quality_rule;
ALTER TABLE quality_rule_v2 RENAME TO quality_rule;
CREATE INDEX idx_rule_asset ON quality_rule(asset_id);
COMMIT;"""
                )
            except Exception:
                if c.in_transaction:
                    c.rollback()
                raise
            finally:
                c.execute('PRAGMA foreign_keys=ON')
            if c.execute('PRAGMA foreign_key_check').fetchall():
                raise RuntimeError('При миграции не удалось сохранить внешние ключи')
        # Дополнительные показатели старым запускам не приписываем: NULL = ещё не вычислены.
        columns = {x['name'] for x in c.execute('PRAGMA table_info(quality_run)')}
        for name, typ in (
            ('violation_events', 'INTEGER'),
            ('affected_cells', 'INTEGER'),
            ('affected_rows', 'INTEGER'),
            ('field_metrics_json', 'TEXT'),
            ('quality_score', 'REAL'),
            ('coverage_ratio', 'REAL'),
        ):
            if name not in columns:
                c.execute(f'ALTER TABLE quality_run ADD COLUMN {name} {typ}')
        c.executescript("""
CREATE TABLE IF NOT EXISTS imported_dataset (
 id INTEGER PRIMARY KEY,
 asset_id INTEGER NOT NULL UNIQUE REFERENCES data_asset(id),
 original_name TEXT NOT NULL,
 stored_filename TEXT NOT NULL,
 file_format TEXT NOT NULL CHECK(file_format IN ('csv','xlsx','json','jsonl','ndjson','parquet','sqlite','db')),
 sheet_name TEXT NOT NULL DEFAULT '',
 row_count INTEGER NOT NULL,
 columns_json TEXT NOT NULL,
 profile_json TEXT NOT NULL,
 sha256 TEXT NOT NULL,
 uploaded_at TEXT NOT NULL,
 file_size INTEGER NOT NULL DEFAULT 0,
 is_demo INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS quality_violation (
 id INTEGER PRIMARY KEY,
 run_id INTEGER NOT NULL REFERENCES quality_run(id),
 rule_id INTEGER NOT NULL REFERENCES quality_rule(id),
 row_number INTEGER NOT NULL,
 field_name TEXT NOT NULL,
 value_preview TEXT NOT NULL,
 reason TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_violation_run ON quality_violation(run_id,rule_id);
""")
        # Расширяем список форматов без удаления ранее импортированных наборов.
        imported_ddl = c.execute(
            "SELECT sql FROM sqlite_master WHERE name='imported_dataset'"
        ).fetchone()[0]
        if "'jsonl'" not in imported_ddl:
            c.commit()
            c.execute('PRAGMA foreign_keys=OFF')
            try:
                c.executescript("""BEGIN;
CREATE TABLE imported_dataset_new (
 id INTEGER PRIMARY KEY,
 asset_id INTEGER NOT NULL UNIQUE REFERENCES data_asset(id),
 original_name TEXT NOT NULL,stored_filename TEXT NOT NULL,
 file_format TEXT NOT NULL CHECK(file_format IN ('csv','xlsx','json','jsonl','ndjson','parquet','sqlite','db')),
 sheet_name TEXT NOT NULL DEFAULT '',row_count INTEGER NOT NULL,
 columns_json TEXT NOT NULL,profile_json TEXT NOT NULL,sha256 TEXT NOT NULL,
 uploaded_at TEXT NOT NULL,file_size INTEGER NOT NULL DEFAULT 0,is_demo INTEGER NOT NULL DEFAULT 0
);
INSERT INTO imported_dataset_new SELECT * FROM imported_dataset;
DROP TABLE imported_dataset;
ALTER TABLE imported_dataset_new RENAME TO imported_dataset;
COMMIT;""")
            except Exception:
                if c.in_transaction:
                    c.rollback()
                raise
            finally:
                c.execute('PRAGMA foreign_keys=ON')
            if c.execute('PRAGMA foreign_key_check').fetchall():
                raise RuntimeError('Ошибка внешних ключей после миграции наборов')
        c.executescript("""
CREATE TABLE IF NOT EXISTS dataset_transform (
 id INTEGER PRIMARY KEY, parent_asset_id INTEGER NOT NULL REFERENCES data_asset(id),
 output_asset_id INTEGER NOT NULL UNIQUE REFERENCES data_asset(id),
 steps_json TEXT NOT NULL, operation_log_json TEXT NOT NULL,
 source_rows INTEGER NOT NULL, result_rows INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS column_lineage (
 id INTEGER PRIMARY KEY, source_asset_id INTEGER NOT NULL REFERENCES data_asset(id),
 source_field TEXT NOT NULL, target_asset_id INTEGER NOT NULL REFERENCES data_asset(id),
 target_field TEXT NOT NULL, description TEXT NOT NULL,
 UNIQUE(source_asset_id,source_field,target_asset_id,target_field));
CREATE TABLE IF NOT EXISTS run_schedule (
 id INTEGER PRIMARY KEY,asset_id INTEGER NOT NULL REFERENCES data_asset(id),
 interval_minutes INTEGER NOT NULL CHECK(interval_minutes BETWEEN 1 AND 10080),
 enabled INTEGER NOT NULL DEFAULT 1, last_run_at TEXT, next_run_at TEXT NOT NULL,
 created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS background_job (
 id INTEGER PRIMARY KEY,asset_id INTEGER NOT NULL REFERENCES data_asset(id),
 status TEXT NOT NULL, created_at TEXT NOT NULL,started_at TEXT,finished_at TEXT,
 run_id INTEGER REFERENCES quality_run(id), error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS notification (
 id INTEGER PRIMARY KEY, asset_id INTEGER NOT NULL REFERENCES data_asset(id),
 run_id INTEGER REFERENCES quality_run(id),level TEXT NOT NULL,
 message TEXT NOT NULL, created_at TEXT NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_schedule_next ON run_schedule(enabled,next_run_at);
CREATE INDEX IF NOT EXISTS idx_col_lineage_target ON column_lineage(target_asset_id);
""")

        rule_cols = {x['name'] for x in c.execute('PRAGMA table_info(quality_rule)')}
        if 'supersedes_rule_id' not in rule_cols:
            c.execute(
                'ALTER TABLE quality_rule ADD COLUMN supersedes_rule_id INTEGER REFERENCES quality_rule(id)'
            )
        c.executescript((BASE / 'sqlite_integrity.sql').read_text(encoding='utf-8'))
        security.initialize(c)
        pg_bridge.init_sqlite(c)

        if not c.execute('SELECT 1 FROM data_source LIMIT 1').fetchone():
            c.execute(
                'INSERT INTO data_source(id,code,name,system_type) VALUES (1,?,?,?)',
                ('crm', 'CRM (демонстрационная)', 'CSV'),
            )
            c.execute(
                'INSERT INTO data_source(id,code,name,system_type) VALUES (2,?,?,?)',
                ('dwh', 'Корпоративное хранилище', 'PostgreSQL'),
            )
            c.executemany(
                """INSERT INTO data_asset(id,source_id,qualified_name,layer,owner,description,is_active)
                             VALUES (?,?,?,?,?,?,1)""",
                [
                    (1, 1, 'raw.crm_orders', 'RAW', 'Data Engineer', 'Исходные заказы CRM'),
                    (2, 2, 'stg.crm_orders', 'STAGING', 'Data Steward', 'Очищенные заказы'),
                    (3, 2, 'mart.sales_kpi', 'MART', 'BI Analyst', 'Агрегаты для аналитики продаж'),
                ],
            )
            c.executemany(
                """INSERT INTO quality_rule(id,asset_id,name,rule_type,field_name,threshold,enabled)
                             VALUES (?,?,?,?,?,?,1)""",
                [
                    (1, 1, 'Заполненность customer_id', 'NOT_NULL', 'customer_id', 0.98),
                    (2, 1, 'Сумма заказа неотрицательна', 'NON_NEGATIVE', 'amount', 0.98),
                    (3, 1, 'Уникальность order_id', 'UNIQUE', 'order_id', 0.99),
                    (4, 1, 'Свежесть created_at (30 дней)', 'FRESHNESS', 'created_at', 0.95),
                ],
            )
            c.executemany(
                """INSERT INTO lineage_edge(id,parent_asset_id,child_asset_id,transformation,created_at)
                             VALUES (?,?,?,?,?)""",
                [
                    (1, 1, 2, 'Очистка и нормализация', now_iso()),
                    (2, 2, 3, 'Агрегация по датам', now_iso()),
                ],
            )
        # Миграция: старый demo_orders.csv теперь отображается как настоящий набор.
        if (
            c.execute('SELECT 1 FROM data_asset WHERE id=1').fetchone()
            and not c.execute('SELECT 1 FROM imported_dataset WHERE asset_id=1').fetchone()
        ):
            demo_file = BASE / 'demo_orders.csv'
            if demo_file.exists():
                headers, rows, info = read_dataset(demo_file, '.csv')
                c.execute(
                    """INSERT INTO imported_dataset
                    (asset_id,original_name,stored_filename,file_format,sheet_name,row_count,
                     columns_json,profile_json,sha256,uploaded_at,file_size,is_demo)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,1)""",
                    (
                        1,
                        'demo_orders.csv',
                        'demo_orders.csv',
                        'csv',
                        '',
                        len(rows),
                        json.dumps(headers, ensure_ascii=False),
                        json.dumps(build_profile(headers, rows), ensure_ascii=False),
                        file_sha256(demo_file),
                        now_iso(),
                        demo_file.stat().st_size,
                    ),
                )


def audit(c, role, action, obj, objid):
    c.execute(
        'INSERT INTO audit_event(actor_role,action,object_type,object_id,created_at) VALUES (?,?,?,?,?)',
        (role, action, obj, objid, now_iso()),
    )


def require(role, allowed):
    if role not in allowed:
        raise HTTPException(403, 'Недостаточно прав для вашей учётной записи')


# Роль берём из серверной сессии, а не из заголовка браузера.


@app.middleware('http')
async def auth_guard(request: Request, call_next):
    path = request.url.path
    if not path.startswith('/api/') or path in (
        '/api/auth/me',
        '/api/auth/login',
        '/api/auth/setup',
        '/api/auth/logout',
    ):
        return await call_next(request)
    with conn() as c:
        principal = security.read_session(c, request.cookies.get(security.COOKIE_NAME))
    if principal is None:
        return JSONResponse({'detail': 'Требуется вход в BCHKV_DATA'}, status_code=401)
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        if not secrets.compare_digest(
            principal['csrf_token'], request.headers.get('X-CSRF-Token', '')
        ):
            return JSONResponse({'detail': 'Ошибка CSRF: повторите вход'}, status_code=403)
    request.state.principal = dict(principal)
    return await call_next(request)


def current_role(request: Request) -> str:
    principal = getattr(request.state, 'principal', None)
    if principal is None:
        raise HTTPException(401, 'Требуется вход в BCHKV_DATA')
    return principal['role']


class Credentials(BaseModel):
    username: str = Field(min_length=3, max_length=48)
    password: str = Field(min_length=12, max_length=256)


class NewUser(Credentials):
    role: str


@app.get('/api/auth/me')
def auth_me(request: Request):
    with conn() as c:
        is_setup = security.user_count(c) == 0
        principal = security.read_session(c, request.cookies.get(security.COOKIE_NAME))
        if principal:
            return {
                'authenticated': True,
                'setup_required': False,
                'username': principal['username'],
                'role': principal['role'],
                'csrf_token': principal['csrf_token'],
            }
        return {'authenticated': False, 'setup_required': is_setup}


@app.post('/api/auth/setup', status_code=201)
def auth_setup(request: Request, credentials: Credentials, response: Response):
    if request.client and request.client.host not in ('127.0.0.1', '::1', 'testclient'):
        raise HTTPException(403, 'Первичная настройка допускается только с локального компьютера')
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        if security.user_count(c):
            raise HTTPException(409, 'Администратор уже создан')
        uid = security.create_user(c, credentials.username, credentials.password, 'admin')
        token, csrf = security.create_session(c, uid)
        audit(c, 'admin', 'BOOTSTRAP_ADMIN', 'auth_user', uid)
    response.set_cookie(
        security.COOKIE_NAME,
        token,
        httponly=True,
        samesite='strict',
        secure=os.environ.get('BCHKV_SECURE_COOKIE') == '1',
        max_age=43200,
        path='/',
    )
    return {
        'authenticated': True,
        'username': credentials.username,
        'role': 'admin',
        'csrf_token': csrf,
    }


@app.post('/api/auth/login')
def auth_login(credentials: Credentials, response: Response):
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        user = security.authenticate(c, credentials.username, credentials.password)
        token, csrf = security.create_session(c, user['id'])
        audit(c, user['role'], 'LOGIN', 'auth_user', user['id'])
    response.set_cookie(
        security.COOKIE_NAME,
        token,
        httponly=True,
        samesite='strict',
        secure=os.environ.get('BCHKV_SECURE_COOKIE') == '1',
        max_age=43200,
        path='/',
    )
    return {
        'authenticated': True,
        'username': user['username'],
        'role': user['role'],
        'csrf_token': csrf,
    }


@app.post('/api/auth/logout')
def auth_logout(request: Request, response: Response):
    with conn() as c:
        principal = security.read_session(c, request.cookies.get(security.COOKIE_NAME))
        if principal and not secrets.compare_digest(
            principal['csrf_token'], request.headers.get('X-CSRF-Token', '')
        ):
            raise HTTPException(403, 'Ошибка CSRF')
        security.revoke_session(c, request.cookies.get(security.COOKIE_NAME))
    response.delete_cookie(security.COOKIE_NAME, path='/')
    return {'ok': True}


@app.get('/api/auth/users')
def auth_users(role: str = Depends(current_role)):
    require(role, ('admin',))
    with conn() as c:
        return {
            'users': [
                dict(x)
                for x in c.execute(
                    'SELECT id,username,role,is_active,created_at FROM auth_user ORDER BY id'
                )
            ]
        }


@app.post('/api/auth/users', status_code=201)
def auth_add_user(user: NewUser, role: str = Depends(current_role)):
    require(role, ('admin',))
    with conn() as c:
        uid = security.create_user(c, user.username, user.password, user.role)
        audit(c, 'admin', 'CREATE_USER', 'auth_user', uid)
    return {'id': uid, 'username': user.username, 'role': user.role}


@app.patch('/api/auth/users/{user_id}')
def auth_set_user(user_id: int, active: bool, role: str = Depends(current_role)):
    require(role, ('admin',))
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('SELECT role,is_active FROM auth_user WHERE id=?', (user_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Пользователь не найден')
        if (
            not active
            and row['role'] == 'admin'
            and c.execute(
                "SELECT count(*) FROM auth_user WHERE role='admin' AND is_active=1"
            ).fetchone()[0]
            <= 1
        ):
            raise HTTPException(409, 'Нельзя отключить последнего администратора')
        c.execute('UPDATE auth_user SET is_active=? WHERE id=?', (int(active), user_id))
        if not active:
            c.execute('DELETE FROM auth_session WHERE user_id=?', (user_id,))
        audit(c, 'admin', 'CHANGE_USER_STATE', 'auth_user', user_id)
    return {'ok': True}


def dataset_record(c, asset_id):
    r = c.execute('SELECT * FROM imported_dataset WHERE asset_id=?', (asset_id,)).fetchone()
    if not r:
        raise HTTPException(400, 'Для этого актива нет загруженного набора данных.')
    return r


def require_active_dataset(c, asset_id):
    state = c.execute('SELECT is_active FROM data_asset WHERE id=?', (asset_id,)).fetchone()
    if state is None:
        raise HTTPException(404, 'Набор не зарегистрирован')
    if not state['is_active']:
        raise HTTPException(409, 'Набор архивирован; новые проверки и изменения запрещены')


def load_asset(c, asset_id):
    """Загружает зарегистрированный набор и проверяет контрольную сумму файла."""
    meta = dataset_record(c, asset_id)
    path = dataset_path(meta)
    if not path.is_file():
        raise HTTPException(404, 'Файл датасета не найден. Проверьте папку uploads.')
    if (meta['file_size'] and path.stat().st_size != meta['file_size']) or file_sha256(
        path
    ) != meta['sha256']:
        raise HTTPException(409, 'Файл изменился после загрузки. Импортируйте новую версию.')
    try:
        headers, rows, info = read_dataset(
            path, '.' + meta['file_format'], meta['sheet_name'] or None
        )
    except DatasetError as ex:
        raise HTTPException(400, str(ex)) from ex
    if file_sha256(path) != meta['sha256']:
        raise HTTPException(409, 'Файл изменился после загрузки. Импортируйте новую версию.')
    return meta, headers, rows, info


def execute_run(asset_id: int, role='steward'):
    """Проверяет активные правила, сохраняет локальный результат и при необходимости передаёт его в PostgreSQL."""
    with conn() as c:
        # Блокируем изменения правил до сохранения результатов текущего запуска.
        c.execute('BEGIN IMMEDIATE')
        require_active_dataset(c, asset_id)
        meta, headers, rows, _ = load_asset(c, asset_id)
        rules = c.execute(
            'SELECT * FROM quality_rule WHERE asset_id=? AND enabled=1 ORDER BY id', (asset_id,)
        ).fetchall()
        if not rules:
            raise HTTPException(400, 'Нет активных правил. Создайте или включите проверку.')
        timestamp = now_iso()
        reference_date = utc_today()
        run_id = c.execute(
            """INSERT INTO quality_run(asset_id,started_at,status,examined_rows)
                              VALUES (?,?,?,?)""",
            (asset_id, timestamp, 'RUNNING', len(rows)),
        ).lastrowid
        # По одной отметке на ячейку и строку: повторные нарушения не завышают итог.
        width = len(headers)
        field_index = {name: j for j, name in enumerate(headers)}
        checked_fields = set()
        cell_seen = bytearray(len(rows) * width)
        row_seen = bytearray(len(rows))
        cell_total = row_total = events_total = 0
        field_counts = {name: {'cells': 0, 'violations': 0} for name in headers}
        for rule in rules:
            key, kind = rule['field_name'], rule['rule_type']
            if key not in headers:
                raise HTTPException(
                    400, f'Столбец правила «{rule["name"]}» отсутствует в датасете.'
                )
            params = json.loads(rule['params_json'] or '{}')
            if kind in ('FIELD_COMPARE', 'MAPPING') and params.get('other_field') not in headers:
                raise HTTPException(400, 'Сравниваемый столбец отсутствует в датасете.')
            checked_fields.add(key)
            failures, seen = 0, set()
            col = field_index[key]
            for i, row in enumerate(rows):
                reason = (
                    check_row(kind, row, key, params)
                    if kind in ('FIELD_COMPARE', 'MAPPING')
                    else check_value(kind, row[key], seen, params, today=reference_date)
                )
                if reason:
                    failures += 1
                    events_total += 1
                    field_counts[key]['violations'] += 1
                    cell_pos = i * width + col
                    if not cell_seen[cell_pos]:
                        cell_seen[cell_pos] = 1
                        cell_total += 1
                        field_counts[key]['cells'] += 1
                    if not row_seen[i]:
                        row_seen[i] = 1
                        row_total += 1
                    # Храним первые 3000 по каждому правилу, общий итог не ограничен.
                    if failures <= 3000:
                        c.execute(
                            """INSERT INTO quality_violation
                            (run_id,rule_id,row_number,field_name,value_preview,reason)
                            VALUES (?,?,?,?,?,?)""",
                            (run_id, rule['id'], i + 2, key, row[key][:180], reason),
                        )
            ratio = c.execute('SELECT dq_pass_ratio(?, ?)', (len(rows), failures)).fetchone()[0]
            passed = int(ratio >= rule['threshold'])
            c.execute(
                """INSERT INTO rule_result
                (run_id,rule_id,checked_rows,failed_rows,passed_ratio,passed)
                VALUES (?,?,?,?,?,?)""",
                (run_id, rule['id'], len(rows), failures, ratio, passed),
            )
            # Инцидент формируется реальным SQL-триггером trg_result_incident_insert.
        # Доли уже округлены до 6 знаков. Среднее округляем так же, как numeric в PostgreSQL.
        units, rule_count = c.execute(
            """SELECT SUM(CAST(round(passed_ratio * 1000000) AS INTEGER)),
            COUNT(*) FROM rule_result WHERE run_id=?""",
            (run_id,),
        ).fetchone()
        score = ((2 * units + rule_count) // (2 * rule_count)) / 1000000
        bad = c.execute(
            'SELECT count(*) FROM rule_result WHERE run_id=? AND passed=0', (run_id,)
        ).fetchone()[0]
        # Балл качества относится только к столбцам с активными правилами.
        denominator = len(rows) * len(checked_fields)
        coverage = len(checked_fields) / len(headers) if headers else 0
        cell_score = (1 - cell_total / denominator) if denominator else None
        c.execute(
            """UPDATE quality_run SET status=?,finished_at=?,overall_score=?,
            violation_events=?,affected_cells=?,affected_rows=?,field_metrics_json=?,
            quality_score=?,coverage_ratio=? WHERE id=?""",
            (
                'FAILED' if bad else 'SUCCESS',
                now_iso(),
                round(score, 6),
                events_total,
                cell_total,
                row_total,
                json.dumps(field_counts, ensure_ascii=False),
                round(cell_score, 6) if cell_score is not None else None,
                round(coverage, 6),
                run_id,
            ),
        )
        if bad:
            c.execute(
                """INSERT INTO notification(asset_id,run_id,level,message,created_at)
                         VALUES (?,?,?,?,?)""",
                (
                    asset_id,
                    run_id,
                    'WARNING',
                    f'Проверка RUN-{run_id}: не выполнено правил — {bad}',
                    now_iso(),
                ),
            )
        audit(c, role, 'RUN_QUALITY', 'quality_run', run_id)
        pg_bridge.enqueue(c, run_id)
    # Локальная транзакция уже завершена. Сбой передачи не отменяет проверку.
    if pg_bridge.configured():
        try:
            pg_bridge.sync_run(conn, run_id, role)
        except RuntimeError:
            pass
    return run_id


@app.get('/', response_class=HTMLResponse)
def home():
    return (BASE / 'index.html').read_text(encoding='utf-8')


def dataset_view(record):
    item = dict(record)
    item['columns'] = json.loads(item.pop('columns_json'))
    item['profile'] = json.loads(item.pop('profile_json'))
    item.pop('stored_filename', None)
    item.pop('sha256', None)
    return item


@app.get('/api/catalog')
def catalog(
    search: str = Query('', max_length=220),
    limit: int = Query(200, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    # instr ищет буквальную подстроку, включая символы % и _, без SQL-шаблонов.
    term = search.strip().casefold()
    condition = """a.is_active=1 AND instr(dq_casefold(
        d.original_name || ' ' || a.qualified_name || ' ' || a.owner || ' ' ||
        a.layer || ' ' || a.id), ?) > 0"""
    with conn() as c:
        total = c.execute(
            'SELECT COUNT(*) FROM imported_dataset d JOIN data_asset a ON a.id=d.asset_id WHERE '
            + condition,
            (term,),
        ).fetchone()[0]
        records = c.execute(
            'SELECT d.* FROM imported_dataset d JOIN data_asset a ON a.id=d.asset_id WHERE '
            + condition
            + ' ORDER BY d.id DESC LIMIT ? OFFSET ?',
            (term, limit, offset),
        ).fetchall()
        entries = []
        for record in records:
            asset = c.execute(
                'SELECT * FROM data_asset WHERE id=?', (record['asset_id'],)
            ).fetchone()
            entries.append({'dataset': dataset_view(record), 'asset': dict(asset)})
    return {'total': total, 'offset': offset, 'limit': limit, 'entries': entries}


@app.get('/api/state')
def state():
    with conn() as c:
        tables = [
            'data_asset',
            'quality_rule',
            'quality_run',
            'rule_result',
            'lineage_edge',
            'incident',
            'audit_event',
        ]
        limits = {'quality_rule': 1500, 'rule_result': 12000, 'quality_run': 200}
        d = {
            t: [
                dict(x)
                for x in c.execute(
                    f'SELECT * FROM {t} ORDER BY id DESC LIMIT ?', (limits.get(t, 400),)
                ).fetchall()
            ]
            for t in tables
        }
        d['datasets'] = []
        for x in c.execute(
            """SELECT d.* FROM imported_dataset d JOIN data_asset a ON a.id=d.asset_id WHERE a.is_active=1 ORDER BY d.id DESC LIMIT 200"""
        ):
            d['datasets'].append(dataset_view(x))
        d['rows_count'] = sum(x['row_count'] for x in d['datasets'])
        for t in (
            'dataset_transform',
            'column_lineage',
            'run_schedule',
            'notification',
            'background_job',
        ):
            d[t] = [
                dict(r) for r in c.execute('SELECT * FROM ' + t + ' ORDER BY id DESC LIMIT 500')
            ]
        return d


@app.post('/api/datasets', status_code=201)
def upload_dataset(
    file: UploadFile = File(...), sheet_name: str = Form(''), role: str = Depends(current_role)
):
    require(role, ('admin', 'steward'))
    filename = Path((file.filename or '').replace('\\', '/')).name
    ext = Path(filename).suffix.lower()
    if ext not in ('.csv', '.xlsx', '.json', '.jsonl', '.ndjson', '.parquet', '.sqlite', '.db'):
        raise HTTPException(
            400, 'Форматы: CSV, XLSX, JSON, JSONL, Parquet, SQLite. XLS сохраните как XLSX.'
        )
    if not filename or len(filename) > 220 or any(ord(ch) < 32 for ch in filename):
        raise HTTPException(400, 'Недопустимое имя файла.')
    if len(sheet_name) > 100:
        raise HTTPException(400, 'Слишком длинное название листа.')
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    key = uuid.uuid4().hex
    target = UPLOAD_DIR / (key + ext)
    try:
        with target.open('wb') as out:
            total = 0
            while chunk := file.file.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_FILE_BYTES:
                    raise DatasetError('Файл больше 100 МБ. Используйте сокращённую выборку.')
                out.write(chunk)
        if total == 0:
            raise DatasetError('Загруженный файл пуст.')
        headers, rows, info = read_dataset(target, ext, sheet_name.strip() or None)
        profile = build_profile(headers, rows)
        suggestions = suggest_rules(profile)
        source_code = 'import_' + key[:16]
        qualified = 'raw.upload_' + key[:12]
        with conn() as c:
            source_id = c.execute(
                """INSERT INTO data_source(code,name,system_type) VALUES (?,?,?)""",
                (source_code, filename, ext[1:].upper()),
            ).lastrowid
            asset_id = c.execute(
                """INSERT INTO data_asset
                  (source_id,qualified_name,layer,owner,description,is_active)
                  VALUES (?,?,'RAW','Data Steward',?,1)""",
                (source_id, qualified, 'Импортирован: ' + filename),
            ).lastrowid
            c.execute(
                """INSERT INTO imported_dataset
                (asset_id,original_name,stored_filename,file_format,sheet_name,row_count,
                 columns_json,profile_json,sha256,uploaded_at,file_size,is_demo)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,0)""",
                (
                    asset_id,
                    filename,
                    target.name,
                    ext[1:],
                    info.get('sheet', ''),
                    len(rows),
                    json.dumps(headers, ensure_ascii=False),
                    json.dumps(profile, ensure_ascii=False),
                    file_sha256(target),
                    now_iso(),
                    total,
                ),
            )
            for rule in suggestions:
                c.execute(
                    """INSERT INTO quality_rule
                     (asset_id,name,rule_type,field_name,threshold,enabled,params_json)
                     VALUES (?,?,?,?,?,1,?)""",
                    (
                        asset_id,
                        rule['name'][:100],
                        rule['rule_type'],
                        rule['field_name'],
                        rule['threshold'],
                        json.dumps(rule['params'], ensure_ascii=False),
                    ),
                )
            audit(c, role, 'UPLOAD_DATASET', 'data_asset', asset_id)
        return {
            'asset_id': asset_id,
            'name': filename,
            'rows': len(rows),
            'columns': len(headers),
            'suggested_rules': len(suggestions),
            'sheet': info.get('sheet', ''),
        }
    except (DatasetError, UnicodeError) as ex:
        target.unlink(missing_ok=True)
        raise HTTPException(400, str(ex)) from ex
    except Exception:
        target.unlink(missing_ok=True)
        raise
    finally:
        file.file.close()


@app.get('/api/datasets/{asset_id}/preview')
def preview(asset_id: int, limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0)):
    with conn() as c:
        meta, headers, rows, info = load_asset(c, asset_id)
        return {
            'name': meta['original_name'],
            'columns': headers,
            'rows': [
                {'row_number': i + 2, 'values': rows[i]}
                for i in range(offset, min(offset + limit, len(rows)))
            ],
            'total_rows': len(rows),
            'profile': json.loads(meta['profile_json']),
            'offset': offset,
            'sheet': info.get('sheet', ''),
        }


@app.get('/api/impact/{asset_id}')
def impact(asset_id: int):
    with conn() as c:
        if not c.execute('SELECT 1 FROM data_asset WHERE id=?', (asset_id,)).fetchone():
            raise HTTPException(404, 'Актив не найден')
        rows = c.execute(
            """WITH RECURSIVE downstream(id) AS (
            SELECT child_asset_id FROM lineage_edge WHERE parent_asset_id=?
            UNION
            SELECT l.child_asset_id FROM lineage_edge l JOIN downstream d ON l.parent_asset_id=d.id
        ) SELECT a.id,a.qualified_name,a.layer FROM data_asset a
          JOIN downstream d ON d.id=a.id ORDER BY a.layer,a.id""",
            (asset_id,),
        ).fetchall()
        return {'asset_id': asset_id, 'downstream': [dict(x) for x in rows]}


@app.post('/api/run/{asset_id}')
def run(asset_id: int, role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    return {'run_id': execute_run(asset_id, role)}


@app.get('/api/runs/{run_id}/violations')
def violations(
    run_id: int,
    rule_id: int | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    with conn() as c:
        if not c.execute('SELECT 1 FROM quality_run WHERE id=?', (run_id,)).fetchone():
            raise HTTPException(404, 'Запуск не найден')
        cond = 'WHERE run_id=?' + (' AND rule_id=?' if rule_id is not None else '')
        args = (run_id, rule_id) if rule_id is not None else (run_id,)
        count = c.execute('SELECT count(*) FROM quality_violation ' + cond, args).fetchone()[0]
        rows = c.execute(
            'SELECT * FROM quality_violation ' + cond + ' ORDER BY row_number,id LIMIT ? OFFSET ?',
            (*args, limit, offset),
        ).fetchall()
        return {
            'run_id': run_id,
            'stored_total': count,
            'limit': limit,
            'offset': offset,
            'rows': [dict(x) for x in rows],
            'note': 'Сохраняются первые 3000 нарушений на правило; счётчики учитывают все строки.',
        }


@app.get('/api/runs/{run_id}/violations.csv')
def violations_csv(run_id: int):
    import csv
    import io

    with conn() as c:
        if not c.execute('SELECT 1 FROM quality_run WHERE id=?', (run_id,)).fetchone():
            raise HTTPException(404, 'Запуск не найден')
        rows = c.execute(
            """SELECT v.row_number,r.name as rule,v.field_name,v.value_preview,v.reason
             FROM quality_violation v JOIN quality_rule r ON r.id=v.rule_id
             WHERE v.run_id=? ORDER BY v.row_number,v.id""",
            (run_id,),
        ).fetchall()
        output = io.StringIO()
        writer = csv.writer(output, delimiter=';')
        writer.writerow(['row_number', 'rule', 'field', 'value', 'reason'])
        for r in rows:
            # Защита от формульных инъекций при открытии CSV в Excel.
            values = [str(v) for v in r]
            safe = [
                "'" + v if v and v.lstrip().startswith(('=', '+', '-', '@', '\t', '\r')) else v
                for v in values
            ]
            writer.writerow(safe)
        return StreamingResponse(
            iter([b'\xef\xbb\xbf' + output.getvalue().encode('utf-8')]),
            media_type='text/csv; charset=utf-8',
            headers={'Content-Disposition': f'attachment; filename="violations_run_{run_id}.csv"'},
        )


@app.post('/api/rules')
def create_rule(payload: RulePayload, role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    try:
        params = validate_params(payload.rule_type, payload.params)
    except DatasetError as ex:
        raise HTTPException(400, str(ex)) from ex
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        dataset = dataset_record(c, payload.asset_id)
        require_active_dataset(c, payload.asset_id)
        cols = json.loads(dataset['columns_json'])
        if payload.field_name not in cols:
            raise HTTPException(400, 'Столбец отсутствует в выбранном датасете.')
        if payload.rule_type in ('FIELD_COMPARE', 'MAPPING') and params['other_field'] not in cols:
            raise HTTPException(400, 'Сравниваемый столбец отсутствует в датасете.')
        rule_id = c.execute(
            """INSERT INTO quality_rule
            (asset_id,name,rule_type,field_name,threshold,enabled,params_json)
            VALUES (?,?,?,?,?,1,?)""",
            (
                payload.asset_id,
                payload.name,
                payload.rule_type,
                payload.field_name,
                payload.threshold,
                json.dumps(params, ensure_ascii=False),
            ),
        ).lastrowid
        audit(c, role, 'CREATE_RULE', 'quality_rule', rule_id)
    return {'id': rule_id}


@app.patch('/api/rules/{rule_id}')
def update_rule(rule_id: int, enabled: bool, role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('SELECT asset_id FROM quality_rule WHERE id=?', (rule_id,)).fetchone()
        if row is None:
            raise HTTPException(404, 'Правило не найдено')
        if enabled:
            require_active_dataset(c, row['asset_id'])
            if c.execute(
                'SELECT 1 FROM quality_rule WHERE supersedes_rule_id=?', (rule_id,)
            ).fetchone():
                raise HTTPException(409, 'У правила есть новая версия. Включите актуальную версию.')
        cur = c.execute('UPDATE quality_rule SET enabled=? WHERE id=?', (int(enabled), rule_id))
        if not cur.rowcount:
            raise HTTPException(404, 'Правило не найдено')
        # Триггер фиксирует изменение флага, а здесь сохраняем роль инициатора.
        audit(c, role, 'TOGGLE_RULE', 'quality_rule', rule_id)
    return {'ok': True}


@app.put('/api/rules/{rule_id}')
def edit_rule(rule_id: int, payload: RulePayload, role: str = Depends(current_role)):
    """Создаёт новую версию правила, чтобы результаты предыдущих запусков оставались воспроизводимыми."""
    require(role, ('admin', 'steward'))
    try:
        params = validate_params(payload.rule_type, payload.params)
    except DatasetError as ex:
        raise HTTPException(400, str(ex)) from ex
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        old = c.execute('SELECT * FROM quality_rule WHERE id=?', (rule_id,)).fetchone()
        if not old:
            raise HTTPException(404, 'Правило не найдено')
        if payload.asset_id != old['asset_id']:
            raise HTTPException(409, 'Перенос правила в другой датасет запрещён')
        require_active_dataset(c, payload.asset_id)
        ds = dataset_record(c, payload.asset_id)
        columns = json.loads(ds['columns_json'])
        if payload.field_name not in columns:
            raise HTTPException(400, 'Проверяемый столбец не найден')
        if (
            payload.rule_type in ('FIELD_COMPARE', 'MAPPING')
            and params.get('other_field') not in columns
        ):
            raise HTTPException(400, 'Связанный столбец не найден')
        used = c.execute('SELECT count(*) FROM rule_result WHERE rule_id=?', (rule_id,)).fetchone()[
            0
        ]
        values = (
            payload.name,
            payload.rule_type,
            payload.field_name,
            payload.threshold,
            json.dumps(params, ensure_ascii=False),
        )
        if c.execute(
            'SELECT 1 FROM quality_rule WHERE supersedes_rule_id=?', (rule_id,)
        ).fetchone():
            raise HTTPException(409, 'Редактировать можно только актуальную версию правила.')
        if used:
            # Старые результаты должны ссылаться на прежнее условие проверки.
            c.execute('UPDATE quality_rule SET enabled=0 WHERE id=?', (rule_id,))
            new_id = c.execute(
                """INSERT INTO quality_rule
                (asset_id,name,rule_type,field_name,threshold,enabled,params_json,supersedes_rule_id)
                VALUES (?,?,?,?,?,1,?,?)""",
                (payload.asset_id, *values, rule_id),
            ).lastrowid
            audit(c, role, 'VERSION_RULE', 'quality_rule', new_id)
            return {'ok': True, 'id': new_id, 'previous_rule_id': rule_id, 'version_created': True}
        c.execute(
            """UPDATE quality_rule SET name=?,rule_type=?,field_name=?,threshold=?,params_json=?
                     WHERE id=?""",
            (*values, rule_id),
        )
        audit(c, role, 'UPDATE_RULE', 'quality_rule', rule_id)
        return {'ok': True, 'id': rule_id, 'version_created': False}


@app.post('/api/lineage')
def create_edge(payload: EdgePayload, role: str = Depends(current_role)):
    require(role, ('admin',))
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        require_active_dataset(c, payload.parent_asset_id)
        require_active_dataset(c, payload.child_asset_id)
        try:
            rowid = c.execute(
                """INSERT INTO lineage_edge
                (parent_asset_id,child_asset_id,transformation,created_at)
                VALUES (?,?,?,?)""",
                (
                    payload.parent_asset_id,
                    payload.child_asset_id,
                    payload.transformation,
                    now_iso(),
                ),
            ).lastrowid
        except sqlite3.IntegrityError as ex:
            raise HTTPException(400, 'Нарушены ограничения связи (цикл, дубль или ключ)') from ex
        audit(c, role, 'CREATE_LINEAGE', 'lineage_edge', rowid)
    return {'id': rowid}


@app.post('/api/incidents/{incident_id}/close')
def close_incident(incident_id: int, role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    with conn() as c:
        cur = c.execute(
            "UPDATE incident SET status='CLOSED',closed_at=? WHERE id=? AND status='OPEN'",
            (now_iso(), incident_id),
        )
        if not cur.rowcount:
            raise HTTPException(404, 'Открытый инцидент не найден')
        # Триггер сохраняет смену статуса, приложение — роль инициатора.
        audit(c, role, 'CLOSE_INCIDENT', 'incident', incident_id)
    return {'ok': True}


# Очистка, история проверок и происхождение данных


class TransformPayload(BaseModel):
    steps: list[dict] = Field(min_length=1, max_length=12)
    name: str = Field(default='', max_length=140)


class SchedulePayload(BaseModel):
    asset_id: int
    interval_minutes: int = Field(ge=1, le=10080)


@app.get('/api/datasets/{asset_id}/recommendations')
def recommendations_api(asset_id: int):
    with conn() as c:
        meta = dataset_record(c, asset_id)
        profile = json.loads(meta['profile_json'])
        suggestions = recommend(profile)
        latest = c.execute(
            'SELECT id FROM quality_run WHERE asset_id=? ORDER BY id DESC LIMIT 1', (asset_id,)
        ).fetchone()
        if latest:
            rules = c.execute(
                """SELECT q.field_name,q.rule_type,rr.failed_rows
                 FROM rule_result rr JOIN quality_rule q ON q.id=rr.rule_id
                 WHERE rr.run_id=? AND rr.failed_rows>0""",
                (latest['id'],),
            ).fetchall()
            for rule in rules:
                if rule['rule_type'] in ('NUMERIC', 'NON_NEGATIVE', 'RANGE'):
                    suggestions.append(
                        {
                            'field': rule['field_name'],
                            'issue': 'Нарушения числовых правил',
                            'count': rule['failed_rows'],
                            'operation': 'replace_invalid_number',
                            'params': {},
                            'warning': 'Замена нечисловых значений пропусками не исправляет выход за диапазон.',
                        }
                    )
        return {
            'asset_id': asset_id,
            'recommendations': suggestions,
            'automatic_apply': False,
            'disclaimer': 'Рекомендации эвристические, требуют подтверждения владельцем данных.',
        }


@app.post('/api/datasets/{asset_id}/transform/preview')
def preview_transform(asset_id: int, payload: TransformPayload, role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    with conn() as c:
        meta, headers, rows, _ = load_asset(c, asset_id)
        try:
            result_headers, result_rows, changes, mapping = transform(headers, rows, payload.steps)
        except DatasetError as ex:
            raise HTTPException(400, str(ex)) from ex
        return {
            'source_rows': len(rows),
            'result_rows': len(result_rows),
            'fields': result_headers,
            'changes': changes,
            'preview': [{'row_number': i + 2, 'values': r} for i, r in enumerate(result_rows[:10])],
            'source_quality_run': (lambda run: dict(run) if run else None)(
                c.execute(
                    'SELECT id,quality_score,coverage_ratio FROM quality_run WHERE asset_id=? ORDER BY id DESC LIMIT 1',
                    (asset_id,),
                ).fetchone()
            ),
        }


@app.post('/api/datasets/{asset_id}/transform', status_code=201)
def transform_dataset(asset_id: int, payload: TransformPayload, role: str = Depends(current_role)):
    """Создаёт производный набор и регистрирует его происхождение, не изменяя исходный файл."""
    require(role, ('admin', 'steward'))
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        require_active_dataset(c, asset_id)
        original, headers, rows, _ = load_asset(c, asset_id)
        try:
            result_headers, result_rows, changes, mapping = transform(headers, rows, payload.steps)
        except DatasetError as ex:
            raise HTTPException(400, str(ex)) from ex
        name = Path(
            (
                payload.name.strip() or ('cleaned_' + Path(original['original_name']).stem + '.csv')
            ).replace('\\', '/')
        ).name
        if not name or len(name) > 140 or any(ord(ch) < 32 for ch in name):
            raise HTTPException(400, 'Некорректное имя версии.')
        if not name.lower().endswith('.csv'):
            name += '.csv'
        target_name = uuid.uuid4().hex + '.csv'
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        target = UPLOAD_DIR / target_name
        try:
            write_csv(target, result_headers, result_rows)
            if target.stat().st_size > MAX_FILE_BYTES:
                raise HTTPException(400, 'Производный файл превышает лимит 100 МБ')
            profile = build_profile(result_headers, result_rows)
            code = 'derived_' + uuid.uuid4().hex[:16]
            source_id = c.execute(
                'INSERT INTO data_source(code,name,system_type) VALUES (?,?,?)',
                (code, 'Производный набор: ' + name, 'TRANSFORM'),
            ).lastrowid
            qualified = 'stg.transform_' + uuid.uuid4().hex[:12]
            new_id = c.execute(
                """INSERT INTO data_asset(source_id,qualified_name,layer,owner,description,is_active)
                              VALUES (?,?,'STAGING','Data Steward',?,1)""",
                (source_id, qualified, 'Преобразован из asset #' + str(asset_id)),
            ).lastrowid
            c.execute(
                """INSERT INTO imported_dataset(asset_id,original_name,stored_filename,file_format,
             sheet_name,row_count,columns_json,profile_json,sha256,uploaded_at,file_size,is_demo)
             VALUES (?,?,?,?,?,?,?,?,?,?,?,0)""",
                (
                    new_id,
                    name,
                    target_name,
                    'csv',
                    '',
                    len(result_rows),
                    json.dumps(result_headers, ensure_ascii=False),
                    json.dumps(profile, ensure_ascii=False),
                    file_sha256(target),
                    now_iso(),
                    target.stat().st_size,
                ),
            )
            for rule in suggest_rules(profile):
                c.execute(
                    """INSERT INTO quality_rule(asset_id,name,rule_type,field_name,threshold,enabled,params_json)
                  VALUES (?,?,?,?,?,1,?)""",
                    (
                        new_id,
                        rule['name'][:100],
                        rule['rule_type'],
                        rule['field_name'],
                        rule['threshold'],
                        json.dumps(rule['params'], ensure_ascii=False),
                    ),
                )
            description = 'Подтверждённые преобразования: ' + ', '.join(
                step['operation'] for step in payload.steps
            )
            c.execute(
                """INSERT INTO lineage_edge(parent_asset_id,child_asset_id,transformation,created_at)
                         VALUES (?,?,?,?)""",
                (asset_id, new_id, description[:180], now_iso()),
            )
            c.execute(
                """INSERT INTO dataset_transform(parent_asset_id,output_asset_id,steps_json,
                operation_log_json,source_rows,result_rows,created_at) VALUES (?,?,?,?,?,?,?)""",
                (
                    asset_id,
                    new_id,
                    json.dumps(payload.steps, ensure_ascii=False),
                    json.dumps(changes, ensure_ascii=False),
                    len(rows),
                    len(result_rows),
                    now_iso(),
                ),
            )
            for target_field, source_field in mapping.items():
                c.execute(
                    """INSERT INTO column_lineage(source_asset_id,source_field,target_asset_id,
                                target_field,description) VALUES (?,?,?,?,?)""",
                    (asset_id, source_field, new_id, target_field, description[:180]),
                )
            audit(c, role, 'TRANSFORM_DATASET', 'data_asset', new_id)
            c.commit()  # При ошибке фиксации удаляем созданный файл.
            return {
                'asset_id': new_id,
                'parent_asset_id': asset_id,
                'rows_before': len(rows),
                'rows_after': len(result_rows),
                'columns': result_headers,
                'changes': changes,
                'name': name,
                'lineage': 'recorded from executed transformations',
            }
        except Exception:
            target.unlink(missing_ok=True)
            raise


@app.get('/api/datasets/{asset_id}/download')
def dataset_download(asset_id: int):
    with conn() as c:
        meta = dataset_record(c, asset_id)
        file = dataset_path(meta)
        if not file.is_file():
            raise HTTPException(404, 'Файл не найден')
        return FileResponse(
            file, media_type='application/octet-stream', filename=meta['original_name']
        )


@app.get('/api/trends/{asset_id}')
def trends(asset_id: int):
    with conn() as c:
        if not c.execute('SELECT 1 FROM data_asset WHERE id=?', (asset_id,)).fetchone():
            raise HTTPException(404, 'Набор не найден')
        runs = c.execute(
            """SELECT id,started_at,examined_rows,overall_score,quality_score,
            coverage_ratio,affected_cells,affected_rows,violation_events,status
            FROM quality_run WHERE asset_id=? ORDER BY id""",
            (asset_id,),
        ).fetchall()
        versions = c.execute(
            """SELECT t.*,a.qualified_name FROM dataset_transform t
            JOIN data_asset a ON a.id=t.output_asset_id
            WHERE t.parent_asset_id=? OR t.output_asset_id=? ORDER BY t.id""",
            (asset_id, asset_id),
        ).fetchall()
        return {
            'asset_id': asset_id,
            'history': [dict(r) for r in runs],
            'transformations': [dict(r) for r in versions],
        }


@app.get('/api/impact/{asset_id}/details')
def impact_details(asset_id: int):
    with conn() as c:
        asset = c.execute(
            'SELECT id,qualified_name FROM data_asset WHERE id=?', (asset_id,)
        ).fetchone()
        if not asset:
            raise HTTPException(404, 'Актив не найден')
        nodes = c.execute(
            """WITH RECURSIVE downstream(id,depth) AS (
           SELECT child_asset_id,1 FROM lineage_edge WHERE parent_asset_id=?
           UNION SELECT l.child_asset_id,d.depth+1 FROM lineage_edge l
           JOIN downstream d ON l.parent_asset_id=d.id WHERE d.depth<100
           ) SELECT a.id,a.qualified_name,a.layer,MIN(d.depth) as depth
           FROM downstream d JOIN data_asset a ON a.id=d.id GROUP BY a.id
           ORDER BY depth,a.id""",
            (asset_id,),
        ).fetchall()
        columns = [
            dict(r)
            for r in c.execute(
                """SELECT source_field,target_asset_id,target_field,description
                            FROM column_lineage WHERE source_asset_id=?""",
                (asset_id,),
            )
        ]
        info = []
        for node in nodes:
            latest = c.execute(
                """SELECT id,status,quality_score,started_at
               FROM quality_run WHERE asset_id=? ORDER BY id DESC LIMIT 1""",
                (node['id'],),
            ).fetchone()
            info.append({**dict(node), 'latest_quality_run': dict(latest) if latest else None})
        return {
            'asset_id': asset_id,
            'downstream': info,
            'direct_column_lineage': columns,
            'scope': 'declared relationships and executed in-system transforms, not external ETL discovery',
        }


@app.post('/api/schedules', status_code=201)
def create_schedule(p: SchedulePayload, role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        dataset_record(c, p.asset_id)
        require_active_dataset(c, p.asset_id)
        next_time = (datetime.now(timezone.utc) + timedelta(minutes=p.interval_minutes)).isoformat(
            timespec='seconds'
        )
        id = c.execute(
            """INSERT INTO run_schedule(asset_id,interval_minutes,enabled,next_run_at,created_at)
            VALUES (?,?,1,?,?)""",
            (p.asset_id, p.interval_minutes, next_time, now_iso()),
        ).lastrowid
        audit(c, role, 'CREATE_SCHEDULE', 'run_schedule', id)
        return {'id': id, 'next_run_at': next_time}


@app.patch('/api/schedules/{schedule_id}')
def set_schedule(schedule_id: int, enabled: bool, role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('SELECT asset_id FROM run_schedule WHERE id=?', (schedule_id,)).fetchone()
        if row is None:
            raise HTTPException(404, 'Расписание не найдено')
        if enabled:
            require_active_dataset(c, row['asset_id'])
        result = c.execute(
            'UPDATE run_schedule SET enabled=? WHERE id=?', (int(enabled), schedule_id)
        )
        if not result.rowcount:
            raise HTTPException(404, 'Расписание не найдено')
        audit(c, role, 'UPDATE_SCHEDULE', 'run_schedule', schedule_id)
        return {'ok': True}


@app.patch('/api/notifications/{notification_id}')
def ack_notification(notification_id: int, role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    with conn() as c:
        cur = c.execute('UPDATE notification SET acknowledged=1 WHERE id=?', (notification_id,))
        if not cur.rowcount:
            raise HTTPException(404, 'Уведомление не найдено')
        audit(c, role, 'ACK_NOTIFICATION', 'notification', notification_id)
        return {'ok': True}


_scheduler_stop = Event()


def schedule_tick():
    # Выбираем и переносим срок очередных проверок в одной транзакции.
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        due = c.execute(
            """SELECT id,asset_id,interval_minutes FROM run_schedule
            WHERE enabled=1 AND next_run_at<=? ORDER BY id LIMIT 10""",
            (now_iso(),),
        ).fetchall()
        records = [dict(r) for r in due]
        for r in records:
            next_time = (
                datetime.now(timezone.utc) + timedelta(minutes=r['interval_minutes'])
            ).isoformat(timespec='seconds')
            c.execute(
                'UPDATE run_schedule SET next_run_at=?,last_run_at=? WHERE id=?',
                (next_time, now_iso(), r['id']),
            )
    for rec in records:
        try:
            execute_run(rec['asset_id'], role='scheduler')
        except Exception as ex:
            with conn() as c:
                c.execute(
                    """INSERT INTO notification(asset_id,run_id,level,message,created_at)
                      VALUES (?,NULL,'ERROR',?,?)""",
                    (rec['asset_id'], 'Ошибка плановой проверки: ' + str(ex)[:200], now_iso()),
                )
    return len(records)


def _schedule_loop():
    while not _scheduler_stop.wait(30):
        try:
            schedule_tick()
        except Exception:
            logger.exception('Ошибка планировщика проверок')


def _start_scheduler():
    _scheduler_stop.clear()
    global _scheduler_thread
    _scheduler_thread = Thread(target=_schedule_loop, daemon=True, name='bchkv_scheduler')
    _scheduler_thread.start()


def _stop_scheduler():
    _scheduler_stop.set()
    _scheduler_thread.join(timeout=5)


@app.post('/api/schedules/tick')
def manual_tick(role: str = Depends(current_role)):
    require(role, ('admin',))
    return {'executed': schedule_tick()}


# Фоновые проверки выполняются последовательно, чтобы не перегружать локальную БД.
_background_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bchkv_quality')


def _background_check(job_id: int, asset_id: int, role: str):
    with conn() as c:
        c.execute(
            'UPDATE background_job SET status=?,started_at=? WHERE id=?',
            ('RUNNING', now_iso(), job_id),
        )
    try:
        run_id = execute_run(asset_id, role=role)
        with conn() as c:
            c.execute(
                'UPDATE background_job SET status=?,run_id=?,finished_at=? WHERE id=?',
                ('FINISHED', run_id, now_iso(), job_id),
            )
    except Exception as ex:
        with conn() as c:
            c.execute(
                'UPDATE background_job SET status=?,error=?,finished_at=? WHERE id=?',
                ('FAILED', type(ex).__name__ + ': ' + str(ex)[:200], now_iso(), job_id),
            )


@app.post('/api/run-async/{asset_id}', status_code=202)
def run_async(asset_id: int, role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        dataset_record(c, asset_id)
        require_active_dataset(c, asset_id)
        if not c.execute(
            'SELECT 1 FROM quality_rule WHERE asset_id=? AND enabled=1', (asset_id,)
        ).fetchone():
            raise HTTPException(400, 'Нет активных правил')
        job_id = c.execute(
            'INSERT INTO background_job(asset_id,status,created_at) VALUES (?,?,?)',
            (asset_id, 'QUEUED', now_iso()),
        ).lastrowid
        audit(c, role, 'QUEUE_QUALITY', 'background_job', job_id)
    _background_executor.submit(_background_check, job_id, asset_id, role)
    return {'job_id': job_id, 'status': 'QUEUED'}


@app.get('/api/jobs/{job_id}')
def get_job(job_id: int):
    with conn() as c:
        row = c.execute('SELECT * FROM background_job WHERE id=?', (job_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'Задание не найдено')
        return dict(row)


# Импорт таблицы PostgreSQL: параметры подключения не сохраняются.


class PostgreSQLImportPayload(BaseModel):
    host: str = Field(min_length=1, max_length=180)
    port: int = Field(default=5432, ge=1, le=65535)
    database: str = Field(min_length=1, max_length=90)
    username: str = Field(min_length=1, max_length=90)
    password: str
    schema_name: str = Field(default='public', min_length=1, max_length=90)
    table_name: str = Field(min_length=1, max_length=90)


@app.post('/api/connect/postgresql', status_code=201)
def postgresql_import(payload: PostgreSQLImportPayload, role: str = Depends(current_role)):
    require(role, ('admin',))
    try:
        import psycopg
        from psycopg import sql
    except ImportError as e:
        raise HTTPException(503, 'Для коннектора PostgreSQL установите psycopg[binary].') from e
    # Имя схемы и таблицы передаём как SQL-идентификаторы.
    try:
        with psycopg.connect(
            host=payload.host,
            port=payload.port,
            dbname=payload.database,
            user=payload.username,
            password=payload.password,
            connect_timeout=5,
            options='-c statement_timeout=30000 -c default_transaction_read_only=on',
            autocommit=True,
        ) as pg:
            with pg.cursor() as cur:
                q = sql.SQL('SELECT * FROM {}.{} LIMIT %s').format(
                    sql.Identifier(payload.schema_name), sql.Identifier(payload.table_name)
                )
                cur.execute(q, (100001,))
                headers = [d.name for d in cur.description]
                raw = cur.fetchall()
        if len(raw) > 100000:
            raise HTTPException(400, 'Таблица слишком велика для импорта (>100000 строк).')
        from data_engine import check_bounds, normal_headers, validate_record

        headers = normal_headers(headers)
        check_bounds(len(raw), len(headers))
        rows = [
            dict(zip(headers, validate_record(row, len(headers), i)))
            for i, row in enumerate(raw, 2)
        ]
        if not rows:
            raise HTTPException(400, 'В таблице нет данных.')
        target_name = uuid.uuid4().hex + '.csv'
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        target = UPLOAD_DIR / target_name
        try:
            write_csv(target, headers, rows)
            if target.stat().st_size > MAX_FILE_BYTES:
                raise HTTPException(400, 'Импортированная таблица превышает лимит 100 МБ')
            name = payload.table_name + '.csv'
            with conn() as c:
                sid = c.execute(
                    'INSERT INTO data_source(code,name,system_type) VALUES (?,?,?)',
                    (
                        'pg_' + uuid.uuid4().hex[:16],
                        payload.host + '/' + payload.database,
                        'PostgreSQL',
                    ),
                ).lastrowid
                aid = c.execute(
                    """INSERT INTO data_asset(source_id,qualified_name,layer,owner,description)
                        VALUES (?,?,'RAW','Data Steward',?)""",
                    (
                        sid,
                        'raw.postgresql_' + uuid.uuid4().hex[:12],
                        payload.schema_name + '.' + payload.table_name,
                    ),
                ).lastrowid
                profile = build_profile(headers, rows)
                c.execute(
                    """INSERT INTO imported_dataset(asset_id,original_name,stored_filename,file_format,
                  sheet_name,row_count,columns_json,profile_json,sha256,uploaded_at,file_size,is_demo)
                  VALUES (?,?,?,'csv','',?,?,?,?,?,?,0)""",
                    (
                        aid,
                        name,
                        target_name,
                        len(rows),
                        json.dumps(headers, ensure_ascii=False),
                        json.dumps(profile, ensure_ascii=False),
                        file_sha256(target),
                        now_iso(),
                        target.stat().st_size,
                    ),
                )
                for r in suggest_rules(profile):
                    c.execute(
                        """INSERT INTO quality_rule(asset_id,name,rule_type,field_name,threshold,enabled,params_json)
                          VALUES (?,?,?,?,?,1,?)""",
                        (
                            aid,
                            r['name'][:100],
                            r['rule_type'],
                            r['field_name'],
                            r['threshold'],
                            json.dumps(r['params']),
                        ),
                    )
                audit(c, role, 'IMPORT_POSTGRESQL', 'data_asset', aid)
                return {'asset_id': aid, 'rows': len(rows), 'columns': len(headers)}
        except Exception:
            target.unlink(missing_ok=True)
            raise
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            400, 'Ошибка подключения или чтения PostgreSQL: ' + type(e).__name__
        ) from e


# --- SQL-инварианты и диагностика SQLite ---


@app.get('/api/database/diagnostics')
def database_diagnostics():
    with conn() as c:
        triggers = [
            dict(x)
            for x in c.execute(
                "SELECT name,tbl_name AS table_name FROM sqlite_master WHERE type='trigger' ORDER BY name"
            )
        ]
        fk = c.execute('PRAGMA foreign_key_check').fetchall()
        return {
            'engine': 'SQLite',
            'version': sqlite3.sqlite_version,
            'triggers': triggers,
            'trigger_count': len(triggers),
            'foreign_key_issues': len(fk),
            'integrity_check': c.execute('PRAGMA integrity_check').fetchone()[0],
            'notes': 'SQLite хранит оперативные метаданные. PostgreSQL принимает завершённые проверки.',
        }


@app.get('/api/database/sql-examples')
def database_sql_examples():
    """Примеры запросов к SQL-функции и представлениям SQLite."""
    queries = [
        ('Скалярная SQL-функция dq_pass_ratio', 'SELECT dq_pass_ratio(20,2) AS passed_ratio'),
        (
            'Представление последних запусков',
            'SELECT * FROM v_quality_dashboard ORDER BY asset_id LIMIT 6',
        ),
        (
            'Последние открытые инциденты',
            "SELECT id,severity,description FROM incident WHERE status='OPEN' ORDER BY id DESC LIMIT 5",
        ),
    ]
    result = []
    with conn() as c:
        for name, query in queries:
            rows = [dict(x) for x in c.execute(query).fetchall()]
            result.append({'name': name, 'sql': query, 'rows': rows})
    return {
        'engine': 'SQLite',
        'queries': result,
        'limitations': 'SQLite не содержит встроенных SQL-хранимых процедур; PL/pgSQL представлен в отдельном PostgreSQL-контуре.',
    }


@app.post('/api/database/postgresql/self-test')
def pg_acceptance_self_test(role: str = Depends(current_role)):
    require(role, ('admin',))
    if not pg_bridge.configured():
        raise HTTPException(
            503, 'Контур PostgreSQL не подключён. Заполните .env и выполните setup_postgresql.py.'
        )
    try:
        import psycopg  # noqa: F401 — проверка установленного драйвера
    except ImportError as exc:
        raise HTTPException(
            503, 'Установите дополнительную зависимость: pip install psycopg[binary]'
        ) from exc
    script = (BASE / 'sql' / '04_acceptance_postgresql.sql').read_text(encoding='utf-8')
    try:
        with pg_bridge.runtime_connection(role, autocommit=True) as pg:
            with pg.cursor() as cur:
                cur.execute(script, prepare=False)
        return {
            'passed': True,
            'test': 'PostgreSQL 16 · transaction acceptance',
            'transaction_rolled_back': True,
            'components': ['PL/pgSQL function', 'CALL procedure', 'complex triggers', 'lineage'],
        }
    except Exception as exc:
        raise HTTPException(
            500, 'Приёмочная проверка PostgreSQL завершилась ошибкой: ' + type(exc).__name__
        ) from exc


@app.get('/api/database/postgresql/status')
def pg_status(role: str = Depends(current_role)):
    require(role, ('admin', 'steward', 'viewer'))
    with conn() as c:
        return pg_bridge.status(c)


@app.get('/api/database/postgresql/report/{run_id}')
def pg_report(run_id: int, role: str = Depends(current_role)):
    require(role, ('admin', 'steward', 'viewer'))
    if not pg_bridge.configured():
        raise HTTPException(503, 'PostgreSQL не настроен')
    try:
        return pg_bridge.report(conn, run_id, role)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            503, 'Не удалось прочитать результаты PostgreSQL: ' + type(exc).__name__
        ) from exc


@app.post('/api/database/postgresql/sync/{run_id}')
def pg_sync_one(run_id: int, role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    if not pg_bridge.configured():
        raise HTTPException(503, 'PostgreSQL не настроен: заполните BCHKV_PG_PASSWORD в .env')
    with conn() as c:
        record = c.execute('SELECT status FROM quality_run WHERE id=?', (run_id,)).fetchone()
        if not record:
            raise HTTPException(404, 'Запуск не найден')
        if record['status'] == 'RUNNING':
            raise HTTPException(409, 'Передать можно только завершённую проверку')
    try:
        result = pg_bridge.sync_run(conn, run_id, role)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    return {'ok': True, 'local_run_id': run_id, **result}


@app.post('/api/database/postgresql/sync-pending')
def pg_sync_pending(role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    if not pg_bridge.configured():
        raise HTTPException(503, 'PostgreSQL не настроен')
    with conn() as c:
        ids = [
            x[0]
            for x in c.execute(
                "SELECT run_id FROM pg_sync_status WHERE state IN ('PENDING','FAILED') ORDER BY run_id DESC LIMIT 5"
            )
        ]
    output = []
    for run_id in ids:
        try:
            output.append(
                {'run_id': run_id, 'state': 'SYNCED', **pg_bridge.sync_run(conn, run_id, role)}
            )
        except RuntimeError as exc:
            output.append({'run_id': run_id, 'state': 'FAILED', 'detail': str(exc)})
    return {'results': output}


@app.post('/api/database/self-test')
def database_self_test(role: str = Depends(current_role)):
    require(role, ('admin', 'steward'))
    # Проверки выполняются в отдельной БД в оперативной памяти,
    # поэтому не изменяют реальные датасеты и историю пользователя.
    checks = []
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    try:
        db.executescript((BASE / 'schema_sqlite.sql').read_text(encoding='utf-8'))
        db.executescript((BASE / 'sqlite_integrity.sql').read_text(encoding='utf-8'))
        db.execute(
            "INSERT INTO data_source(id,code,name,system_type) VALUES (1,'selftest','Self test','CSV')"
        )
        for asset_id in (1, 2, 3):
            db.execute(
                "INSERT INTO data_asset(id,source_id,qualified_name,layer,owner,description) VALUES (?,?,?,'RAW','test','test')",
                (asset_id, 1, 'raw.test_' + str(asset_id)),
            )
        db.execute(
            "INSERT INTO quality_rule(id,asset_id,name,rule_type,field_name,threshold) VALUES (1,1,'not null','NOT_NULL','id',0.95)"
        )
        db.execute(
            "INSERT INTO quality_run(id,asset_id,started_at,status) VALUES (1,1,'2026-01-01T10:00:00+00:00','RUNNING')"
        )
        db.execute(
            'INSERT INTO rule_result(run_id,rule_id,checked_rows,failed_rows,passed_ratio,passed) VALUES (1,1,20,2,0.9,0)'
        )
        checks.append(
            {
                'name': 'Неуспешное правило автоматически создаёт инцидент',
                'passed': db.execute('SELECT count(*) FROM incident WHERE run_id=1').fetchone()[0]
                == 1,
            }
        )
        try:
            db.execute(
                "INSERT INTO quality_run(id,asset_id,started_at,status) VALUES (2,2,'2026-01-01','RUNNING')"
            )
            db.execute(
                'INSERT INTO rule_result(run_id,rule_id,checked_rows,failed_rows,passed_ratio,passed) VALUES (2,1,20,2,0.9,0)'
            )
            checks.append(
                {
                    'name': 'Межтабличное ограничение запрещает правило чужого набора',
                    'passed': False,
                }
            )
        except sqlite3.IntegrityError:
            checks.append(
                {'name': 'Межтабличное ограничение запрещает правило чужого набора', 'passed': True}
            )
        db.execute(
            "INSERT INTO lineage_edge(parent_asset_id,child_asset_id,transformation,created_at) VALUES(1,2,'first','2026-01-01')"
        )
        db.execute(
            "INSERT INTO lineage_edge(parent_asset_id,child_asset_id,transformation,created_at) VALUES(2,3,'second','2026-01-01')"
        )
        try:
            db.execute(
                "INSERT INTO lineage_edge(parent_asset_id,child_asset_id,transformation,created_at) VALUES(3,1,'bad cycle','2026-01-01')"
            )
            checks.append({'name': 'SQL-триггер запрещает цикл происхождения', 'passed': False})
        except sqlite3.IntegrityError:
            checks.append({'name': 'SQL-триггер запрещает цикл происхождения', 'passed': True})
        db.execute('UPDATE quality_rule SET enabled=0 WHERE id=1')
        checks.append(
            {
                'name': 'SQL-триггер журналирует изменение правила',
                'passed': db.execute(
                    "SELECT count(*) FROM audit_event WHERE action='SQL_RULE_ENABLE_CHANGED'"
                ).fetchone()[0]
                == 1,
            }
        )
        db.execute(
            "UPDATE incident SET status='CLOSED',closed_at='2026-01-01T11:00:00+00:00' WHERE run_id=1"
        )
        checks.append(
            {
                'name': 'SQL-триггер журналирует закрытие инцидента',
                'passed': db.execute(
                    "SELECT count(*) FROM audit_event WHERE action='SQL_INCIDENT_CLOSED'"
                ).fetchone()[0]
                == 1,
            }
        )
        return {
            'all_passed': all(x['passed'] for x in checks),
            'results': checks,
            'testing_mode': 'Изолированная in-memory SQLite; пользовательская БД не изменена',
        }
    finally:
        db.close()


@app.delete('/api/datasets/{asset_id}')
def archive_dataset(asset_id: int, role: str = Depends(current_role)):
    """Логическое DELETE без потери истории и исходного файла."""
    require(role, ('admin',))
    with conn() as c:
        c.execute('BEGIN IMMEDIATE')
        dataset_record(c, asset_id)
        d = c.execute('SELECT is_active FROM data_asset WHERE id=?', (asset_id,)).fetchone()
        if not d or not d['is_active']:
            raise HTTPException(404, 'Актив уже архивирован')
        active_children = c.execute(
            """SELECT count(*) FROM lineage_edge e JOIN data_asset a
             ON a.id=e.child_asset_id WHERE e.parent_asset_id=? AND a.is_active=1""",
            (asset_id,),
        ).fetchone()[0]
        if active_children:
            raise HTTPException(409, 'Есть активные зависимые наборы; сначала архивируйте их.')
        c.execute('UPDATE data_asset SET is_active=0 WHERE id=?', (asset_id,))
        c.execute('UPDATE quality_rule SET enabled=0 WHERE asset_id=?', (asset_id,))
        c.execute('UPDATE run_schedule SET enabled=0 WHERE asset_id=?', (asset_id,))
        audit(c, role, 'ARCHIVE_DATASET', 'data_asset', asset_id)
        return {'ok': True, 'asset_id': asset_id, 'archived': True, 'source_file_preserved': True}


if __name__ == '__main__':
    import uvicorn

    uvicorn.run(app, host='127.0.0.1', port=8765)
