"""Импорт дополнительных форматов, очистка и рекомендации по данным."""

from __future__ import annotations

import csv
import json
import math
import sqlite3
import statistics
from contextlib import closing
from pathlib import Path

from data_engine import (
    MAX_CELL_LENGTH,
    MAX_COLUMNS,
    MAX_ROWS,
    DatasetError,
    as_date,
    as_number,
    check_bounds,
    normal_headers,
    text_value,
    validate_record,
)


def read_json_table(path: Path, lines=False):
    headers = []
    raw = []
    try:
        with path.open('r', encoding='utf-8-sig') as stream:
            if lines:
                for n, line in enumerate(stream, 1):
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise DatasetError(f'JSONL: ошибка на строке {n}: {exc.msg}') from exc
                    if not isinstance(obj, dict):
                        raise DatasetError('JSONL: каждая строка должна содержать объект.')
                    raw.append(obj)
                    if len(raw) > MAX_ROWS:
                        raise DatasetError(f'Максимум {MAX_ROWS} строк.')
            else:
                obj = json.load(stream)
                if isinstance(obj, dict):
                    if 'data' in obj and isinstance(obj['data'], list):
                        obj = obj['data']
                    elif 'records' in obj and isinstance(obj['records'], list):
                        obj = obj['records']
                    else:
                        raise DatasetError(
                            'JSON должен содержать массив объектов либо поле data/records с массивом.'
                        )
                if not isinstance(obj, list) or not all(isinstance(x, dict) for x in obj):
                    raise DatasetError(
                        'JSON: нужен массив объектов с одинаковыми или разными ключами.'
                    )
                raw = obj
    except (ValueError, UnicodeDecodeError) as e:
        if isinstance(e, DatasetError):
            raise
        raise DatasetError('Неверный JSON или кодировка.') from e
    if not raw:
        raise DatasetError('Набор данных пуст.')
    if len(raw) > MAX_ROWS:
        raise DatasetError(f'Максимум {MAX_ROWS} строк.')
    for row in raw:
        for key in row:
            if not isinstance(key, str):
                raise DatasetError('Имена полей JSON должны быть строками.')
            if key not in headers:
                headers.append(key)
            if len(headers) > MAX_COLUMNS:
                raise DatasetError('Слишком много столбцов.')
    # Заголовки нормализуются, но значения читаются по исходным ключам JSON.
    original_keys = headers
    headers = normal_headers(original_keys)
    check_bounds(len(raw), len(headers))
    rows = []
    for index, obj in enumerate(raw, 2):
        values = []
        for key in original_keys:
            v = obj.get(key)
            if isinstance(v, (list, dict)):
                v = json.dumps(v, ensure_ascii=False, separators=(',', ':'))
            values.append(v)
        rows.append(dict(zip(headers, validate_record(values, len(headers), index))))
    return headers, rows, {'encoding': 'UTF-8', 'delimiter': '', 'sheet': ''}


