"""Ограниченный по ресурсам импорт CSV/XLSX и проверки качества произвольных таблиц.

При локальном развёртывании: файлы сохраняются только на машине, где запущен сервер.
"""

from __future__ import annotations

import csv
import io
import math
import re
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zipfile import BadZipFile

from openpyxl import load_workbook

MAX_FILE_BYTES = 100 * 1024 * 1024
MAX_ROWS = 100_000
MAX_COLUMNS = 120
MAX_CELLS = 3_000_000
MAX_CELL_LENGTH = 20_000
DATE_FORMATS = (
    '%d.%m.%Y',
    '%d.%m.%Y %H:%M:%S',
    '%d/%m/%Y',
    '%d/%m/%Y %H:%M:%S',
    '%Y/%m/%d',
    '%Y-%m-%d %H:%M:%S',
    '%Y-%m-%dT%H:%M:%SZ',
)


class DatasetError(ValueError):
    pass


def utc_today():
    return datetime.now(timezone.utc).date()


def pass_ratio(checked, failed):
    """Доля строк, прошедших правило, с той же точностью, что в PostgreSQL."""
    if checked is None or failed is None or checked <= 0 or not 0 <= failed <= checked:
        return None
    ratio = Decimal(checked - failed) / Decimal(checked)
    return float(ratio.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP))


def text_value(value):
    if value is None:
        return ''
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float):
        if not math.isfinite(value):
            return ''
        return str(value)
    return str(value)


def normal_headers(first):
    headers = [text_value(x).strip().lstrip('\ufeff') for x in first]
    if not headers or not any(headers):
        raise DatasetError('Первая строка должна содержать названия столбцов.')
    if len(headers) > MAX_COLUMNS:
        raise DatasetError(f'Слишком много столбцов (максимум {MAX_COLUMNS}).')
    if any(not name for name in headers):
        raise DatasetError('Все столбцы должны иметь непустые заголовки.')
    if len({x.casefold() for x in headers}) != len(headers):
        raise DatasetError('Названия столбцов повторяются (без учёта регистра).')
    if any(len(name) > 120 for name in headers):
        raise DatasetError('Название столбца длиннее 120 символов.')
    return headers


def validate_record(values, width, row_idx):
    if len(values) != width:
        raise DatasetError(
            f'В строке {row_idx} ожидается {width} столбцов, получено {len(values)}.'
        )
    strings = [text_value(x).strip() for x in values]
    if any(len(v) > MAX_CELL_LENGTH for v in strings):
        raise DatasetError(f'В строке {row_idx} значение длиннее {MAX_CELL_LENGTH} символов.')
    return strings


def check_bounds(row_count, column_count):
    if row_count > MAX_ROWS:
        raise DatasetError(f'Слишком много строк (максимум {MAX_ROWS}).')
    if row_count * column_count > MAX_CELLS:
        raise DatasetError(f'Превышен лимит {MAX_CELLS} ячеек. Загрузите часть данных.')


def read_csv(path: Path):
    data = path.read_bytes()
    try:
        content = data.decode('utf-8-sig')
        encoding = 'UTF-8'
    except UnicodeDecodeError:
        try:
            content = data.decode('cp1251')
            encoding = 'Windows-1251'
        except UnicodeDecodeError as ex:
            raise DatasetError('CSV должен быть в кодировке UTF-8 или Windows-1251.') from ex
    if '\x00' in content:
        raise DatasetError('CSV содержит недопустимый нулевой символ.')
    try:
        delimiter = csv.Sniffer().sniff(content[:8192], delimiters=',;\t|').delimiter
    except csv.Error:
        delimiter = (
            ';'
            if content.splitlines()
            and content.splitlines()[0].count(';') > content.splitlines()[0].count(',')
            else ','
        )
    stream = io.StringIO(content, newline='')
    try:
        reader = csv.reader(stream, delimiter=delimiter, strict=True)
        header = normal_headers(next(reader, []))
        rows = []
        for logical_line, values in enumerate(reader, 2):
            if not values or (len(values) == 1 and not text_value(values[0]).strip()):
                continue
            check_bounds(len(rows) + 1, len(header))
            rows.append(dict(zip(header, validate_record(values, len(header), logical_line))))
    except (csv.Error, UnicodeError) as ex:
        raise DatasetError('Не удалось прочитать CSV: ' + str(ex)) from ex
    if not rows:
        raise DatasetError('В датасете нет строк данных.')
    return (
        header,
        rows,
        {'encoding': encoding, 'delimiter': 'TAB' if delimiter == '\t' else delimiter, 'sheet': ''},
    )


