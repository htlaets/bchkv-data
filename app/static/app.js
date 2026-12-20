'use strict';
// Общее состояние интерфейса и выбранные объекты.
let STATE = null,
  VIEW = 'overview',
  CURRENT_ASSET = null,
  CURRENT_RUN = null,
  LAST_PREVIEW = null,
  AUTH = null,
  SETUP_REQUIRED = false,
  EDIT_RULE_ID = null,
  INCIDENT_FILTER = 'ALL',
  RUN_FILTER = 'ALL';
const esc = (x) =>
  String(x ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
const role = () => AUTH?.role || 'viewer';
const canEdit = () => role() !== 'viewer';
const canAdmin = () => role() === 'admin';
const asset = (id) => STATE.data_asset.find((a) => a.id === id);
const dataset = (id) => STATE.datasets.find((x) => x.asset_id === id);
const percent = (x) => (x == null ? '—' : (Number(x) * 100).toFixed(2) + '%');
const num = (x) => (x == null ? '—' : Number(x).toLocaleString('ru-RU'));
const time = (x) => {
  if (!x) return '—';
  const value = String(x);
  const iso = /([zZ]|[+-]\d{2}:\d{2})$/.test(value) ? value : value + 'Z';
  const d = new Date(iso);
  return isNaN(d.getTime())
    ? '—'
    : new Intl.DateTimeFormat('ru-RU', {
        timeZone: 'Europe/Moscow',
        day: '2-digit',
        month: '2-digit',
        year: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hour12: false,
      }).format(d) + ' МСК';
};
const status = (x) =>
  `<span class="tag ${x === 'SUCCESS' || x === 'CLOSED' || x === true ? 'green' : x === 'FAILED' || x === 'OPEN' || x === false ? 'red' : 'blue'}">${x === true ? 'Успешно' : x === false ? 'Нарушено' : esc(x)}</span>`;
const head = (name, desc) =>
  `<div class="heading"><div class="eyebrow">BCHKV_DATA <span>/</span> ${esc(name)}</div><h1>${name}</h1><p>${desc}</p></div>`;
const table = (columns, body) =>
  `<div class="table-scroll"><table><thead><tr>${columns.map((x) => `<th>${x}</th>`).join('')}</tr></thead><tbody>${body}</tbody></table></div>`;
function toast(message, err = false) {
  const node = document.getElementById('toast');
  node.textContent = message;
  node.style.display = 'block';
  node.style.background = err ? '#902e43' : '#14283f';
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (node.style.display = 'none'), 5500);
}
// HTTP-запросы и CSRF-токен для операций записи.
async function request(url, { method = 'GET', body = null, form = false, silent = false } = {}) {
  const opt = { method, credentials: 'same-origin', headers: {} };
  if (method !== 'GET' && AUTH?.csrf_token) opt.headers['X-CSRF-Token'] = AUTH.csrf_token;
  if (body) {
    if (form) {
      opt.body = body;
    } else {
      opt.headers['Content-Type'] = 'application/json';
      opt.body = JSON.stringify(body);
    }
  }
  const response = await fetch(url, opt);
  let data;
  try {
    data = await response.json();
  } catch (e) {
    throw Error('Сервер вернул некорректный ответ.');
  }
  if (!response.ok)
    throw Error(
      typeof data.detail === 'string'
        ? data.detail
        : JSON.stringify(data.detail || 'Ошибка запроса'),
    );
  if (method !== 'GET' && !silent) toast('Операция выполнена');
  return data;
}
async function refresh() {
  try {
    STATE = await request('/api/state');
    if (CURRENT_ASSET === null || !dataset(CURRENT_ASSET))
      CURRENT_ASSET = STATE.datasets[0]?.asset_id ?? null;
    render();
  } catch (e) {
    toast(e.message, true);
  }
}
async function mutate(url, method = 'POST', body = null) {
  try {
    const d = await request(url, { method, body });
    await refresh();
    return d;
  } catch (e) {
    toast(e.message, true);
    return null;
  }
}
function show(view) {
  VIEW = view;
  render();
}
function assetOptions(selected = CURRENT_ASSET) {
  return STATE.datasets
    .map(
      (d) =>
        `<option value="${d.asset_id}" ${selected === d.asset_id ? 'selected' : ''}>${esc(d.original_name)} (#${d.asset_id})</option>`,
    )
    .join('');
}
function chosenDatasetBlock() {
  return `<label class="small" for="active-dataset">Выбранный набор:</label><select class="field" id="active-dataset" onchange="selectAsset(this.value)" style="max-width:340px">${assetOptions()}</select>`;
}
function selectAsset(val) {
  CURRENT_ASSET = Number(val);
  CLEAN_STEPS = [];
  render();
}
function rulesOf(id) {
  return STATE.quality_rule.filter((x) => x.asset_id === id);
}
function runOf(id) {
  return STATE.quality_run.filter((x) => x.asset_id === id);
}
function grade(v) {
  return `<span class="scoretrack"><span class="scorefill" style="width:${Math.max(0, Math.min(100, v * 100))}%"></span></span><b>${percent(v)}</b>`;
}
function overview() {
  const all = STATE.quality_run,
    latest = all[0],
    open = STATE.incident.filter((x) => x.status === 'OPEN');
  return (
    head(
      'Сводка по качеству данных',
      'Загруженные наборы, последние проверки и открытые инциденты',
    ) +
    `<div class="stats"><div class="stat"><small>Загружено наборов</small><strong>${STATE.datasets.length}</strong><div class="sub">Импорты и версии наборов</div></div><div class="stat"><small>Проверено строк</small><strong>${all.reduce((s, x) => s + x.examined_rows, 0).toLocaleString('ru-RU')}</strong><div class="sub">По всем запускам</div></div><div class="stat"><small>Качество последнего запуска</small><strong>${latest ? percent(latest.overall_score) : '—'}</strong><div class="sub">Средний результат правил</div></div><div class="stat"><small>Открытые инциденты</small><strong>${open.length}</strong><div class="sub">Нарушения заданных порогов</div></div></div>
<div class="cols"><div class="panel"><div class="panel-header"><h2>Новый анализ</h2><button class="button" onclick="show('upload')">Импортировать файл</button></div><p class="small">Загрузите файл, получите профиль столбцов и набор предложенных правил. Затем выполните проверку и откройте список ошибочных строк.</p><div class="notice">CSV, XLSX, JSON, JSONL, Parquet, SQLite: структура определяется автоматически, правила задаются отдельно для каждого датасета. Изменения файлов после загрузки не допускаются — импортируйте новую версию.</div><div class="filterline">${STATE.datasets.length ? chosenDatasetBlock() : ''}</div><button class="button ghost" ${!CURRENT_ASSET || !canEdit() ? 'disabled' : ''} onclick="runNow(${CURRENT_ASSET || 0})">Проверить набор</button></div><div class="panel"><h2>Последние проверки</h2>${
      all.length
        ? table(
            ['Набор', 'Балл', 'Статус', ''],
            all
              .slice(0, 5)
              .map(
                (r) =>
                  `<tr><td>${esc(dataset(r.asset_id)?.original_name || asset(r.asset_id)?.qualified_name)}</td><td>${percent(r.overall_score)}</td><td>${status(r.status)}</td><td><button class="button sm light" onclick="openRun(${r.id})">Детали</button></td></tr>`,
              )
              .join(''),
          )
        : '<div class="empty">Пока ни одной проверки.</div>'
    }</div></div>`
  );
}
function upload() {
  return (
    head(
      'Импорт данных',
      'Импорт CSV, Excel, JSON, JSONL, Parquet и таблиц SQLite; профилирование и правила',
    ) +
    `<div class="stepbar"><span><i>1</i> Выбор файла</span><span class="sep">→</span><span><i>2</i> Анализ структуры</span><span class="sep">→</span><span><i>3</i> Проверка качества</span></div>` +
    `<div class="panel"><h2>1. Выберите файл</h2><form id="upload-form" class="uploadform" onsubmit="uploadNow(event)"><div class="dropzone" id="dropzone"><div class="drop-ico">↑</div><strong>Перетащите CSV / XLSX / JSON / Parquet / SQLite или выберите файл</strong><p>CSV: UTF-8/Windows-1251; разделители: запятая, точка с запятой, TAB и |</p><input type="file" id="dataset-file" accept=".csv,.xlsx,.json,.jsonl,.ndjson,.parquet,.sqlite,.db" required onchange="displayFilename()"><div id="file-label" class="hint">Файл ещё не выбран</div></div><div class="upload-bottom"><label><span>Лист Excel (необязательно)</span><input id="sheet-name" class="field" placeholder="Пусто — первый лист" maxlength="100"></label><div><button id="upload-button" class="button" ${!canEdit() ? 'disabled' : ''} type="submit">Загрузить и проанализировать</button></div></div><div class="hint">Ограничения импорта: до 100 МБ, 100 000 строк, 120 столбцов, 3 млн ячеек. Формулы Excel читаются как сохранённые значения. На общедоступный сервер персональные данные загружать нельзя.</div></form><div id="upload-result"></div></div>
<div class="panel"><h2>Подключение PostgreSQL (одна таблица, по запросу)</h2><p class="small">Коннектор работает при наличии psycopg и доступного PostgreSQL. Учетные данные используются однократно, не сохраняются. Требуется роль администратора и пользователь базы с правами только на чтение.</p><form onsubmit="connectPG(event)" class="form-grid"><label><span>Сервер</span><input class="field" id="pg-host" placeholder="localhost" required></label><label><span>Порт</span><input class="field" id="pg-port" type="number" value="5432"></label><label><span>База данных</span><input class="field" id="pg-db" required></label><label><span>Пользователь</span><input class="field" id="pg-user" required></label><label><span>Пароль</span><input class="field" id="pg-pass" type="password"></label><label><span>Схема</span><input class="field" id="pg-schema" value="public"></label><label><span>Таблица</span><input class="field" id="pg-table" required></label><div class="wide"><button class="button" ${!canAdmin() ? 'disabled' : ''}>Подключить и импортировать</button></div></form></div>
<div class="cols"><div class="panel"><h2>2. Автоматический анализ</h2><p class="small">После импорта система посчитает число строк, долю пропусков, количество различных значений и определит предполагаемые типы столбцов. Профиль сохраняется в каталоге.</p></div><div class="panel"><h2>3. Проверка качества</h2><p class="small">Для новых файлов автоматически предлагаются стартовые проверки NOT_NULL, UNIQUE, NUMERIC и DATE_VALID. Вы можете добавить свои правила и изменить их активность.</p></div></div>`
  );
}
function displayFilename() {
  const f = document.getElementById('dataset-file')?.files?.[0];
  document.getElementById('file-label').textContent = f
    ? `${f.name} · ${(f.size / 1024 / 1024).toFixed(2)} МБ`
    : 'Файл ещё не выбран';
}
async function uploadNow(ev) {
  ev.preventDefault();
  const file = document.getElementById('dataset-file')?.files?.[0];
  if (!file) return toast('Выберите файл', true);
  const result = document.getElementById('upload-result');
  result.innerHTML = '<div class="notice">Загружаем файл и анализируем столбцы…</div>';
  const btn = document.getElementById('upload-button');
  btn.disabled = true;
  const data = new FormData();
  data.append('file', file);
  data.append('sheet_name', document.getElementById('sheet-name').value);
  try {
    const out = await request('/api/datasets', {
      method: 'POST',
      body: data,
      form: true,
      silent: true,
    });
    CURRENT_ASSET = out.asset_id;
    toast(`Добавлен ${out.name} (${out.rows} строк, ${out.columns} столбцов)`);
    await refresh();
    show('datasets');
  } catch (e) {
    result.innerHTML = `<div class="notice error">${esc(e.message)}</div>`;
    toast(e.message, true);
  } finally {
    btn.disabled = false;
  }
}
// Каталог запрашиваем у сервера, чтобы искать и среди наборов вне первой страницы.
function catalogCards(entries) {
  return entries.length
    ? entries
        .map(
          (x) =>
            `<div class="dataset-card ${x.asset_id === CURRENT_ASSET ? 'selected' : ''}" data-catalog="${esc([x.original_name, x.asset_id, asset(x.asset_id)?.qualified_name, asset(x.asset_id)?.owner].join(' ').toLowerCase())}"><div><strong>${esc(x.original_name)}</strong><small>${x.row_count.toLocaleString('ru-RU')} строк · ${x.columns.length} столбцов · ${x.file_format.toUpperCase()}${x.sheet_name ? ' · лист ' + esc(x.sheet_name) : ''}</small><small class="mono">${esc(asset(x.asset_id)?.qualified_name)}</small></div><div class="actions"><button class="button light sm" onclick="selectAsset(${x.asset_id})">${x.asset_id === CURRENT_ASSET ? 'Выбран' : 'Открыть'}</button></div></div>`,
        )
        .join('')
    : '<div class="empty">Наборы не найдены.</div>';
}
function datasets() {
  const d = dataset(CURRENT_ASSET);
  return (
    head('Каталог данных', 'Загруженные файлы, схема полей и первоначальное профилирование') +
    `<div class="cols"><div class="panel"><div class="panel-header"><h2>Наборы данных (${STATE.datasets.length})</h2><button class="button sm" onclick="show('upload')">Импортировать</button></div><label class="small">Поиск по названию и техническому имени<input class="field" style="margin:8px 0 16px" id="catalog-search" oninput="filterCatalog(this.value)" placeholder="Название набора, ID, слой, ответственный"></label><div id="catalog-list">${catalogCards(STATE.datasets)}</div></div><div class="panel"><h2>Паспорт набора</h2>${d ? `<div class="pillrow"><span class="tag blue">${d.file_format.toUpperCase()}</span><span class="tag gray">${d.columns.length} колонок</span><span class="tag gray">${d.row_count} строк</span></div><p><strong>${esc(d.original_name)}</strong></p><p class="small">Загружен: ${time(d.uploaded_at)}<br>Размер: ${(d.file_size / 1024).toFixed(1)} КБ<br>Ответственный: ${esc(asset(d.asset_id)?.owner)}<br>Правил контроля: ${rulesOf(d.asset_id).length}</p><button class="button" onclick="runNow(${d.asset_id})" ${!canEdit() ? 'disabled' : ''}>Запустить проверку</button> <button class="button light" onclick="show('rules')">Управлять правилами</button> <button class="button light" onclick="show('transform')">Очистка и версии</button> <a class="button ghost" href="/api/datasets/${d.asset_id}/download">Скачать</a> ${role() === 'admin' ? `<button class="button light" onclick="archiveDataset(${d.asset_id})">Архивировать</button>` : ''}` : '<div class="empty">Выберите датасет.</div>'}</div></div>` +
    (d
      ? `<div class="panel"><div class="panel-header"><h2>Профиль столбцов</h2><span class="small">Автоматический анализ сохранённой выборки</span></div>${table(['Имя поля', 'Тип', 'Заполненность', 'Пропуски', 'Различных значений', 'Примеры'], d.profile.map((p) => `<tr><td><strong>${esc(p.name)}</strong></td><td><span class="tag blue">${p.type}</span></td><td>${grade(p.completeness)}</td><td>${p.missing}</td><td>${p.unique}</td><td class="muted">${p.examples.map((x) => `<span class="chip">${esc(x)}</span>`).join('')}</td></tr>`).join(''))}</div><div class="panel"><div class="panel-header"><h2>Предварительный просмотр</h2><span class="small">Первые 20 строк, без изменений</span></div><div id="preview-area" class="empty">Загружаем пример строк…</div></div>`
      : '')
  );
}
let catalogTimer;
function filterCatalog(value) {
  clearTimeout(catalogTimer);
  catalogTimer = setTimeout(async () => {
    const box = document.getElementById('catalog-list');
    if (!box) return;
    try {
      const result = await request('/api/catalog?search=' + encodeURIComponent(value));
      // Не обновляем экран, если пользователь уже ввёл другой запрос или ушёл из каталога.
      if (
        document.getElementById('catalog-list') !== box ||
        document.getElementById('catalog-search')?.value !== value
      )
        return;
      const entries = result.entries.map((entry) => {
        if (!STATE.data_asset.some((a) => a.id === entry.asset.id))
          STATE.data_asset.push(entry.asset);
        if (!STATE.datasets.some((d) => d.asset_id === entry.dataset.asset_id))
          STATE.datasets.push(entry.dataset);
        return entry.dataset;
      });
      box.innerHTML =
        catalogCards(entries) +
        (result.total > result.limit
          ? '<p class="small">Уточните запрос: показаны первые ' +
            result.limit +
            ' из ' +
            result.total +
            ' наборов.</p>'
          : '');
    } catch (error) {
      box.textContent = error.message;
    }
  }, 250);
}
async function populatePreview() {
  const d = dataset(CURRENT_ASSET),
    place = document.getElementById('preview-area');
  if (!d || !place) return;
  try {
    const result = await request(`/api/datasets/${d.asset_id}/preview?limit=20`);
    if (document.getElementById('preview-area') !== place) return;
    place.className = 'table-scroll';
    place.innerHTML = table(
      ['№ строки', ...result.columns.map(esc)],
      result.rows
        .map(
          (r) =>
            `<tr><td>${r.row_number}</td>${result.columns.map((name) => `<td>${esc(r.values[name]).slice(0, 190) || '<span class="muted">∅</span>'}</td>`).join('')}</tr>`,
        )
        .join(''),
    );
  } catch (e) {
    place.className = 'notice error';
    place.textContent = e.message;
  }
}
const ruleNames = {
  NOT_NULL: 'Поле не пустое',
  UNIQUE: 'Уникальные значения',
  NUMERIC: 'Числовой формат',
  NON_NEGATIVE: 'Число ≥ 0',
  DATE_VALID: 'Корректная дата',
  FRESHNESS: 'Свежесть даты',
  RANGE: 'Диапазон чисел',
  ALLOWED_VALUES: 'Разрешённые значения',
  FIELD_COMPARE: 'Сравнение столбцов',
  MAPPING: 'Справочник соответствий',
};
function paramsFields() {
  let val = document.getElementById('rule-type')?.value,
    box = document.getElementById('rule-params');
  if (!box) return;
  box.innerHTML =
    val === 'FRESHNESS'
      ? '<label><span>Максимальный возраст, дней</span><input class="field" id="param-days" type="number" min="1" max="36500" value="30"></label>'
      : val === 'RANGE'
        ? '<label><span>Минимум (необязательно)</span><input class="field" id="param-min" type="number" step="any"></label><label><span>Максимум (необязательно)</span><input class="field" id="param-max" type="number" step="any"></label>'
        : val === 'ALLOWED_VALUES'
          ? '<label><span>Разрешённые значения (через запятую)</span><input class="field" id="param-values" placeholder="active, pending, closed"></label>'
          : val === 'FIELD_COMPARE' || val === 'MAPPING'
            ? '<label><span>Другой столбец</span><select class="field" id="param-other">' +
              dataset(CURRENT_ASSET)
                .columns.map((n) => '<option value="' + esc(n) + '">' + esc(n) + '</option>')
                .join('') +
              '</select></label>' +
              (val === 'FIELD_COMPARE'
                ? '<label><span>Оператор</span><select class="field" id="param-op"><option value="eq">Равно</option><option value="ne">Не равно</option><option value="le">Меньше или равно</option><option value="ge">Больше или равно</option></select></label>'
                : '<label class="wide"><span>Справочник (JSON, например {"1":"Fire"})</span><textarea class="field" id="param-map" rows="3">{}</textarea></label>')
            : '';
}
function ruleForm(id) {
  const d = dataset(id);
  return `<form onsubmit="createRule(event)" class="form-grid"><label class="wide"><span>Название правила</span><input id="rule-name" class="field" placeholder="Например, Проверка суммы заказа" required maxlength="100"></label><label><span>Датасет</span><select class="field" id="rule-asset" onchange="selectRuleAsset(this.value)">${assetOptions(id)}</select></label><label><span>Тип проверки</span><select id="rule-type" class="field" onchange="paramsFields()">${Object.entries(
    ruleNames,
  )
    .map(([k, v]) => `<option value="${k}">${k} · ${v}</option>`)
    .join(
      '',
    )}</select></label><label><span>Столбец</span><select class="field" id="rule-field">${d.columns.map((x) => `<option value="${esc(x)}">${esc(x)}</option>`).join('')}</select></label><label><span>Порог успешности (0…1)</span><input id="rule-threshold" class="field" type="number" min="0" max="1" step="0.01" value="0.98"></label><div id="rule-params" class="form-grid wide"></div><button class="button" ${!canEdit() ? 'disabled' : ''}>${EDIT_RULE_ID ? 'Сохранить изменения' : '＋ Добавить правило'}</button>${EDIT_RULE_ID ? '<button type="button" class="button light" onclick="EDIT_RULE_ID=null;render()">Отмена</button>' : ''}</form>`;
}
function selectRuleAsset(id) {
  CURRENT_ASSET = Number(id);
  const x = dataset(CURRENT_ASSET);
  document.getElementById('rule-field').innerHTML = x.columns
    .map((s) => `<option value="${esc(s)}">${esc(s)}</option>`)
    .join('');
}
async function createRule(e) {
  e.preventDefault();
  let type = document.getElementById('rule-type').value;
  let params = {};
  if (type === 'FRESHNESS') params.days = Number(document.getElementById('param-days').value);
  if (type === 'RANGE') {
    let min = document.getElementById('param-min').value,
      max = document.getElementById('param-max').value;
    params = {
      min_value: min === '' ? null : Number(min),
      max_value: max === '' ? null : Number(max),
    };
  }
  if (type === 'ALLOWED_VALUES')
    params.values = document
      .getElementById('param-values')
      .value.split(',')
      .map((s) => s.trim())
      .filter(Boolean);
  if (type === 'FIELD_COMPARE')
    params = {
      other_field: document.getElementById('param-other').value,
      operator: document.getElementById('param-op').value,
    };
  if (type === 'MAPPING') {
    try {
      params = {
        other_field: document.getElementById('param-other').value,
        mapping: JSON.parse(document.getElementById('param-map').value),
      };
    } catch (e) {
      toast('Неверный JSON справочника', true);
      return;
    }
  }
  const data = {
    asset_id: Number(document.getElementById('rule-asset').value),
    name: document.getElementById('rule-name').value,
    field_name: document.getElementById('rule-field').value,
    rule_type: type,
    threshold: Number(document.getElementById('rule-threshold').value),
    params,
  };
  if (EDIT_RULE_ID) {
    const r = await mutate('/api/rules/' + EDIT_RULE_ID, 'PUT', data);
    if (r) {
      EDIT_RULE_ID = null;
      if (r.version_created) toast('Сохранена новая версия правила: история не изменена');
    }
  } else await mutate('/api/rules', 'POST', data);
}
function editRuleUI(id) {
  const r = STATE.quality_rule.find((x) => x.id === id);
  if (!r) return;
  CURRENT_ASSET = r.asset_id;
  EDIT_RULE_ID = id;
  render();
  document.getElementById('rule-name').value = r.name;
  document.getElementById('rule-type').value = r.rule_type;
  document.getElementById('rule-field').value = r.field_name;
  document.getElementById('rule-threshold').value = r.threshold;
  paramsFields();
  const p = JSON.parse(r.params_json || '{}');
  if (r.rule_type === 'FRESHNESS') document.getElementById('param-days').value = p.days ?? 30;
  if (r.rule_type === 'RANGE') {
    document.getElementById('param-min').value = p.min_value ?? '';
    document.getElementById('param-max').value = p.max_value ?? '';
  }
  if (r.rule_type === 'ALLOWED_VALUES')
    document.getElementById('param-values').value = (p.values || []).join(', ');
  if (['FIELD_COMPARE', 'MAPPING'].includes(r.rule_type)) {
    document.getElementById('param-other').value = p.other_field || '';
    if (r.rule_type === 'FIELD_COMPARE')
      document.getElementById('param-op').value = p.operator || 'eq';
    else document.getElementById('param-map').value = JSON.stringify(p.mapping || {}, null, 2);
  }
  document.getElementById('rule-name').focus();
}
function rules() {
  const d = dataset(CURRENT_ASSET);
  const rs = d ? rulesOf(d.asset_id) : [];
  return (
    head(
      'Контроль качества данных',
      'Настраиваемые проверки, пороги принятия и управление правилами',
    ) +
    `<div class="panel"><div class="filterline">${chosenDatasetBlock()}<div class="spacer"></div><button class="button" onclick="runNow(${CURRENT_ASSET || 0})" ${!d || !canEdit() ? 'disabled' : ''}>Выполнить проверку</button></div>${rs.length ? table(['ID', 'Наименование', 'Тип', 'Столбец', 'Порог', 'Активно', ''], rs.map((r) => `<tr><td>QR-${r.id}</td><td>${esc(r.name)}</td><td><span class="tag blue">${esc(r.rule_type)}</span></td><td class="mono">${esc(r.field_name)}</td><td>${percent(r.threshold)}</td><td>${r.enabled ? status('Включено') : status('Выключено')}</td><td><button class="button ghost sm" ${!canEdit() ? 'disabled' : ''} onclick="toggleRule(${r.id},${!r.enabled})">${r.enabled ? 'Отключить' : 'Включить'}</button> <button class="button light sm" ${!canEdit() ? 'disabled' : ''} onclick="editRuleUI(${r.id})">Изменить</button></td></tr>`).join('')) : '<div class="empty">Для выбранного файла пока нет правил.</div>'}</div><div class="panel"><h2>Новое контрольное правило</h2>${d ? ruleForm(d.asset_id) : '<div class="empty">Сначала загрузите данные.</div>'}<div class="notice"><b>Порог:</b> правило считается выполненным, если доля прошедших строк не ниже указанной. NOT_NULL — заполненность, UNIQUE — отсутствие повторов, RANGE — допустимые числовые границы, FRESHNESS — дата не старше указанного числа дней. Диапазоны, автоматически предложенные по названию поля, необходимо проверить на соответствие смыслу данных.</div></div>`
  );
}
async function toggleRule(id, val) {
  try {
    await request(`/api/rules/${id}?enabled=${val}`, { method: 'PATCH' });
    await refresh();
  } catch (e) {
    toast(e.message, true);
  }
}
async function runNow(id) {
  if (!id) return toast('Сначала загрузите датасет.', true);
  try {
    toast('Проверка поставлена в очередь и выполняется в фоне…');
    const job = await request(`/api/run-async/${id}`, { method: 'POST', silent: true });
    for (let i = 0; i < 600; i++) {
      await new Promise((r) => setTimeout(r, 600));
      const j = await request(`/api/jobs/${job.job_id}`);
      if (j.status === 'FAILED') throw Error(j.error);
      if (j.status === 'FINISHED') {
        CURRENT_RUN = j.run_id;
        CURRENT_ASSET = id;
        await refresh();
        show('runs');
        toast('Проверка завершена. Откройте ошибки по правилам.');
        return;
      }
    }
    toast('Задание ещё выполняется. Результат появится в истории.', false);
  } catch (e) {
    toast(e.message, true);
  }
}
// Результаты отдельных правил и сводные показатели запуска.
function resultTable(run) {
  const rs = STATE.rule_result.filter((x) => x.run_id === run.id);
  return table(
    ['Правило', 'Поле', 'Результат', 'Ошибочных строк', 'Порог', 'Статус', ''],
    rs
      .map((x) => {
        let r = STATE.quality_rule.find((y) => y.id === x.rule_id);
        return `<tr><td>${esc(r?.name || 'Правило #' + x.rule_id)}</td><td class="mono">${esc(r?.field_name)}</td><td>${grade(x.passed_ratio)}</td><td>${x.failed_rows} / ${x.checked_rows}</td><td>${percent(r?.threshold)}</td><td>${status(!!x.passed)}</td><td><button class="button sm light" onclick="loadViolations(${run.id},${x.rule_id})">Ошибки</button></td></tr>`;
      })
      .join(''),
  );
}
function summaryRun(run) {
  const available = run.violation_events !== null && run.violation_events !== undefined;
  if (!available)
    return `<div class="notice">Для старого запуска подробная статистика ещё не рассчитывалась. Повторите проверку, чтобы получить новые метрики.</div>`;
  const details = run.field_metrics_json ? JSON.parse(run.field_metrics_json) : {};
  const important = Object.entries(details)
    .filter(([_, v]) => v.cells > 0)
    .sort((a, b) => b[1].cells - a[1].cells)
    .slice(0, 8);
  const percentBad = run.examined_rows
    ? ((run.affected_rows / run.examined_rows) * 100).toFixed(1)
    : '0';
  return `<div class="run-summary">
    <div class="metric"><span>Нарушений правил</span><strong>${num(run.violation_events)}</strong><small>Каждое срабатывание отдельно</small></div>
    <div class="metric"><span>Проблемных ячеек</span><strong>${num(run.affected_cells)}</strong><small>Без повтора одной ячейки</small></div>
    <div class="metric"><span>Затронуто строк</span><strong>${num(run.affected_rows)}</strong><small>${percentBad}% от объёма выборки</small></div>
    <div class="metric"><span>Проверено строк</span><strong>${num(run.examined_rows)}</strong><small>Набор ${esc(dataset(run.asset_id)?.original_name || 'данных')}</small></div>
  </div>
  <div class="table-subtitle">Поля с наибольшим числом ошибок</div>
  ${important.length ? table(['Столбец', 'Уникальных проблемных ячеек', 'Нарушений правил'], important.map(([name, v]) => `<tr><td class="mono">${esc(name)}</td><td><strong>${num(v.cells)}</strong></td><td>${num(v.violations)}</td></tr>`).join('')) : '<div class="empty compact">Ошибок не обнаружено: все активные правила выполнены для каждой строки.</div>'}
  <p class="small" style="margin:13px 0 0">Срабатывание правила и ошибочная ячейка — разные показатели. Если к одной ячейке применены несколько правил, она учитывается один раз в числе проблемных ячеек. Проверки диапазонов по названиям столбцов являются предположениями и должны подтверждаться владельцем данных.</p>`;
}
function runs() {
  let all = STATE.quality_run.filter((x) => RUN_FILTER === 'ALL' || x.status === RUN_FILTER),
    chosen = all.find((x) => x.id === CURRENT_RUN) || all[0];
  if (chosen) CURRENT_RUN = chosen.id;
  return (
    head(
      'Результаты проверок',
      'История запусков, метрики качества и нарушения вплоть до конкретных строк',
    ) +
    `<div class="panel"><div class="panel-header"><h2>Запуск контроля</h2><button class="button" onclick="runNow(${CURRENT_ASSET || 0})" ${!CURRENT_ASSET || !canEdit() ? 'disabled' : ''}>Повторить проверку</button></div><div class="filterline">${chosenDatasetBlock()}<label>Статус: <select class="field" onchange="RUN_FILTER=this.value;render()"><option value="ALL" ${RUN_FILTER === 'ALL' ? 'selected' : ''}>Все</option><option value="SUCCESS" ${RUN_FILTER === 'SUCCESS' ? 'selected' : ''}>Успешно</option><option value="FAILED" ${RUN_FILTER === 'FAILED' ? 'selected' : ''}>Ошибки качества</option></select></label></div>${all.length ? table(['№', 'Набор', 'Строк', 'Средний балл', 'Время', 'Статус', ''], all.map((x) => `<tr><td>RUN-${x.id}</td><td>${esc(dataset(x.asset_id)?.original_name || asset(x.asset_id)?.qualified_name || '—')}</td><td>${x.examined_rows}</td><td>${percent(x.overall_score)}</td><td>${time(x.started_at)}</td><td>${status(x.status)}</td><td><button class="button sm ${CURRENT_RUN === x.id ? 'ghost' : 'light'}" onclick="openRun(${x.id})">Подробнее</button></td></tr>`).join('')) : '<div class="empty">Ни одной проверки. Загрузите датасет и нажмите «Выполнить».</div>'}</div>` +
    (chosen
      ? `<div class="panel"><div class="details-header"><h2>RUN-${chosen.id} · ${esc(dataset(chosen.asset_id)?.original_name || asset(chosen.asset_id)?.qualified_name)}</h2><span class="tag ${chosen.status === 'SUCCESS' ? 'green' : 'red'}">${chosen.status === 'SUCCESS' ? 'Все пороги соблюдены' : 'Есть нарушения'}</span></div><p class="small">Балл по правилам: ${percent(chosen.overall_score)}. Качество уникальных проверенных ячеек: <strong>${percent(chosen.quality_score)}</strong>. Охват столбцов правилами: ${percent(chosen.coverage_ratio)}. Эти метрики показываются раздельно, чтобы не маскировать недостаточный охват проверок.</p>${summaryRun(chosen)}<div class="table-subtitle">Результаты по правилам</div>${resultTable(chosen)}</div><div class="panel"><div class="panel-header"><h2>Ошибочные строки</h2><a class="button ghost sm" href="/api/runs/${chosen.id}/violations.csv">↓ CSV-отчёт</a></div><div id="violation-area" class="empty">Нажмите «Ошибки» напротив правила или «Все ошибки» для просмотра сохранённых примеров.<p><button class="button sm light" onclick="loadViolations(${chosen.id})">Все ошибки</button></p></div></div>`
      : '')
  );
}
function openRun(id) {
  CURRENT_RUN = id;
  VIEW = 'runs';
  render();
  loadViolations(id);
}
async function loadViolations(runId, ruleId = null) {
  let panel = document.getElementById('violation-area');
  if (!panel) return;
  panel.className = 'small';
  panel.textContent = 'Получаем список нарушений…';
  try {
    const url = `/api/runs/${runId}/violations?limit=250${ruleId ? '&rule_id=' + ruleId : ''}`;
    let v = await request(url);
    if (document.getElementById('violation-area') !== panel) return;
    panel.innerHTML =
      `<div class="filterline"><span class="tag orange">Показано ${v.rows.length} из ${v.stored_total} сохранённых нарушений</span><button class="button light sm" onclick="loadViolations(${runId})">Все ошибки</button></div>` +
      (v.rows.length
        ? table(
            ['Строка', 'Поле', 'Значение', 'Почему ошибка'],
            v.rows
              .map(
                (x) =>
                  `<tr><td><b>${x.row_number}</b></td><td class="mono">${esc(x.field_name)}</td><td><span class="value-bad">${esc(x.value_preview) || '∅'}</span></td><td>${esc(x.reason)}</td></tr>`,
              )
              .join(''),
          )
        : '<div class="empty">Для выбранного правила ошибок нет.</div>') +
      `<p class="hint">${esc(v.note)}</p>`;
  } catch (e) {
    panel.className = 'notice error';
    panel.textContent = e.message;
  }
}
// Граф происхождения и поиск зависимых активов.
function lineage() {
  return (
    head('Происхождение данных', 'Зависимости от источника к витрине и анализ влияния изменений') +
    `<div class="panel"><h2>Зарегистрированные потоки</h2><div class="flowlines">${STATE.lineage_edge.map((e) => `<div class="flowline"><div class="node">${esc(asset(e.parent_asset_id)?.qualified_name)}</div><span class="arrow">→</span><div class="node">${esc(asset(e.child_asset_id)?.qualified_name)}</div><small>${esc(e.transformation)}</small></div>`).join('') || '<div class="empty">Связей нет.</div>'}</div><div class="notice">Связи задаются явно. Автоматические связи создаются при преобразованиях внутри приложения; внешние зависимости регистрируются вручную. Циклические связи блокирует SQL-триггер.</div></div><div class="cols"><div class="panel"><h2>Анализ влияния (Impact Analysis)</h2><p class="small">Выберите исходный актив, чтобы узнать, какие последующие объекты зависят от него.</p><select class="field" id="impact-asset">${STATE.data_asset.map((a) => `<option value="${a.id}">${esc(a.qualified_name)}</option>`).join('')}</select><p><button class="button ghost" onclick="impactNow()">Показать зависимости</button></p><div id="impact-result"></div></div><div class="panel"><h2>Добавить зависимость</h2><form onsubmit="newEdge(event)" class="form-grid" style="grid-template-columns:1fr 1fr"><label><span>Источник</span><select id="edge-source" class="field">${STATE.data_asset.map((a) => `<option value="${a.id}">${esc(a.qualified_name)}</option>`).join('')}</select></label><label><span>Приёмник</span><select id="edge-target" class="field">${STATE.data_asset.map((a) => `<option value="${a.id}">${esc(a.qualified_name)}</option>`).join('')}</select></label><label class="wide"><span>Трансформация</span><input id="edge-description" class="field" required minlength="3" maxlength="180" placeholder="Например, агрегация по клиентам"></label><button class="button" ${!canAdmin() ? 'disabled' : ''}>Добавить связь</button></form></div></div>`
  );
}
async function impactNow() {
  let id = document.getElementById('impact-asset').value;
  try {
    const d = await request('/api/impact/' + id + '/details');
    document.getElementById('impact-result').innerHTML = d.downstream.length
      ? `<p><b>Зависимых объектов: ${d.downstream.length}</b></p><ul class="impactlist">${d.downstream.map((x) => `<li>${esc(x.qualified_name)} · ${esc(x.layer)} · шаг ${x.depth}${x.latest_quality_run ? ' · последний запуск ' + esc(x.latest_quality_run.status) : ''}</li>`).join('')}</ul>` +
        `<p class="small">Автоматически зафиксированные связи столбцов: ${d.direct_column_lineage.length}</p>`
      : '<div class="notice">Зависимых активов нет.</div>';
  } catch (e) {
    toast(e.message, true);
  }
}
async function newEdge(e) {
  e.preventDefault();
  await mutate('/api/lineage', 'POST', {
    parent_asset_id: Number(document.getElementById('edge-source').value),
    child_asset_id: Number(document.getElementById('edge-target').value),
    transformation: document.getElementById('edge-description').value,
  });
}
function incidents() {
  const i = STATE.incident.filter((x) => INCIDENT_FILTER === 'ALL' || x.status === INCIDENT_FILTER);
  return (
    head('Инциденты качества', 'Нарушения заданных порогов и история их обработки') +
    `<div class="panel"><div class="filterline"><label>Статус: <select class="field" onchange="INCIDENT_FILTER=this.value;render()"><option value="ALL" ${INCIDENT_FILTER === 'ALL' ? 'selected' : ''}>Все</option><option value="OPEN" ${INCIDENT_FILTER === 'OPEN' ? 'selected' : ''}>Открытые</option><option value="CLOSED" ${INCIDENT_FILTER === 'CLOSED' ? 'selected' : ''}>Закрытые</option></select></label></div>${i.length ? table(['№', 'Нарушенное правило', 'Критичность', 'Создан', 'Состояние', ''], i.map((x) => `<tr><td>INC-${x.id}</td><td>${esc(x.description)}</td><td><span class="tag orange">${x.severity}</span></td><td>${time(x.created_at)}</td><td>${status(x.status)}</td><td>${x.status === 'OPEN' ? `<button class="button ghost sm" ${!canEdit() ? 'disabled' : ''} onclick="mutate('/api/incidents/${x.id}/close')">Закрыть</button>` : '—'}</td></tr>`).join('')) : '<div class="empty">Инцидентов нет.</div>'}</div>`
  );
}
function audit() {
  return (
    head(
      'Аудит действий',
      'Фиксация загрузок, контрольных запусков, изменений и закрытия инцидентов',
    ) +
    `<div class="panel">${STATE.audit_event.length ? table(['№', 'Дата / время', 'Роль', 'Операция', 'Объект'], STATE.audit_event.map((x) => `<tr><td>${x.id}</td><td>${time(x.created_at)}</td><td>${esc(x.actor_role)}</td><td><span class="tag blue">${esc(x.action)}</span></td><td>${esc(x.object_type)} #${x.object_id}</td></tr>`).join('')) : '<div class="empty">История действий пуста.</div>'}</div>`
  );
}
let CLEAN_STEPS = [];
const advancedOps = {
  trim: 'Удалить пробелы',
  fill_missing: 'Заполнить пропуски',
  to_number: 'Привести к числу',
  to_date: 'Дата в ISO',
  replace_invalid_number: 'Ошибочные числа → NULL',
  remove_duplicates: 'Удалить повторы по ключу',
  drop_empty_rows: 'Удалить полностью пустые строки',
  filter_range: 'Оставить значения в диапазоне',
  rename: 'Переименовать столбец',
};
function transformView() {
  const d = dataset(CURRENT_ASSET);
  return (
    head(
      'Очистка и преобразования',
      'Исходные файлы неизменны: каждая операция создаёт новую версию и регистрирует происхождение',
    ) +
    `<div class="panel"><div class="panel-header"><h2>Выбранный набор</h2>${chosenDatasetBlock()}</div><p class="small">Сначала проверьте исходные данные. Затем добавьте шаги очистки, изучите последствия и подтвердите создание новой версии.</p>${d ? `<div class="pillrow"><span class="tag blue">${esc(d.original_name)}</span><span class="tag gray">${num(d.row_count)} записей</span><span class="tag gray">${d.columns.length} столбцов</span></div>` : ''}</div>${
      d
        ? `<div class="cols"><div class="panel"><h2>Рекомендации и проблемы</h2><div id="recommendations-container" class="empty compact">Получаем рекомендации…</div></div><div class="panel"><h2>План очистки</h2><div id="plan-list">${CLEAN_STEPS.length ? table(['№', 'Операция', 'Поле', ''], CLEAN_STEPS.map((step, i) => `<tr><td>${i + 1}</td><td>${esc(advancedOps[step.operation])}</td><td>${esc(step.field || 'Все')}</td><td><button class="button ghost sm" onclick="removeCleanStep(${i})">Удалить</button></td></tr>`).join('')) : '<div class="empty compact">План пока пуст. Добавьте операции.</div>'}</div><label class="small">Имя новой версии (необязательно)</label><input class="field" id="clean-name" placeholder="orders_cleaned.csv"><p><button class="button" ${!canEdit() || !CLEAN_STEPS.length ? 'disabled' : ''} onclick="executeClean()">Создать очищенную версию</button> <button class="button light" ${!canEdit() || !CLEAN_STEPS.length ? 'disabled' : ''} onclick="previewClean()">Предпросмотр результата</button> <button class="button light" onclick="CLEAN_STEPS=[];render()">Очистить план</button></p><div id="clean-preview"></div><div class="notice">Удаление дубликатов и фильтрация диапазона удаляют записи. Заполнение пропусков способно исказить статистику. Исходный файл не изменяется.</div></div></div><div class="panel"><h2>Добавить операцию вручную</h2><div class="form-grid"><label><span>Операция</span><select id="clean-op" class="field" onchange="cleanParams()">${Object.entries(
            advancedOps,
          )
            .map(([id, title]) => `<option value="${id}">${esc(title)}</option>`)
            .join(
              '',
            )}</select></label><label><span>Столбец</span><select id="clean-field" class="field">${d.columns.map((x) => `<option value="${esc(x)}">${esc(x)}</option>`).join('')}</select></label><div class="wide" id="clean-params"></div><button class="button light" onclick="addCleanStep()">Добавить в план</button></div></div><div class="panel"><h2>История производных наборов</h2>${
            STATE.dataset_transform.length
              ? table(
                  ['Набор-источник', 'Созданная версия', 'Строк до', 'Строк после', 'Дата'],
                  STATE.dataset_transform
                    .filter(
                      (t) => t.parent_asset_id === d.asset_id || t.output_asset_id === d.asset_id,
                    )
                    .map(
                      (t) =>
                        `<tr><td>${esc(dataset(t.parent_asset_id)?.original_name || t.parent_asset_id)}</td><td>${esc(dataset(t.output_asset_id)?.original_name || t.output_asset_id)}</td><td>${num(t.source_rows)}</td><td>${num(t.result_rows)}</td><td>${time(t.created_at)}</td></tr>`,
                    )
                    .join(''),
                )
              : '<div class="empty compact">Связанных преобразований пока нет.</div>'
          }</div>`
        : ''
    }`
  );
}
function cleanParams() {
  const op = document.getElementById('clean-op')?.value;
  const box = document.getElementById('clean-params');
  if (!box) return;
  box.innerHTML =
    op === 'fill_missing'
      ? '<label><span>Стратегия заполнения</span><select class="field" id="clean-strategy"><option value="median">Медиана (числовые поля)</option><option value="mean">Среднее</option><option value="mode">Частое значение</option><option value="constant">Своё значение</option></select></label><label><span>Значение для constant</span><input class="field" id="clean-constant"></label>'
      : op === 'filter_range'
        ? '<div class="form-grid"><label><span>Минимум</span><input class="field" id="clean-min" type="number" step="any"></label><label><span>Максимум</span><input class="field" id="clean-max" type="number" step="any"></label></div>'
        : op === 'rename'
          ? '<label><span>Новое имя поля</span><input class="field" id="clean-newname"></label>'
          : '';
}
function addCleanStep() {
  let op = document.getElementById('clean-op').value,
    field = document.getElementById('clean-field').value,
    params = {};
  if (op === 'fill_missing')
    params = {
      strategy: document.getElementById('clean-strategy').value,
      value: document.getElementById('clean-constant').value,
    };
  if (op === 'filter_range')
    params = {
      min_value:
        document.getElementById('clean-min').value === ''
          ? null
          : Number(document.getElementById('clean-min').value),
      max_value:
        document.getElementById('clean-max').value === ''
          ? null
          : Number(document.getElementById('clean-max').value),
    };
  if (op === 'rename') params = { new_name: document.getElementById('clean-newname').value };
  if (CLEAN_STEPS.length >= 12) return toast('Максимум 12 шагов', true);
  CLEAN_STEPS.push({ operation: op, field, params });
  render();
}
function removeCleanStep(i) {
  CLEAN_STEPS.splice(i, 1);
  render();
}
async function loadRecommendations() {
  const d = dataset(CURRENT_ASSET),
    box = document.getElementById('recommendations-container');
  if (!d || !box) return;
  try {
    const result = await request(`/api/datasets/${d.asset_id}/recommendations`);
    if (document.getElementById('recommendations-container') !== box) return;
    box.className = '';
    box.innerHTML = result.recommendations.length
      ? result.recommendations
          .slice(0, 35)
          .map(
            (r, i) =>
              `<div class="recommend"><div><b>${esc(r.field)}</b><p class="small" style="margin:3px 0">${esc(r.issue)} · ${num(r.count)} записей</p><small>${esc(r.warning)}</small></div><button class="button light sm" onclick="addSuggestion(${i})">В план</button></div>`,
          )
          .join('')
      : '<div class="notice">Явных проблем для типовых рекомендаций не найдено. Операции можно добавить вручную.</div>';
    window.LAST_RECOMMENDATIONS = result.recommendations;
  } catch (e) {
    box.textContent = e.message;
  }
}
function addSuggestion(i) {
  const r = window.LAST_RECOMMENDATIONS?.[i];
  if (!r || CLEAN_STEPS.length >= 12) return;
  CLEAN_STEPS.push({ operation: r.operation, field: r.field, params: r.params });
  render();
}
async function previewClean() {
  const el = document.getElementById('clean-preview');
  if (!el) return;
  el.textContent = 'Выполняется предварительный расчёт…';
  try {
    const r = await request('/api/datasets/' + CURRENT_ASSET + '/transform/preview', {
      method: 'POST',
      body: { steps: CLEAN_STEPS, name: '' },
      silent: true,
    });
    el.innerHTML =
      '<div class="notice"><b>Предпросмотр:</b> ' +
      num(r.source_rows) +
      ' → ' +
      num(r.result_rows) +
      ' строк. Изменённых значений (сумма по шагам): ' +
      num(r.changes.reduce((a, b) => a + b.changed_cells, 0)) +
      '. Файл ещё не создан.</div>' +
      table(
        ['Шаг', 'Строк до', 'Строк после', 'Изменено ячеек'],
        r.changes
          .map(
            (x) =>
              '<tr><td>' +
              esc(advancedOps[x.operation]) +
              '</td><td>' +
              num(x.before_rows) +
              '</td><td>' +
              num(x.after_rows) +
              '</td><td>' +
              num(x.changed_cells) +
              '</td></tr>',
          )
          .join(''),
      );
  } catch (e) {
    el.textContent = e.message;
    toast(e.message, true);
  }
}
async function executeClean() {
  if (!CLEAN_STEPS.length) return;
  const id = CURRENT_ASSET;
  const old = dataset(id),
    steps = CLEAN_STEPS.slice(),
    name = document.getElementById('clean-name').value;
  if (
    !confirm(
      'Создать новую версию из ' +
        old.original_name +
        '? Исходный файл не изменится. Шагов: ' +
        steps.length,
    )
  )
    return;
  try {
    const r = await request('/api/datasets/' + id + '/transform', {
      method: 'POST',
      body: { steps, name },
    });
    CLEAN_STEPS = [];
    CURRENT_ASSET = r.asset_id;
    await refresh();
    show('datasets');
    toast(`Создана новая версия: ${r.rows_before} → ${r.rows_after} строк`);
  } catch (e) {
    toast(e.message, true);
  }
}
function monitoring() {
  const d = dataset(CURRENT_ASSET);
  return (
    head(
      'Мониторинг качества',
      'Тренды, доля проблемных ячеек, охват проверками и история версий',
    ) +
    `<div class="panel"><div class="panel-header"><h2>Набор данных</h2>${chosenDatasetBlock()}</div><div id="trend-content" class="empty compact">Загружаем историю…</div></div><div class="panel"><h2>Как рассчитываются показатели</h2><p class="small"><b>Качество проверенных ячеек</b> = 1 − уникальные проблемные ячейки / (строки × количество проверяемых столбцов). <b>Охват</b> = количество столбцов с активными проверками / общее число столбцов. <b>Балл по правилам</b> — средняя доля успешных строк по правилам. Числа нельзя интерпретировать как универсальную истинность данных: результат зависит от настроенных правил.</p></div>`
  );
}
async function loadTrends() {
  const d = dataset(CURRENT_ASSET),
    box = document.getElementById('trend-content');
  if (!box || !d) return;
  try {
    let x = await request('/api/trends/' + d.asset_id);
    if (document.getElementById('trend-content') !== box) return;
    const points = x.history;
    const w = 740,
      h = 235;
    let poly = points
      .map((v, i) => {
        let a = (i / Math.max(1, points.length - 1)) * 670 + 35,
          b = 195 - (v.quality_score ?? v.overall_score ?? 0) * 150;
        return `${a},${b}`;
      })
      .join(' ');
    box.className = '';
    box.innerHTML = points.length
      ? `<div class="trend-chart"><svg viewBox="0 0 ${w} ${h}" role="img" aria-label="График качества по запускам"><path d="M35 45V195H710" stroke="#c7d1dc" fill="none" stroke-width="1"/><path d="M35 45H710M35 120H710" stroke="#e7edf1" stroke-dasharray="4 6"/><text x="2" y="49">100%</text><text x="10" y="124">50%</text><text x="20" y="199">0%</text><polyline fill="none" stroke="#345b78" stroke-width="3" points="${poly}"/>${points
          .map((v, i) => {
            let a = (i / Math.max(1, points.length - 1)) * 670 + 35,
              b = 195 - (v.quality_score ?? v.overall_score ?? 0) * 150;
            return `<circle cx="${a}" cy="${b}" r="5" fill="#345b78"><title>RUN-${v.id}: ${percent(v.quality_score)}</title></circle>`;
          })
          .join('')}</svg></div>${table(
          ['Запуск', 'Дата', 'Качество ячеек', 'Охват', 'Балл правил', 'Ошибочные строки'],
          points
            .slice()
            .reverse()
            .map(
              (v) =>
                `<tr><td>RUN-${v.id}</td><td>${time(v.started_at)}</td><td>${percent(v.quality_score)}</td><td>${percent(v.coverage_ratio)}</td><td>${percent(v.overall_score)}</td><td>${num(v.affected_rows)}</td></tr>`,
            )
            .join(''),
        )}`
      : '<div class="notice">Для выбранного набора нет запусков. Выполните хотя бы одну проверку.</div>';
  } catch (e) {
    box.textContent = e.message;
  }
}
function schedules() {
  return (
    head(
      'Расписания и уведомления',
      'Плановые проверки запускаются только пока локальный сервер BCHKV_DATA работает',
    ) +
    `<div class="cols"><div class="panel"><h2>Новое расписание</h2><div class="form-grid"><label class="wide"><span>Набор данных</span><select class="field" id="schedule-asset">${assetOptions()}</select></label><label><span>Каждые N минут</span><input class="field" id="schedule-interval" type="number" min="1" max="10080" value="1440"></label><div class="wide"><button class="button" ${!canEdit() ? 'disabled' : ''} onclick="createSchedule()">Создать расписание</button></div></div><p class="small">Для периодических обновлений сам источник тоже должен обновляться. Поскольку загруженные файлы неизменяемы, расписание проверяет их текущую зафиксированную версию.</p></div><div class="panel"><h2>Активные расписания</h2>${STATE.run_schedule.length ? table(['Актив', 'Период', 'Следующая проверка', ''], STATE.run_schedule.map((x) => `<tr><td>${esc(dataset(x.asset_id)?.original_name || x.asset_id)}</td><td>${x.interval_minutes} мин.</td><td>${time(x.next_run_at)}</td><td><button class="button ghost sm" ${!canEdit() ? 'disabled' : ''} onclick="toggleSchedule(${x.id},${x.enabled ? false : true})">${x.enabled ? 'Отключить' : 'Включить'}</button></td></tr>`).join('')) : '<div class="empty compact">Расписаний нет.</div>'}</div></div><div class="panel"><h2>Уведомления о нарушениях</h2>${STATE.notification.length ? table(['Дата', 'Актив', 'Сообщение', ''], STATE.notification.map((n) => `<tr><td>${time(n.created_at)}</td><td>${esc(dataset(n.asset_id)?.original_name || n.asset_id)}</td><td>${esc(n.message)}</td><td>${n.acknowledged ? 'Просмотрено' : `<button class="button light sm" ${!canEdit() ? 'disabled' : ''} onclick="ackNotification(${n.id})">Прочитано</button>`}</td></tr>`).join('')) : '<div class="empty compact">Новых уведомлений нет.</div>'}</div>`
  );
}
async function createSchedule() {
  try {
    let r = await request('/api/schedules', {
      method: 'POST',
      body: {
        asset_id: Number(document.getElementById('schedule-asset').value),
        interval_minutes: Number(document.getElementById('schedule-interval').value),
      },
    });
    await refresh();
    toast('Расписание создано');
  } catch (e) {
    toast(e.message, true);
  }
}
async function toggleSchedule(id, enabled) {
  await mutate(`/api/schedules/${id}?enabled=${enabled}`, 'PATCH');
}
async function ackNotification(id) {
  await mutate(`/api/notifications/${id}`, 'PATCH');
}
async function connectPG(ev) {
  ev.preventDefault();
  let body = {
    host: document.getElementById('pg-host').value,
    port: Number(document.getElementById('pg-port').value),
    database: document.getElementById('pg-db').value,
    username: document.getElementById('pg-user').value,
    password: document.getElementById('pg-pass').value,
    schema_name: document.getElementById('pg-schema').value,
    table_name: document.getElementById('pg-table').value,
  };
  try {
    let res = await request('/api/connect/postgresql', { method: 'POST', body });
    CURRENT_ASSET = res.asset_id;
    await refresh();
    show('datasets');
  } catch (e) {
    toast(e.message, true);
  } finally {
    document.getElementById('pg-pass') && (document.getElementById('pg-pass').value = '');
  }
}
// Диагностика локальной БД и статус передачи завершённых запусков.
function pgSyncState(run) {
  const css = run.state === 'SYNCED' ? 'green' : run.state === 'FAILED' ? 'red' : 'blue';
  let detail = '';
  if (run.state === 'FAILED' && run.detail) {
    try {
      const error = JSON.parse(run.detail);
      detail = error.sqlstate ? 'SQLSTATE ' + error.sqlstate : error.type;
    } catch (_) {
      detail = 'Ошибка передачи';
    }
  }
  return (
    '<span class="tag ' +
    css +
    '">' +
    esc(run.state) +
    '</span>' +
    (detail ? '<div class="small">' + esc(detail) + '</div>' : '')
  );
}
function databaseView() {
  return (
    head(
      'Контроль целостности SQL',
      'Рабочие механизмы SQLite и реальная обработка завершённых проверок PostgreSQL',
    ) +
    `<div class="panel"><div class="panel-header"><h2>Операционная база данных · SQLite</h2><button class="button" onclick="selfTestSql()" ${!canEdit() ? 'disabled' : ''}>Проверить SQL-механизмы</button></div><p class="small">SQLite отвечает за повседневную работу, проверку исходных файлов, триггеры целостности и сохранность истории.</p><div id="sql-diagnostics" class="notice">Загружаем состояние БД…</div><div id="sql-examples" class="notice">Загружаем SQL-функцию и представления…</div><div id="sql-selftest" class="notice">Тест работает в изолированной базе данных.</div></div><div class="panel"><div class="panel-header"><h2>PostgreSQL · реальные функции, триггеры и CALL</h2><button class="button light" onclick="selfTestPG()" ${!canAdmin() ? 'disabled' : ''}>Приёмочный тест PL/pgSQL</button><button class="button" onclick="syncAllPG()" ${!canEdit() ? 'disabled' : ''}>Передать ожидающие проверки</button></div><p class="small">После каждой проверки SQLite отправляет в PostgreSQL метаданные, результаты правил и все сохранённые примеры ошибок. SQL-триггеры открывают инциденты, а <code>CALL governance.pr_finish_run(...)</code> завершает запуск. При недоступности PostgreSQL результаты SQLite сохраняются и доступны для повторной передачи.</p><div id="pg-selftest" class="notice">Для приёмочного теста нужен PostgreSQL с установленной схемой governance.</div><div id="pg-report" class="notice">Для сверки выберите переданный запуск.</div><div id="pg-bridge" class="notice">Проверяем состояние интеграции…</div></div>`
  );
}
async function loadPGBridge() {
  const box = document.getElementById('pg-bridge');
  if (!box) return;
  try {
    const r = await request('/api/database/postgresql/status');
    box.innerHTML =
      '<b>Интеграция: ' +
      (r.configured ? 'настроена' : 'не настроена') +
      '</b>' +
      (r.configured
        ? ' · Новые проверки передаются автоматически.'
        : ' · Заполните .env и выполните setup_postgresql.py --install.') +
      '<p class="small">' +
      esc(r.notes) +
      '</p>' +
      (r.runs.length
        ? table(
            [
              'Запуск',
              'SQLite',
              'PostgreSQL',
              'PG ID',
              'Балл по правилам',
              'Инциденты',
              'Действие',
            ],
            r.runs
              .map(
                (x) =>
                  `<tr><td>RUN-${x.run_id}</td><td>${status(x.run_status)}</td><td>${pgSyncState(x)}</td><td>${x.pg_run_id ?? '—'}</td><td>${x.pg_score === null ? '—' : (x.pg_score * 100).toFixed(2) + '%'}</td><td>${x.pg_incidents ?? '—'}</td><td><button class="button light sm" onclick="syncPGRun(${x.run_id})" ${!canEdit() ? 'disabled' : ''}>${x.state === 'SYNCED' ? 'Проверить повтор' : 'Синхронизировать'}</button> <button class="button light sm" onclick="loadPGReport(${x.run_id})" ${x.state !== 'SYNCED' ? 'disabled' : ''}>Сверить</button></td></tr>`,
              )
              .join(''),
          )
        : '<p class="small">Ещё нет завершённых проверок.</p>') +
      '<p class="small">PG Score — средняя доля успешных строк по правилам; это не показатель качества уникальных ячеек.</p>';
  } catch (e) {
    box.textContent = e.message;
  }
}
async function loadPGReport(id) {
  const box = document.getElementById('pg-report');
  if (!box) return;
  try {
    const r = await request('/api/database/postgresql/report/' + id);
    const yes = (value) => (value ? 'Да' : 'Нет');
    box.innerHTML =
      '<b>RUN-' +
      id +
      ' → PostgreSQL ' +
      r.pg_run_id +
      '</b>' +
      '<p>SQL-роль чтения: ' +
      esc(r.sql_role) +
      ' · подключение: ' +
      esc(r.sql_login) +
      '<br>Роль при записи: ' +
      esc(r.executed_as ?? 'старая версия') +
      '<br>INSERT: ' +
      yes(r.can_insert) +
      ' · CALL: ' +
      yes(r.can_finish) +
      '</p>' +
      '<p>Правила: ' +
      r.rules_local +
      ' / ' +
      r.rules_pg +
      ' · инциденты: ' +
      r.incidents_local +
      ' / ' +
      r.incidents_pg +
      ' · примеры нарушений: ' +
      r.examples_local +
      ' / ' +
      r.examples_pg +
      '</p>' +
      '<p>Статус PostgreSQL: ' +
      esc(r.pg_status) +
      ' · fn_run_score: ' +
      (r.pg_score * 100).toFixed(2) +
      '%</p>' +
      '<b>' +
      (r.consistent ? 'SQLite и PostgreSQL совпадают' : 'Обнаружено различие в результатах') +
      '</b>';
  } catch (e) {
    box.textContent = e.message;
  }
}
async function syncPGRun(id) {
  const box = document.getElementById('pg-bridge');
  if (box) box.textContent = 'Передаём RUN-' + id + ' в PostgreSQL…';
  try {
    const r = await request('/api/database/postgresql/sync/' + id, { method: 'POST' });
    toast(
      (r.idempotent
        ? 'Повтор: существующий запуск, без дублей. '
        : 'PostgreSQL: процедура CALL выполнена. ') +
        'PG Run ' +
        r.pg_run_id +
        ', инцидентов: ' +
        r.pg_incidents,
    );
    await loadPGReport(id);
    await loadPGBridge();
  } catch (e) {
    toast(e.message, true);
    await loadPGBridge();
  }
}
async function syncAllPG() {
  const box = document.getElementById('pg-bridge');
  if (box) box.textContent = 'Синхронизируем до пяти запусков…';
  try {
    const r = await request('/api/database/postgresql/sync-pending', { method: 'POST' });
    toast(
      'Обработано: ' +
        r.results.length +
        ', успешно: ' +
        r.results.filter((x) => x.state === 'SYNCED').length,
    );
    await loadPGBridge();
  } catch (e) {
    toast(e.message, true);
    await loadPGBridge();
  }
}
async function archiveDataset(id) {
  if (!confirm('Архивировать набор? Исходный файл и история сохранятся.')) return;
  try {
    await request('/api/datasets/' + id, { method: 'DELETE' });
    await refresh();
    toast('Набор архивирован; история сохранена.');
  } catch (e) {
    toast(e.message, true);
  }
}
async function loadDbDiagnostics() {
  const box = document.getElementById('sql-diagnostics');
  if (!box) return;
  try {
    let d = await request('/api/database/diagnostics');
    box.innerHTML =
      '<b>Движок: ' +
      esc(d.engine) +
      ' ' +
      esc(d.version) +
      '</b> · Триггеров: ' +
      d.trigger_count +
      ' · Нарушений внешних ключей: ' +
      d.foreign_key_issues +
      ' · Проверка целостности: ' +
      esc(d.integrity_check) +
      '<p class="small">' +
      d.triggers.map((x) => esc(x.name) + ' — ' + esc(x.table_name)).join('<br>') +
      '</p>';
  } catch (e) {
    box.textContent = e.message;
  }
}
async function selfTestPG() {
  const box = document.getElementById('pg-selftest');
  box.textContent = 'Проверяем PostgreSQL ...';
  try {
    const r = await request('/api/database/postgresql/self-test', { method: 'POST' });
    box.textContent = r.passed
      ? 'PL/pgSQL: приёмочный сценарий выполнен успешно. Тестовая транзакция откатана.'
      : 'Проверка не пройдена';
  } catch (e) {
    box.textContent = e.message;
    toast(e.message, true);
  }
}
async function loadSqlExamples() {
  const box = document.getElementById('sql-examples');
  if (!box) return;
  try {
    const d = await request('/api/database/sql-examples');
    box.innerHTML =
      '<h3>SQL-функции и аналитические представления</h3>' +
      d.queries
        .map(
          (q) =>
            '<p><b>' +
            esc(q.name) +
            '</b></p><pre class="code">' +
            esc(q.sql) +
            '</pre>' +
            table(
              Object.keys(q.rows[0] || { result: '—' }),
              q.rows
                .map(
                  (row) =>
                    '<tr>' +
                    Object.values(row)
                      .map((v) => '<td>' + esc(v) + '</td>')
                      .join('') +
                    '</tr>',
                )
                .join(''),
            ),
        )
        .join('') +
      '<p class="small">' +
      esc(d.limitations) +
      '</p>';
  } catch (e) {
    box.textContent = e.message;
  }
}
async function selfTestSql() {
  const box = document.getElementById('sql-selftest');
  if (!box) return;
  box.textContent = 'Выполняем тесты SQL...';
  try {
    const d = await request('/api/database/self-test', { method: 'POST' });
    box.innerHTML =
      '<b>' +
      (d.all_passed ? 'Все проверки выполнены' : 'Есть несоответствия') +
      '</b>' +
      table(
        ['Проверка', 'Результат'],
        d.results
          .map(
            (x) =>
              '<tr><td>' +
              esc(x.name) +
              '</td><td>' +
              (x.passed ? 'Пройдена' : 'Ошибка') +
              '</td></tr>',
          )
          .join(''),
      ) +
      '<p class="small">' +
      esc(d.testing_mode) +
      '</p>';
  } catch (e) {
    box.textContent = e.message;
  }
}
function usersView() {
  return (
    head('Управление доступом', 'Реальные локальные учётные записи и права доступа') +
    (canAdmin()
      ? `<div class="cols"><div class="panel"><h2>Создать пользователя</h2><form onsubmit="addUser(event)" class="form-grid"><label><span>Логин</span><input id="new-user-name" class="field" minlength="3" maxlength="48" required></label><label><span>Роль</span><select class="field" id="new-user-role"><option value="viewer">Аналитик · просмотр</option><option value="steward">Ответственный за данные</option><option value="admin">Администратор</option></select></label><label class="wide"><span>Пароль (не менее 12 символов)</span><input type="password" autocomplete="new-password" class="field" id="new-user-password" minlength="12" required></label><button class="button">Создать</button></form></div><div class="panel"><h2>Пользователи</h2><div id="user-list">Загрузка…</div></div></div>`
      : '<div class="panel"><div class="notice">Только администратор может изменять учётные записи.</div></div>')
  );
}
async function loadUsers() {
  if (!canAdmin()) return;
  const box = document.getElementById('user-list');
  if (!box) return;
  try {
    const d = await request('/api/auth/users');
    box.innerHTML = table(
      ['Логин', 'Роль', 'Состояние', ''],
      d.users
        .map(
          (u) =>
            `<tr><td>${esc(u.username)}</td><td>${esc(u.role)}</td><td>${u.is_active ? 'Активен' : 'Отключен'}</td><td><button class="button light sm" onclick="toggleUser(${u.id},${!u.is_active})">${u.is_active ? 'Отключить' : 'Включить'}</button></td></tr>`,
        )
        .join(''),
    );
  } catch (e) {
    box.textContent = e.message;
  }
}
async function addUser(e) {
  e.preventDefault();
  try {
    await request('/api/auth/users', {
      method: 'POST',
      body: {
        username: document.getElementById('new-user-name').value,
        password: document.getElementById('new-user-password').value,
        role: document.getElementById('new-user-role').value,
      },
    });
    document.getElementById('new-user-password').value = '';
    loadUsers();
  } catch (e) {
    toast(e.message, true);
  }
}
async function toggleUser(id, active) {
  try {
    await request('/api/auth/users/' + id + '?active=' + active, { method: 'PATCH' });
    loadUsers();
  } catch (e) {
    toast(e.message, true);
  }
}
async function bootstrapAuth() {
  try {
    const r = await fetch('/api/auth/me', { credentials: 'same-origin' });
    const me = await r.json();
    if (me.authenticated) {
      AUTH = me;
      document.getElementById('auth-wall').style.display = 'none';
      document.getElementById('login-identity').textContent =
        me.username +
        ' · ' +
        { admin: 'Администратор', steward: 'Ответственный', viewer: 'Аналитик' }[me.role];
      await refresh();
    } else {
      AUTH = null;
      STATE = null;
      SETUP_REQUIRED = me.setup_required;
      document.getElementById('auth-wall').style.display = 'flex';
      document.getElementById('auth-title').textContent = me.setup_required
        ? 'Первичная настройка'
        : 'Вход в BCHKV_DATA';
      document.getElementById('auth-description').textContent = me.setup_required
        ? 'Создайте администратора. Это действие доступно только на локальном компьютере.'
        : 'Введите логин и пароль вашей учётной записи.';
      document.getElementById('auth-button').textContent = me.setup_required
        ? 'Создать администратора'
        : 'Войти';
    }
  } catch (e) {
    toast('Ошибка соединения с сервером: ' + e.message, true);
  }
}
async function submitAuth(e) {
  e.preventDefault();
  const error = document.getElementById('auth-error');
  error.style.display = 'none';
  try {
    const r = await fetch(SETUP_REQUIRED ? '/api/auth/setup' : '/api/auth/login', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        username: document.getElementById('auth-username').value,
        password: document.getElementById('auth-password').value,
      }),
    });
    const d = await r.json();
    if (!r.ok) throw Error(d.detail || 'Ошибка входа');
    document.getElementById('auth-password').value = '';
    await bootstrapAuth();
  } catch (e) {
    error.textContent = e.message;
    error.style.display = 'block';
  }
}
async function logoutNow() {
  try {
    await fetch('/api/auth/logout', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-CSRF-Token': AUTH?.csrf_token || '' },
    });
  } finally {
    AUTH = null;
    await bootstrapAuth();
  }
}
// Рендер раздела и подключение обработчиков для текущего экрана.
function render() {
  if (!STATE) return;
  const sectionNames = {
    overview: 'Сводка',
    upload: 'Импорт данных',
    datasets: 'Каталог наборов',
    rules: 'Правила качества',
    runs: 'Результаты проверок',
    lineage: 'Происхождение данных',
    incidents: 'Инциденты',
    audit: 'Журнал событий',
    transform: 'Очистка и версии',
    monitoring: 'Мониторинг',
    schedules: 'Расписания и сигналы',
    database: 'Контроль SQL и БД',
    users: 'Пользователи и доступ',
  };
  document.getElementById('location-name').textContent = sectionNames[VIEW] || 'Сводка';
  document
    .querySelectorAll('[data-view]')
    .forEach((x) => x.classList.toggle('active', x.dataset.view === VIEW));
  const f = {
    overview,
    upload,
    datasets,
    rules,
    runs,
    lineage,
    incidents,
    audit,
    transform: transformView,
    monitoring,
    schedules,
    database: databaseView,
    users: usersView,
  };
  document.getElementById('content').innerHTML = f[VIEW]();
  if (VIEW === 'datasets') populatePreview();
  if (VIEW === 'transform') {
    cleanParams();
    loadRecommendations();
  }
  if (VIEW === 'monitoring') loadTrends();
  if (VIEW === 'database') {
    loadDbDiagnostics();
    loadSqlExamples();
    loadPGBridge();
  }
  if (VIEW === 'users') loadUsers();
  if (VIEW === 'upload') {
    const drop = document.getElementById('dropzone');
    drop.addEventListener('dragover', (e) => {
      e.preventDefault();
      drop.classList.add('over');
    });
    drop.addEventListener('dragleave', () => drop.classList.remove('over'));
    drop.addEventListener('drop', (e) => {
      e.preventDefault();
      drop.classList.remove('over');
      if (e.dataTransfer.files.length) {
        const input = document.getElementById('dataset-file');
        input.files = e.dataTransfer.files;
        displayFilename();
      }
    });
  }
}
document
  .querySelectorAll('[data-view]')
  .forEach((x) => x.addEventListener('click', () => show(x.dataset.view)));
bootstrapAuth();