def read_sqlite_table(path: Path, table=None):
    with path.open('rb') as probe:
        signature = probe.read(16)
    if signature != b'SQLite format 3\x00':
        raise DatasetError('Файл не является базой SQLite.')
    uri = path.resolve().as_uri() + '?mode=ro&immutable=1'
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute('PRAGMA query_only=ON')
            names = [
                x[0]
                for x in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            if not names:
                raise DatasetError('В SQLite не найдены таблицы.')
            selected = table or names[0]
            if selected not in names:
                raise DatasetError('Неизвестная таблица. Доступно: ' + ', '.join(names[:15]))
            esc = selected.replace('"', '""')
            cur = db.execute(f'SELECT * FROM "{esc}" LIMIT ?', (MAX_ROWS + 1,))
            headers = normal_headers([x[0] for x in cur.description])
            raw = cur.fetchall()
            if len(raw) > MAX_ROWS:
                raise DatasetError(f'Таблица содержит более {MAX_ROWS} строк.')
            check_bounds(len(raw), len(headers))
            rows = [
                dict(zip(headers, validate_record(r, len(headers), i)))
                for i, r in enumerate(raw, 2)
            ]
            if not rows:
                raise DatasetError('В таблице нет строк.')
            return (
                headers,
                rows,
                {
                    'encoding': 'SQLite',
                    'delimiter': '',
                    'sheet': selected,
                    'available_sheets': names[:50],
                },
            )
    except sqlite3.DatabaseError as ex:
        raise DatasetError('Не удалось прочитать базу SQLite: ' + str(ex)) from ex


def read_parquet(path: Path):
    try:
        import duckdb
    except ImportError as exc:
        raise DatasetError(
            'Для Parquet установите зависимости: pip install -r requirements.txt (duckdb).'
        ) from exc
    # Путь к Parquet передаём параметром, а не вставляем в SQL.
    db = duckdb.connect(':memory:')
    try:
        meta = db.execute('DESCRIBE SELECT * FROM read_parquet(?)', [str(path)]).fetchall()
        headers = normal_headers([r[0] for r in meta])
        raw = db.execute(
            'SELECT * FROM read_parquet(?) LIMIT ?', [str(path), MAX_ROWS + 1]
        ).fetchall()
        if len(raw) > MAX_ROWS:
            raise DatasetError(f'Максимум {MAX_ROWS} строк.')
        check_bounds(len(raw), len(headers))
        rows = [
            dict(zip(headers, validate_record(r, len(headers), i))) for i, r in enumerate(raw, 2)
        ]
        if not rows:
            raise DatasetError('Набор данных пуст.')
        return headers, rows, {'encoding': 'Parquet', 'delimiter': '', 'sheet': ''}
    except Exception as exc:
        if isinstance(exc, DatasetError):
            raise
        raise DatasetError('Parquet не удалось прочитать: ' + str(exc)[:160]) from exc
    finally:
        db.close()


def write_csv(path: Path, headers, rows):
    with path.open('w', encoding='utf-8', newline='') as out:
        writer = csv.writer(out)
        writer.writerow(headers)
        for row in rows:
            writer.writerow([row[h] for h in headers])


OPERATIONS = {
    'trim',
    'fill_missing',
    'to_number',
    'to_date',
    'replace_invalid_number',
    'remove_duplicates',
    'drop_empty_rows',
    'filter_range',
    'rename',
}


def validate_steps(steps, headers):
    """Проверяет параметры преобразований и доступность нужных столбцов."""
    if not isinstance(steps, list) or not 1 <= len(steps) <= 12:
        raise DatasetError('От 1 до 12 операций очистки.')
    available = list(headers)
    normalized = []
    for st in steps:
        if not isinstance(st, dict) or st.get('operation') not in OPERATIONS:
            raise DatasetError('Неизвестная операция преобразования.')
        operation = st['operation']
        col = st.get('field')
        params = st.get('params', {})
        if not isinstance(params, dict):
            raise DatasetError('Параметры операции должны быть объектом.')
        if operation != 'drop_empty_rows' and col not in available:
            raise DatasetError('Столбец операции не найден: ' + str(col))
        if operation == 'rename':
            new = str(params.get('new_name', '')).strip()
            if not new or len(new) > 120 or any(new.casefold() == h.casefold() for h in available):
                raise DatasetError('Некорректное или повторяющееся имя столбца.')
            if normal_headers([new])[0] != new:
                raise DatasetError('Недопустимое имя столбца.')
            available[available.index(col)] = new
            params = {'new_name': new}
        if operation == 'fill_missing':
            strategy = params.get('strategy', 'constant')
            if strategy not in ('constant', 'mean', 'median', 'mode'):
                raise DatasetError('Неизвестная стратегия заполнения.')
            if strategy == 'constant':
                params = {
                    'strategy': strategy,
                    'value': text_value(params.get('value', ''))[:MAX_CELL_LENGTH],
                }
            else:
                params = {'strategy': strategy}
        if operation in ('filter_range',):
            lo, hi = params.get('min_value'), params.get('max_value')
            if lo is None and hi is None:
                raise DatasetError('Для диапазона нужна граница.')
            for v in (lo, hi):
                if v is not None and (
                    isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                ):
                    raise DatasetError('Границы должны быть конечными числами.')
            if lo is not None and hi is not None and lo > hi:
                raise DatasetError('Минимум больше максимума.')
            params = {'min_value': lo, 'max_value': hi}
        normalized.append({'operation': operation, 'field': col, 'params': params})
    return normalized


def transform(headers, rows, steps):
    """Применяет шаги очистки к копии строк и формирует журнал операций и отображение столбцов."""
    steps = validate_steps(steps, headers)
    hdr = list(headers)
    data = [dict(r) for r in rows]
    log = []
    mappings = {h: h for h in hdr}
    for step in steps:
        action, col, params = step['operation'], step['field'], step['params']
        before = len(data)
        changed = 0
        if action == 'rename':
            new = params['new_name']
            hdr[hdr.index(col)] = new
            for r in data:
                r[new] = r.pop(col)
            mappings[new] = mappings.pop(col)
            changed = len(data)
        elif action == 'drop_empty_rows':
            data = [r for r in data if any(r.get(k, '').strip() for k in hdr)]
        elif action == 'remove_duplicates':
            seen = set()
            out = []
            for row in data:
                value = row[col]
                if value not in seen:
                    out.append(row)
                    seen.add(value)
            data = out
        elif action == 'filter_range':
            lo, hi = params.get('min_value'), params.get('max_value')
            out = []
            for row in data:
                v = as_number(row[col])
                valid = v is not None and (lo is None or v >= lo) and (hi is None or v <= hi)
                if valid:
                    out.append(row)
            data = out
        elif action == 'fill_missing':
            strategy = params['strategy']
            vals = [r[col] for r in data if r[col].strip()]
            if strategy == 'constant':
                fill = params['value']
            elif strategy in ('mean', 'median'):
                nums = [as_number(x) for x in vals]
                nums = [x for x in nums if x is not None]
                if not nums:
                    raise DatasetError('Невозможно заполнить: отсутствуют числовые значения.')
                fill = text_value(
                    statistics.mean(nums) if strategy == 'mean' else statistics.median(nums)
                )
            else:
                if not vals:
                    raise DatasetError('Невозможно заполнить: нет значения для моды.')
                fill = statistics.mode(vals)
            for r in data:
                if not r[col].strip():
                    r[col] = fill
                    changed += 1
        elif action == 'trim':
            for r in data:
                original = r[col]
                r[col] = original.strip()
                changed += r[col] != original
        elif action in ('to_number', 'replace_invalid_number'):
            for r in data:
                original = r[col]
                v = as_number(original)
                if not original.strip():
                    continue
                if v is None:
                    if action == 'replace_invalid_number':
                        r[col] = ''
                else:
                    r[col] = text_value(int(v) if v.is_integer() else v)
                changed += r[col] != original
        elif action == 'to_date':
            for r in data:
                original = r[col]
                d = as_date(original)
                if d:
                    r[col] = d.isoformat()
                    changed += r[col] != original
        log.append(
            {
                'operation': action,
                'field': col,
                'before_rows': before,
                'after_rows': len(data),
                'changed_cells': changed,
            }
        )
    if not data:
        raise DatasetError('Очистка удалила все строки. Отмените или измените шаги.')
    check_bounds(len(data), len(hdr))
    return hdr, data, log, mappings


def recommend(profile):
    recommendations = []
    for item in profile:
        col = item['name']
        missing = item['missing']
        if missing:
            recommendations.append(
                {
                    'field': col,
                    'issue': 'Пропуски',
                    'count': missing,
                    'operation': 'fill_missing',
                    'params': {'strategy': 'mode' if item['type'] == 'TEXT' else 'median'},
                    'warning': 'Заполнение изменяет семантику данных; сверяйте с владельцем данных.',
                }
            )
        if item['type'] == 'NUMBER':
            if any(
                k in col.casefold()
                for k in ('amount', 'price', 'стоимость', 'сумма', 'temperature', 'lat', 'lon')
            ):
                recommendations.append(
                    {
                        'field': col,
                        'issue': 'Проверка форматирования чисел',
                        'count': 0,
                        'operation': 'to_number',
                        'params': {},
                        'warning': 'Убедитесь, что разделитель десятичной части распознан верно.',
                    }
                )
        if item['unique'] < item['non_null'] and (
            col.lower() in ('id', 'record_id', 'order_id', 'transaction_id')
        ):
            recommendations.append(
                {
                    'field': col,
                    'issue': 'Повторяющиеся идентификаторы',
                    'count': item['non_null'] - item['unique'],
                    'operation': 'remove_duplicates',
                    'params': {},
                    'warning': 'Удаление повторов по одному ключу может привести к потере разных записей.',
                }
            )
    return recommendations