def read_xlsx(path: Path, sheet_name=None):
    try:
        book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    except (OSError, ValueError, BadZipFile, KeyError) as ex:
        raise DatasetError('Невозможно открыть XLSX. Убедитесь, что файл не повреждён.') from ex
    try:
        if sheet_name and sheet_name not in book.sheetnames:
            raise DatasetError(
                'Лист не найден. Доступные листы: ' + ', '.join(book.sheetnames[:15])
            )
        ws = book[sheet_name] if sheet_name else book.worksheets[0]
        iterator = ws.iter_rows(values_only=True)
        header = normal_headers(next(iterator, []))
        rows = []
        for row_num, values in enumerate(iterator, 2):
            if not values or all(x is None or text_value(x).strip() == '' for x in values):
                continue
            check_bounds(len(rows) + 1, len(header))
            # Excel часто возвращает технические пустые ячейки после последнего столбца.
            values = list(values)
            if len(values) > len(header) and any(
                text_value(x).strip() for x in values[len(header) :]
            ):
                raise DatasetError(f'На листе есть данные правее заголовков (строка {row_num}).')
            values = (values[: len(header)] + [None] * len(header))[: len(header)]
            rows.append(dict(zip(header, validate_record(values, len(header), row_num))))
        if not rows:
            raise DatasetError('В выбранном листе нет строк данных.')
        return (
            header,
            rows,
            {
                'encoding': 'XLSX',
                'delimiter': '',
                'sheet': ws.title,
                'available_sheets': book.sheetnames[:30],
            },
        )
    finally:
        book.close()


def read_dataset(path: Path, extension: str, sheet_name=None):
    if path.stat().st_size > MAX_FILE_BYTES:
        raise DatasetError('Размер файла превышает 100 МБ.')
    if extension == '.csv':
        return read_csv(path)
    if extension == '.xlsx':
        return read_xlsx(path, sheet_name)
    from extend_engine import read_json_table, read_parquet, read_sqlite_table

    if extension in ('.json', '.jsonl', '.ndjson'):
        return read_json_table(path, extension != '.json')
    if extension in ('.sqlite', '.db'):
        return read_sqlite_table(path, sheet_name)
    if extension == '.parquet':
        return read_parquet(path)
    raise DatasetError('Формат не поддерживается: CSV, XLSX, JSON, JSONL, Parquet, SQLite.')


def as_number(v):
    v = text_value(v).strip().replace('\u00a0', '').replace(' ', '')
    if not v:
        return None
    # 1234,56 и 1234.56 поддерживаются; разделители тысяч не допускаются
    if v.count(',') == 1 and '.' not in v:
        v = v.replace(',', '.')
    try:
        n = float(v)
        return n if math.isfinite(n) else None
    except ValueError:
        return None


def as_date(v):
    value = text_value(v).strip()
    if not value:
        return None
    try:
        d = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return d.date()
    except ValueError:
        pass
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return None


def build_profile(headers, rows):
    """Определяет типы столбцов, заполненность и число уникальных значений."""
    profile = []
    total = len(rows)
    for name in headers:
        values = [r[name] for r in rows]
        nonempty = [v for v in values if v.strip()]
        sample = list(dict.fromkeys(nonempty))[:3]
        unique = len(set(nonempty))
        nums = [as_number(v) for v in nonempty]
        dates = [as_date(v) for v in nonempty]
        numeric_count = sum(v is not None for v in nums)
        date_count = sum(v is not None for v in dates)
        low = name.lower()
        if (
            nonempty
            and date_count / len(nonempty) >= 0.9
            and ('date' in low or 'time' in low or 'дата' in low or date_count > numeric_count)
        ):
            inferred = 'DATE'
        elif nonempty and numeric_count / len(nonempty) >= 0.9:
            inferred = 'NUMBER'
        else:
            inferred = 'TEXT'
        numbers = [n for n in nums if n is not None]
        profile.append(
            {
                'name': name,
                'type': inferred,
                'total_rows': total,
                'non_null': len(nonempty),
                'missing': total - len(nonempty),
                'unique': unique,
                'completeness': round(len(nonempty) / total, 6),
                'examples': [v[:90] for v in sample],
                'min': round(min(numbers), 4) if numbers and inferred == 'NUMBER' else None,
                'max': round(max(numbers), 4) if numbers and inferred == 'NUMBER' else None,
            }
        )
    return profile


def suggest_rules(profile):
    """Без искусственного потолка: базовые правила для каждого столбца.

    Доменные ограничения выводятся ТОЛЬКО из явно распознаваемых имён.
    Их необходимо подтвердить специалистом при работе с реальными данными.
    """
    rules = []
    for p in profile:
        name, kind = p['name'], p['type']
        low = name.strip().lower()
        norm = re.sub(r'[^a-zа-яё0-9]+', '_', low).strip('_')

        def add(rule_type, label, params=None, threshold=0.98):
            rules.append(
                {
                    'field_name': name,
                    'name': label + ': ' + name,
                    'rule_type': rule_type,
                    'threshold': threshold,
                    'params': params or {},
                }
            )

        add('NOT_NULL', 'Заполненность', threshold=0.95)
        is_id = low == 'id' or low.endswith('_id') or low.startswith('id_') or 'артикул' in low
        likely_primary_key = norm in {
            'id',
            'uuid',
            'guid',
            'record_id',
            'order_id',
            'transaction_id',
            'event_id',
            'row_id',
            'номер_заказа',
        } or low.startswith('id_')
        if likely_primary_key or (is_id and p['unique'] == p['non_null'] and p['non_null'] > 1):
            add('UNIQUE', 'Уникальность', threshold=0.99)
        # При доле ошибочных значений > 10% профиль может считать поле TEXT.
        # Для известных числовых показателей тип задаётся по смыслу имени.
        domain = None
        if norm in {'lat', 'latitude', 'широта', 'geo_lat'}:
            domain = (-90, 90)
        elif norm in {'lon', 'lng', 'long', 'longitude', 'долгота', 'geo_lon'}:
            domain = (-180, 180)
        elif norm in {
            'relative_humidity',
            'humidity',
            'humidity_pct',
            'влажность',
            'влажность_процент',
        }:
            domain = (0, 100)
        elif norm in {
            'precipitation',
            'precipitation_mm',
            'rainfall',
            'rain_mm',
            'осадки',
            'осадки_мм',
            'wind_speed',
            'wind_speed_ms',
            'windspeed',
            'скорость_ветра',
            'solar_radiation',
        }:
            domain = (0, None)
        if kind == 'NUMBER' or domain is not None:
            add('NUMERIC', 'Числовой формат')
        elif kind == 'DATE':
            add('DATE_VALID', 'Корректность даты')
        if domain is not None:
            lo, hi = domain
            if hi is None and lo == 0:
                add('NON_NEGATIVE', 'Неотрицательность')
            else:
                add('RANGE', 'Допустимый диапазон', {'min_value': lo, 'max_value': hi})
    return rules


def check_value(kind, value, seen, params, today=None):
    """Возвращает причину нарушения либо None, если значение соответствует правилу."""
    s = text_value(value).strip()
    if kind == 'NOT_NULL':
        return 'Пустое значение' if not s else None
    if kind == 'UNIQUE':
        if not s:
            return None  # Пропуски отдельно фиксирует NOT_NULL
        if s in seen:
            return 'Повторяющееся значение'
        seen.add(s)
        return None
    if kind in ('NUMERIC', 'NON_NEGATIVE', 'RANGE'):
        if not s:
            return None  # Отсутствующее значение считает только NOT_NULL
        n = as_number(s)
        if n is None:
            return 'Не является числом'
        if kind == 'NON_NEGATIVE' and n < 0:
            return 'Отрицательное значение'
        if kind == 'RANGE':
            lo, hi = params.get('min_value'), params.get('max_value')
            if lo is not None and n < lo:
                return f'Ниже минимума {lo}'
            if hi is not None and n > hi:
                return f'Выше максимума {hi}'
        return None
    if kind in ('DATE_VALID', 'FRESHNESS'):
        if not s:
            return None
        d = as_date(s)
        if d is None:
            return 'Неверный формат даты или пустое значение'
        if kind == 'FRESHNESS':
            current = today or utc_today()
            if d < current - timedelta(days=int(params.get('days', 30))):
                return f'Дата старше {params.get("days", 30)} дней'
            if d > current + timedelta(days=1):
                return 'Дата находится в будущем'
        return None
    if kind == 'ALLOWED_VALUES':
        if not s:
            return None
        allowed = params.get('values', [])
        return None if s in allowed else 'Значение отсутствует в разрешённом списке'
    raise DatasetError(f'Неизвестный тип проверки: {kind}')


def validate_params(kind, params):
    if kind not in (
        'NOT_NULL',
        'UNIQUE',
        'NUMERIC',
        'NON_NEGATIVE',
        'DATE_VALID',
        'FRESHNESS',
        'RANGE',
        'ALLOWED_VALUES',
        'FIELD_COMPARE',
        'MAPPING',
    ):
        raise DatasetError('Неизвестный тип проверки.')
    if not isinstance(params, dict):
        raise DatasetError('Параметры правила должны быть объектом.')
    if kind == 'FIELD_COMPARE':
        other = params.get('other_field')
        op = params.get('operator', 'eq')
        if (
            not isinstance(other, str)
            or not 1 <= len(other) <= 120
            or op not in ('eq', 'ne', 'le', 'ge')
        ):
            raise DatasetError('FIELD_COMPARE: другой столбец и оператор eq/ne/le/ge.')
        return {'other_field': other, 'operator': op}
    if kind == 'MAPPING':
        other = params.get('other_field')
        mapping = params.get('mapping')
        if (
            not isinstance(other, str)
            or not 1 <= len(other) <= 120
            or not isinstance(mapping, dict)
            or not 1 <= len(mapping) <= 200
        ):
            raise DatasetError('MAPPING: другой столбец и словарь допустимых соответствий.')
        if any(
            not isinstance(k, str) or not isinstance(v, str) or len(k) > 120 or len(v) > 120
            for k, v in mapping.items()
        ):
            raise DatasetError('MAPPING: значения должны быть строками длиной до 120.')
        return {'other_field': other, 'mapping': mapping}
    if kind == 'FRESHNESS':
        days = params.get('days', 30)
        if type(days) is not int or not 1 <= days <= 36500:
            raise DatasetError('Для FRESHNESS укажите число дней от 1 до 36500.')
        return {'days': days}
    if kind == 'RANGE':
        lo, hi = params.get('min_value'), params.get('max_value')
        if lo is None and hi is None:
            raise DatasetError('Для RANGE задайте хотя бы одну границу.')
        for v in (lo, hi):
            if v is not None and (
                isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
            ):
                raise DatasetError('Границы RANGE должны быть числами.')
        if lo is not None and hi is not None and lo > hi:
            raise DatasetError('Минимальная граница не может превышать максимальную.')
        return {'min_value': lo, 'max_value': hi}
    if kind == 'ALLOWED_VALUES':
        vals = params.get('values')
        if (
            not isinstance(vals, list)
            or not 1 <= len(vals) <= 50
            or any(not isinstance(x, str) or not x or len(x) > 120 for x in vals)
        ):
            raise DatasetError('ALLOWED_VALUES: от 1 до 50 непустых строк (до 120 символов).')
        return {'values': vals}
    return {}


def check_row(kind, row, field, params):
    """Сравниваем значения двух столбцов по заданному условию."""
    x = row[field].strip()
    other = row[params['other_field']].strip()
    if not x or not other:
        return None
    if kind == 'MAPPING':
        expected = params['mapping'].get(x)
        return (
            'Нет соответствия в справочнике'
            if expected is None
            else (None if expected == other else f'Ожидалось: {expected[:80]}')
        )
    if kind == 'FIELD_COMPARE':
        op = params['operator']
        if op in ('le', 'ge'):
            n, m = as_number(x), as_number(other)
            if n is None or m is None:
                return 'Невозможно сравнить как числа'
            success = n <= m if op == 'le' else n >= m
        else:
            success = x == other if op == 'eq' else x != other
        return None if success else 'Нарушено условие между столбцами'
    raise DatasetError('Некорректный тип межполевой проверки.')
