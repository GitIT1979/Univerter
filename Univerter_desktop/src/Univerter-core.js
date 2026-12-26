'use strict';
/* ============================================================
   Univerter — core.js
   Входные форматы: pdf, docx, txt, md, markdown, odt,
   xls/xlsx/xlsm/csv/ods, изображения (jpg/jpeg/png/gif/bmp/webp).
   .doc, .rtf, .tiff/.tif — не поддерживаются.

   ВНИМАНИЕ: OCR инициализируется лениво на стороне локального движка.
   stopConversion прерывает HTTP-запросы к движку (AbortController) и отклоняет
   ожидающие промисы, но уже начатую страницу движок доводит сам:
   отменить чужой процесс из браузера нельзя.
   ============================================================ */

/* Константы (CONFIG, формат-правила, расширения) объявлены в Univerter-config.js.
   Он подключается раньше, и оба файла делят одну глобальную область: повторный
   `const` с тем же именем — SyntaxError на весь файл. Не дублировать. */

if (typeof pdfjsLib !== 'undefined') {
  pdfjsLib.GlobalWorkerOptions.workerSrc = `${PDFJS_BASE}/pdf.worker.min.js`;
}

const $ = (id) => document.getElementById(id);
const fileInput = $('fileInput');
const folderInput = $('folderInput');
const fileList = $('fileList');
const dropZone = $('dropZone');
const modeOptions = document.querySelectorAll('.mode-option');
const currentModeEl = $('currentMode');
const convertBtn = $('convertBtn');
const stopBtn = $('stopBtn');
const overallProgress = $('overallProgress');
const progressBarFill = $('progressBarFill');
const progressPercent = $('progressPercent');
const progressDone = $('progressDone');
const progressTotal = $('progressTotal');
const progressTitle = $('progressTitle');
const progressCurrentFile = $('progressCurrentFile');
const renameFilesCheckbox = $('renameFiles');
const fallbackModeCheckbox = $('fallbackMode');
const templateInput = $('template');
const skipSelectedBtn = $('skipSelectedBtn');
const restoreSelectedBtn = $('restoreSelectedBtn');

let allFiles = [];
let filesToProcess = [];
let convertedFiles = [];
let isProcessing = false;
let stopRequested = false;
let rebuildSeq = 0;
/* Ручная выборка строк в очереди: клик — одна, Ctrl+клик — добавить/убрать,
   Shift+клик — диапазон от «якоря». Пропущенные (skipped) не конвертируются. */
const selectedRows = new Set();
let selectionAnchor = null;
const stopWaiters = new Set();

const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const clamp = (v, min, max) => Math.max(min, Math.min(max, v));

function escapeHtml(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
function xmlEscape(s) {
  return String(s)
    .replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F]/g, '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&apos;');
}
function sanitizeFileName(name) {
  let clean = String(name).replace(/[\\/:*?"<>|\u0000-\u001F]/g, '_').replace(/^\.+|\s+$/g, '').trim();
  clean = clean.replace(/[\s.]+(\.[^.]+)$/, '$1');
  if (/^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?=\.|$)/i.test(clean)) clean = '_' + clean;
  const full = clean || 'file';
  if (full.length <= 150) return full;
  const ext = (/(\.[A-Za-z0-9]{1,8})$/.exec(full) || ['', ''])[1];   // расширение не режем
  return full.slice(0, 150 - ext.length) + ext;
}
function formatBytes(n) {
  if (!n && n !== 0) return 'неизвестно';
  if (n < 1024) return n + ' Б';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' КБ';
  return (n / 1048576).toFixed(1) + ' МБ';
}
function releaseCanvas(c) { if (c) { c.width = 0; c.height = 0; } }
function requireLib(cond, name) { if (!cond) throw new Error(`Библиотека ${name} не загружена`); }
function throwIfStopped() { if (stopRequested) throw new Error('Остановлено пользователем'); }
/* Промис отклоняется сразу при нажатии «Остановить» (ожидающий запрос
   к движку распознавания не должен висеть до таймаута). */
function rejectOnStop(promise) {
  return new Promise((resolve, reject) => {
    if (stopRequested) return reject(new Error('Остановлено пользователем'));
    const w = () => reject(new Error('Остановлено пользователем'));
    stopWaiters.add(w);
    promise.then(resolve, reject).finally(() => stopWaiters.delete(w));
  });
}
function showNotice(text, kind = 'ok') {
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.setAttribute('role', 'status');
  el.textContent = text;
  let box = document.getElementById('toastBox');
  if (!box) { box = document.createElement('div'); box.id = 'toastBox'; document.body.appendChild(box); }
  box.appendChild(el);
  const close = () => el.remove();
  el.addEventListener('click', close);
  setTimeout(close, 9000);
}
function setModeLocked(locked) {
  document.querySelectorAll('input[name="targetFormat"]').forEach(r => { r.disabled = locked; });
  document.querySelectorAll('.mode-option').forEach(o => o.classList.toggle('locked', locked));
}

function withTimeout(promise, ms, label) {
  let timer;
  return Promise.race([
    promise.finally(() => clearTimeout(timer)),
    new Promise((_, rej) => { timer = setTimeout(() => rej(new Error(`timeout: ${label}`)), ms); })
  ]);
}

/* Запросы к локальному движку: прерываются по таймауту и по кнопке «Остановить».
   Раньше таймаут только проигрывал гонку, а сам запрос продолжал занимать
   движок (OCR сериализован на сервере), и следующая конвертация стояла в очереди. */
const activeRequests = new Set();
function abortActiveRequests() {
  for (const ctl of activeRequests) { try { ctl.abort(); } catch (e) { /* уже завершён */ } }
  activeRequests.clear();
}
async function fetchAbortable(url, options, ms, label) {
  const ctl = new AbortController();
  activeRequests.add(ctl);
  const timer = setTimeout(() => ctl.abort(), ms);
  try {
    return await fetch(url, Object.assign({}, options, { signal: ctl.signal }));
  } catch (e) {
    if (stopRequested) throw new Error('Остановлено пользователем');
    if (e && e.name === 'AbortError') throw new Error(`timeout: ${label}`);
    throw e;
  } finally {
    clearTimeout(timer);
    activeRequests.delete(ctl);
  }
}

function canvasToBlob(canvas, type = 'image/png', quality) {
  return new Promise((resolve, reject) => {
    canvas.toBlob(b => (b && b.size > 0) ? resolve(b) : reject(new Error('Не удалось получить изображение')), type, quality);
  });
}

/* ============================================================
   Проверка читаемости текста (не считаем пробелы)
   ============================================================ */
function isTextReadable(text) {
  if (!text) return false;
  const visible = text.replace(/\s/g, '');
  if (visible.length < 10) return false;
  const readable = (text.match(/[\p{L}\p{N}]/gu) || []).length;
  const garbage  = (text.match(/[\x00-\x08\x0B\x0C\x0E-\x1F]/g) || []).length;
  return (readable / visible.length > 0.5) && (garbage / text.length < 0.1);
}

function getExtension(filename) {
  const lastDot = String(filename).lastIndexOf('.');
  if (lastDot <= 0) return '';
  const ext = filename.substring(lastDot + 1).toLowerCase();
  return KNOWN_EXTENSIONS.has(ext) ? ext : '';
}
function getBaseName(filename) {
  const ext = getExtension(filename);
  return ext ? filename.substring(0, filename.length - ext.length - 1) : filename;
}

/* MIME → расширение. Записи для doc/rtf/tiff/tif удалены. */
function getExtensionFromMime(mimeType) {
  if (!mimeType) return '';
  const mimeMap = {
    'application/pdf': 'pdf',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'docx',
    'text/plain': 'txt', 'text/markdown': 'md', 'text/csv': 'csv',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': 'xlsx',
    'application/vnd.ms-excel': 'xls',
    'image/jpeg': 'jpg', 'image/png': 'png', 'image/gif': 'gif',
    'image/bmp': 'bmp', 'image/webp': 'webp'
  };
  return mimeMap[mimeType.split(';')[0].trim().toLowerCase()] || '';
}
function detectFileType(file) {
  return getExtension(file.name) || getExtensionFromMime(file.type) || file._sniffedExt || '';
}

/* ============================================================
   Сниффинг по сигнатуре. doc/rtf — удалены.
   OOXML (docx/xlsx) по ZIP-сигнатуре: сначала эвристика по первым
   4 КБ (без JSZip), затем точная проверка через JSZip, если доступен.
   ============================================================ */
async function sniffExtension(file) {
  try {
    const buf = new Uint8Array(await file.slice(0, 32).arrayBuffer());
    const s = String.fromCharCode(...buf);
    if (s.startsWith('%PDF-')) return 'pdf';
    if (buf[0] === 0x89 && s.startsWith('\x89PNG')) return 'png';
    if (buf[0] === 0xFF && buf[1] === 0xD8) return 'jpg';
    if (s.startsWith('GIF8')) return 'gif';
    if (buf[0] === 0x42 && buf[1] === 0x4D && [12, 40, 52, 56, 64, 108, 124].includes(buf[14]) && !buf[15] && !buf[16] && !buf[17]) return 'bmp';
    if (s.startsWith('RIFF') && s.substring(8, 12) === 'WEBP') return 'webp';

    if (buf[0] === 0x50 && buf[1] === 0x4B && buf[2] === 0x03 && buf[3] === 0x04) {
      // Эвристика по первым 4 КБ — не требует JSZip
      try {
        const head = new Uint8Array(await file.slice(0, 4096).arrayBuffer());
        const str = new TextDecoder('latin1').decode(head);
        if (str.includes('[Content_Types].xml')) {
          if (str.includes('word/')) return 'docx';
          if (str.includes('xl/')) return 'xlsx';
        }
      } catch (e) {}
      // Точная проверка через JSZip — если библиотека уже доступна
      if (typeof JSZip !== 'undefined') {
        try {
          const arr = await file.arrayBuffer();
          const z = await JSZip.loadAsync(arr);
          if (z.file('word/document.xml')) return 'docx';
          if (z.file('xl/workbook.xml')) return 'xlsx';
        } catch (e) {}
      }
    }
  } catch (e) {}
  return '';
}

function hasMeaningfulName(filename) {
  const baseName = getBaseName(filename);
  const lower = baseName.toLowerCase().trim();
  if (baseName.length < 3) return false;
  if (/^\d+$/.test(baseName)) return false;
  if (!/\p{L}/u.test(baseName)) return false;
  /* «Автоматические» имена, которые дают камеры, сканеры, мессенджеры и Windows/macOS.
     Слово + только цифры/даты/время/«(1)»/«копия» — автоматическое;
     любое другое слово после него («Скан договора», «Фото с отпуска») делает имя осмысленным. */
  const esc = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const AUTO_WORDS = [
    // латиница: камеры, сканеры, скриншоты
    'img', 'dsc', 'dscn', 'dscf', 'imag', 'pxl', 'mvimg', 'image', 'photo', 'picture',
    'scan', 'scanned', 'screenshot', 'screen shot', 'document', 'file', 'untitled', 'noname',
    'new document', 'new file',
    // кириллица
    'снимок экрана', 'скриншот', 'скрин', 'скан', 'сканы', 'сканирование', 'изображение',
    'картинка', 'фото', 'фотография', 'документ', 'файл', 'безымянный', 'без названия',
    'без имени', 'новый документ', 'новый текстовый документ', 'новый файл', 'новое изображение'
  ];
  const NEED_NUMBER = ['книга', 'презентация', 'лист', 'копия', 'book', 'presentation', 'sheet', 'copy']; // «Книга1», «Презентация2»
  const TAIL = '(?:[\\s_\\-.:()@\\d]|\\s(?:в|at)\\s|копия|copy)*';
  const autoPatterns = [
    new RegExp('^(?:' + AUTO_WORDS.map(esc).join('|') + ')' + TAIL + '$', 'i'),
    new RegExp('^(?:' + NEED_NUMBER.map(esc).join('|') + ')[\\s_\\-.]*\\d' + TAIL + '$', 'i'),
    /^img[_-]?e\d+$/i,                                   // IMG_E1234 (iPhone, отредактировано)
    /^(?:img|vid|ptt|aud)-\d{8}-wa\d+$/i,                // IMG-20240101-WA0001 (WhatsApp)
    /^p\d{6,}$/i,                                        // P1010001 (камеры)
    /^screenshot[_\s-]?\d[\d_\-\s.:]*(?:_[a-z.]+)?$/i,   // Screenshot_20240101-123456_Chrome
    /^whatsapp[\s_-]*(image|video|audio|document)/i,
    /^telegram[_-]?\d+/i,
    /^(?:новый\s+)?(?:документ|лист|презентация)\s+microsoft\s+(?:word|excel|powerpoint)[\s_\-.:()\d]*$/i,
    /^microsoft\s+(?:word|excel|powerpoint)\s*-\s*(?:document|документ|book|книга|presentation|презентация)\d*$/i,
    /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}/i,              // UUID
    /^[a-z0-9]{20,}$/i                                    // длинные хеши
  ];
  for (const p of autoPatterns) if (p.test(lower)) return false;
  if (/[^\u0000-\u007F]/.test(baseName) && /\p{L}/u.test(baseName)) return true;
  const words = baseName.split(/[\s_\-.]+/).filter(w => w.length >= 2);
  if (words.length >= 2) return true;
  return /^[a-zA-Z]{4,}$/.test(baseName);
}

/* ============================================================
   Осмысленное имя по содержимому (для автоимён вроде IMG_1234, scan001)
   ============================================================ */
const TITLE_MAX_CHARS = 60;
const DOC_TEXT_MAX = 20000;   // сколько символов текста анализируем

/* Строка из ЗАГЛАВНЫХ → обычный регистр; известные аббревиатуры (ООО, ИНН, АО…) остаются заглавными. */
const CAPS_ABBR = new Set(['ооо', 'зао', 'пао', 'оао', 'ао', 'ип', 'нко', 'инн', 'кпп', 'огрн', 'огрнип', 'бик', 'рф', 'ссср', 'фио',
  'гост', 'снип', 'снилс', 'ндс', 'тз', 'фз', 'сша', 'ес', 'жкх', 'тсж', 'мфц', 'дтп', 'егрн', 'егрюл', 'птс', 'стс', 'ттн', 'упд',
  'llc', 'inc', 'ltd', 'usa', 'uk', 'eu', 'vat', 'pdf', 'ceo', 'gmbh', 'iso']);
function fixCaps(line, capFirst) {
  const lets = line.match(/\p{L}/gu) || [];
  if (!lets.length || lets.filter(ch => /\p{Ll}/u.test(ch)).length / lets.length > 0.15) return line;   // обычный/смешанный регистр — не трогаем
  let capNext = capFirst;
  return line.split(' ').map(tok => {
    const letters = (tok.match(/\p{L}/gu) || []).length;
    if (!letters) return tok;
    const bare = tok.toLowerCase().replace(/[^\p{L}]/gu, '');
    if (CAPS_ABBR.has(bare) || /\d/.test(tok)) return tok;           // известная аббревиатура (ООО, ИНН) или токен с цифрами («45-К»)
    let out = tok.toLowerCase();
    if (capNext) { out = out.replace(/\p{L}/u, ch => ch.toUpperCase()); capNext = false; }
    return out;
  }).join(' ');
}

/* ---------- служебное: границы слов для кириллицы (\b в JS её не понимает) ---------- */
const BL = '(?<![\\p{L}\\d])', BR = '(?![\\p{L}\\d])';
function mkRe(src, flags) {
  const full = src.replace(/\^\^/g, BL).replace(/\$\$/g, BR);
  try { return new RegExp(full, flags); }
  catch (e) { return new RegExp(src.replace(/\^\^|\$\$/g, ''), flags.replace('u', '')); }   // старый браузер без lookbehind
}
const cap1 = s => s.charAt(0).toUpperCase() + s.slice(1);
const GENERIC_TITLE = /^(?:document\s*\d*|документ\s*\d*|microsoft word.*|untitled|без названия|новый документ.*|title|заголовок)$/i;

/* Строка — продолжение заголовка («… СПРАВКА» → «о доходах…»): начинается со строчной буквы или «№» */
const isContinuation = l => !!l && /^(?:\p{Ll}|№)/u.test(l);
const isAllCaps = l => !/\p{Ll}/u.test(l) && (l.match(/\p{L}/gu) || []).length >= 3;

function cleanLine(line) {
  return String(line).replace(/^[\s#>*\-–—_•·|]+/, '').replace(/[*_`|]+/g, ' ').replace(/\s+/g, ' ').trim();
}
function isJunkLine(line) {
  if (!line) return true;
  if (/^(?:страница|page|стр\.?)\s*\d+$/i.test(line)) return true;          // наши «## Страница N» и номера страниц
  const letters = (line.match(/\p{L}/gu) || []).length;
  if (letters < 3) return true;                                              // номера, даты, линии
  if (letters / line.length < 0.5) return true;                              // цифровые таблицы, мусор OCR
  if (/^(?:https?:\/\/|www\.)\S+$/i.test(line) || /^\S+@\S+\.\S+$/.test(line)) return true;
  return false;
}

/* Первая «похожая на заголовок» строка текста (запасной вариант и очистка заголовка). */
function titleFromText(text) {
  if (!text) return '';
  const cands = [];
  for (const raw of String(text).replace(/\r/g, '').split('\n')) {
    const line = cleanLine(raw);
    if (isJunkLine(line)) continue;
    cands.push(line);
    if (cands.length >= 3) break;
  }
  if (!cands.length) return '';
  let title = fixCaps(cands[0], true);
  // короткая первая строка («ДОГОВОР») + её продолжение («№ 15 аренды помещения»)
  if (cands[1] && isContinuation(cands[1]) && (cands[0].length <= 14 || isAllCaps(cands[0]))) title += ' ' + fixCaps(cands[1], false);
  title = title.replace(/(\d)\s*\/\s*(\d)/g, '$1-$2').replace(/[\\/:*?"<>|]+/g, ' ').replace(/\s+/g, ' ').trim();   // «7/24» → «7-24»; недопустимые для имени символы убираем
  if (title.length > TITLE_MAX_CHARS) {
    title = title.slice(0, TITLE_MAX_CHARS);
    const sp = title.lastIndexOf(' ');
    if (sp > 20) title = title.slice(0, sp);
  }
  return title.replace(/[\s.,;:–—\-_]+$/, '');
}

function decodeXmlText(s) {
  return s.replace(/&#(\d+);/g, (m, d) => String.fromCodePoint(+d))
          .replace(/&#x([0-9a-f]+);/gi, (m, h) => String.fromCodePoint(parseInt(h, 16)))
          .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&quot;/g, '"').replace(/&apos;/g, "'").replace(/&amp;/g, '&');
}

/* DOCX: текст всех абзацев (до maxChars) */
function docxXmlToText(docXml, maxChars) {
  const out = [];
  let len = 0;
  for (const p of docXml.split('</w:p>')) {
    const parts = p.match(/<w:t(?:\s[^>]*)?>[^<]*<\/w:t>|<w:tab\/>/g) || [];
    const s = decodeXmlText(parts.map(x => (x === '<w:tab/>' ? ' ' : x.replace(/<[^>]+>/g, ''))).join(''));
    if (!s.trim()) continue;
    out.push(s);
    len += s.length + 1;
    if (len >= maxChars) break;
  }
  return out.join('\n').slice(0, maxChars);
}

/* Таблица: строка-заголовок из одной ячейки → имя листа → первые ячейки шапки */
function titleFromRows(rows, sheetName) {
  const cellsOf = r => (r || []).map(x => String(x == null ? '' : x).trim()).filter(Boolean);
  const first = cellsOf((rows || [])[0]);
  if (first.length === 1 && (first[0].match(/\p{L}/gu) || []).length >= 4) {
    const t = titleFromText(first[0]); if (t) return t;
  }
  if (sheetName && !/^(?:лист|sheet|таблица|table)\s*\d*$/i.test(String(sheetName).trim())) {
    const t = titleFromText(String(sheetName)); if (t) return t;
  }
  return titleFromText(first.filter(s => /\p{L}/u.test(s)).slice(0, 3).join(' '));
}

/* ============================================================
   Даты
   ============================================================ */
const MONTH_RU = { 'янв': 1, 'фев': 2, 'мар': 3, 'апр': 4, 'мая': 5, 'май': 5, 'июн': 6, 'июл': 7, 'авг': 8, 'сен': 9, 'окт': 10, 'ноя': 11, 'дек': 12 };
const MONTH_EN = { jan: 1, feb: 2, mar: 3, apr: 4, may: 5, jun: 6, jul: 7, aug: 8, sep: 9, oct: 10, nov: 11, dec: 12 };

function validYMD(y, m, d) {
  const now = new Date().getFullYear();
  if (y < 1990 || y > now + 1 || m < 1 || m > 12 || d < 1) return false;
  return d <= new Date(y, m, 0).getDate();
}

/* Все даты в тексте: 12.03.2024, 2024-03-12, «12» марта 2024 г., March 12, 2024 (и OCR-опечатки О→0) */
function findDates(text) {
  const out = [];
  const digitBefore = i => i > 0 && /[\d.\/-]/.test(text[i - 1]);
  const fix = s => +String(s).replace(/[OОоo]/g, '0');
  const add = (m, y, mo, d) => { if (validYMD(y, mo, d)) out.push({ y, mo, d, index: m.index, end: m.index + m[0].length, raw: m[0] }); };
  let m, re;

  re = /([0-3OО]?[\dOО])[.\/-]([01OО]?[\dOО])[.\/-](\d{4}|\d{2})(?!\d)/g;
  while ((m = re.exec(text))) {
    if (digitBefore(m.index)) continue;
    let y = fix(m[3]); if (m[3].length === 2) y += 2000;
    const before = out.length;
    add(m, y, fix(m[2]), fix(m[1]));
    if (m[3].length === 2 && out.length > before) out[out.length - 1].twoDigit = true;   // «12.03.24»: легко спутать с номером пункта
  }
  re = /(\d{4})-(\d{2})-(\d{2})(?!\d)/g;
  while ((m = re.exec(text))) { if (!digitBefore(m.index)) add(m, +m[1], +m[2], +m[3]); }

  re = /([0-3]?\d)\s*[»"”]?\s*(янв|фев|мар|апр|ма[йя]|июн|июл|авг|сен|окт|ноя|дек)[а-яё]*\.?\s+(\d{4})/gi;
  while ((m = re.exec(text))) { if (!digitBefore(m.index)) add(m, +m[3], MONTH_RU[m[2].toLowerCase()], +m[1]); }

  re = /(\d{1,2})(?:st|nd|rd|th)?\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?,?\s+(\d{4})/gi;
  while ((m = re.exec(text))) { if (!digitBefore(m.index)) add(m, +m[3], MONTH_EN[m[2].toLowerCase()], +m[1]); }
  re = /(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})/gi;
  while ((m = re.exec(text))) { add(m, +m[3], MONTH_EN[m[1].toLowerCase()], +m[2]); }

  out.sort((a, b) => a.index - b.index);
  return out.filter((d, i) => !i || d.index !== out[i - 1].index);
}

/* Дата документа: «от …», «дата: …», «г. Москва, …» в начале; не срок, не дата рождения; «с … по …» → период */
function pickDocDate(text, typeKey) {
  const dates = findDates(text.slice(0, 6000));
  if (!dates.length) return null;
  const pad = n => String(n).padStart(2, '0');
  const iso = d => `${d.y}-${pad(d.mo)}-${pad(d.d)}`;

  const periodWanted = ['statement', 'report', 'act'].includes(typeKey) || /за\s+период|сверк/i.test(text.slice(0, 1500));
  if (periodWanted) {
    for (let i = 0; i + 1 < dates.length; i++) {
      const a = dates[i], b = dates[i + 1];
      if (a.index > 1500) break;
      const between = text.slice(a.end, b.index);
      const pre = text.slice(Math.max(0, a.index - 8), a.index);
      if (/^\s*(?:по|[-–—]|to)\s*$/i.test(between) && /(?:^|[\s(])(?:с|from)\s*[«"“]?\s*$/i.test(pre)) {
        const last = new Date(a.y, a.mo, 0).getDate();
        if (a.y === b.y && a.mo === b.mo && a.d === 1 && b.d === last) return { iso: `${a.y}-${pad(a.mo)}`, why: 'отчётный месяц' };
        if (a.y === b.y && a.mo === 1 && a.d === 1 && b.mo === 12 && b.d === 31) return { iso: String(a.y), why: 'отчётный год' };
        if (a.y === b.y && a.d === 1 && b.d === new Date(b.y, b.mo, 0).getDate() && b.mo - a.mo === 2 && a.mo % 3 === 1) return { iso: `${a.y}-Q${(a.mo - 1) / 3 + 1}`, why: 'отчётный квартал' };
        return { iso: iso(a) + '_' + iso(b), why: 'период' };
      }
    }
  }

  const KEY = /(?:^|[\s(])(?:от|дата|date|dated|датирован[а-я]*|составлен[а-я]*|на\s+дату|г\.[^\n]{0,25}|№\s*[\p{L}\d\-\/._]+\s+от)\s*[:.,]?\s*[«"“]?\s*$/iu;
  const NEG = /(?:^|[\s(])(?:до|по|не\s+позднее|срок[^\n]{0,20}|действует\s+до|valid\s+until|due(?:\s+date)?|expires?|until|рожд[а-я]*|born|birth[^\n]{0,10}|дата\s+рождения|верси[яи]|version|ver|гост|iso|пункт|раздел|п|стр)\s*[:.,]?\s*[«"“]?\s*$/iu;
  let best = null;
  for (const d of dates) {
    const before = text.slice(Math.max(0, d.index - 45), d.index).toLowerCase();
    let s = 1, why = 'в начале документа';
    s += d.index < 800 ? 4 : d.index < 2000 ? 2 : 0;
    const key = KEY.test(before);
    if (d.twoDigit && !key) {                                         // двузначный год: только рядом с «от/дата» или отдельной строкой («12.03.24 14:35»)
      const rest = text.slice(d.end).split('\n')[0];
      if (!/^\s*(?:г\.?|года)?\s*(?:\d{1,2}:\d{2}.*)?$/i.test(rest)) continue;   // «5.12.10 Порядок расчётов» — это номер пункта
    }
    if (key) { s += 5; why = 'рядом со словом «от» / «дата»'; }
    if (NEG.test(before)) s -= 6;                                   // срок, дата рождения
    if (!best || s > best.s) best = { s, d, why };
  }
  if (!best || best.s < 4) return null;
  return { iso: iso(best.d), why: best.why };
}

/* Убирает из названия даты (они выносятся в начало имени) */
function stripDates(s) {
  const ds = findDates(s);
  for (const d of ds.reverse()) {
    let a = d.index, b = d.end;
    const pre = s.slice(0, a).match(/(?:\s|^)(?:от|на|за|с|по|до|dated?|of)\s*[«"“]?\s*$/i);
    if (pre) a -= pre[0].length;
    const post = s.slice(b).match(/^\s*(?:года|г\.?)(?=\s|$|[,.;])/i);
    if (post) b += post[0].length;
    s = s.slice(0, a) + ' ' + s.slice(b);
  }
  return s.replace(/\s+/g, ' ').replace(/\s+([,.;:])/g, '$1').trim();
}

/* ============================================================
   Типы документов: слова-признаки по ВСЕМУ тексту (в начале — вес выше)
   ============================================================ */
const DOC_TYPES = [];
function defType(key, label, stemSrc, kws, opts) {
  opts = opts || {};
  DOC_TYPES.push({
    key, label,
    stem: mkRe(stemSrc, 'iu'),
    kw: kws.map(([s, w]) => [mkRe(s, 'giu'), w]),
    sub: opts.sub ? mkRe(opts.sub, 'iu') : null,
    numbered: !!opts.numbered, person: !!opts.person, orgs: opts.orgs !== false
  });
}
defType('contract', 'Договор', 'договор|контракт|соглашени',
  [['договор', 3], ['именуем[а-яё]*\\s+(?:в\\s+дальнейшем|далее)', 5], ['предмет\\s+договора', 5], ['подписи\\s+сторон|реквизиты\\s+сторон', 4], ['^^(?:agreement|contract)$$', 2]],
  { numbered: true, sub: 'договор\\s+(?:возмездного\\s+оказания\\s+услуг|оказания\\s+услуг|купли[-\\s]продажи|субаренды|аренды|поставки|подряда|займа|найма|дарения|хранения|перевозки|трудовой)' });
defType('invoice', 'Счёт', 'сч[её]т|invoice',
  [['сч[её]т\\s+на\\s+оплату', 7], ['сч[её]т\\s*(?:№|no\\.?\\s*\\d)', 4], ['назначение\\s+платежа', 2], ['^^invoice$$', 5], ['итого\\s+к\\s+оплате', 3], ['к\\s+оплате', 1]],
  { numbered: true, sub: 'сч[её]т\\s+на\\s+оплату' });
defType('upd', 'Счёт-фактура', 'сч[её]т-фактур|^^упд$$',
  [['сч[её]т-фактура', 8], ['универсальный\\s+передаточный\\s+документ', 8], ['^^упд$$', 5]], { numbered: true });
defType('act', 'Акт', '^^акт$$',
  [['^^акт$$\\s+(?:выполненных|оказанных|сверки|при[её]ма|осмотра|сдачи|списания)', 8], ['^^акт$$\\s*(?:№|no\\.?\\s*\\d)', 5], ['^^акт$$', 2]],
  { numbered: true, sub: '^^акт$$\\s+(?:выполненных\\s+работ|оказанных\\s+услуг|сверки(?:\\s+взаиморасч[её]тов)?|при[её]ма[-\\s]передачи|осмотра|сдачи[-\\s]при[её]мки|списания)' });
defType('waybill', 'Товарная накладная', 'накладн|^^ттн$$|торг-?12',
  [['товарная\\s+накладная|торг-?12', 9], ['транспортная\\s+накладная|^^ттн$$', 8], ['накладная', 3]],
  { numbered: true, sub: 'товарная\\s+накладная|транспортная\\s+накладная' });
defType('receipt', 'Чек', 'чек|квитанци|receipt',
  [['кассовый\\s+чек', 9], ['фискальн|^^ккт$$|^^фн$$|^^фпд$$|^^фд$$', 3], ['квитанци', 6], ['^^чек$$', 3], ['^^receipt$$', 5]],
  { sub: 'кассовый\\s+чек|квитанци[яи](?:\\s+об\\s+оплате)?|^^чек$$' });
defType('payment', 'Платёжное поручение', 'плат[её]жн',
  [['плат[её]жное\\s+поручение', 9], ['плательщик', 2], ['получатель', 1]], { numbered: true });
defType('certificate', 'Справка', 'справк',
  [['справка', 6], ['дана\\s+(?:настоящая|в\\s+том)', 5], ['2-?ндфл', 5], ['выдана', 1]],
  { numbered: true, person: true, sub: 'справка\\s+(?:о|об|с)\\s+[а-яё]{3,}(?:\\s+[а-яё]{4,})?' });
defType('application', 'Заявление', 'заявлени',
  [['заявление', 7], ['прошу\\s+(?:вас\\s+)?(?:принять|предоставить|выдать|считать|разрешить|рассмотреть)', 5]],
  { person: true, orgs: false, sub: 'заявление\\s+(?:о|об|на)\\s+[а-яё]{3,}(?:\\s+[а-яё]{4,})?' });
defType('order', 'Приказ', 'приказ|распоряжен',
  [['приказ', 5], ['приказываю', 6], ['распоряжение', 5]],
  { numbered: true, sub: 'приказ\\s+(?:о|об)\\s+[а-яё]{3,}(?:\\s+[а-яё]{4,})?' });
defType('minutes', 'Протокол', 'протокол',
  [['протокол', 6], ['повестка\\s+дня', 4], ['слушали|постановили|решили', 3]], { numbered: true });
defType('claim', 'Претензия', 'претензи', [['претензи', 7], ['требу(?:ю|ем)', 2]], { numbered: true });
defType('letter', 'Письмо', 'письм',
  [['с\\s+уважением', 3], ['^^уважаем', 6], ['уважаем[а-яё]*', 3], ['^^исх$$\\.?\\s*(?:№|no)', 3], ['письмо', 3]], { numbered: true });
defType('decision', 'Постановление', 'постановлени',
  [['^^постановление$$', 7], ['постановил(?:а|и)?', 7], ['постановляю', 7], ['руководствуясь\\s+ст', 4]], { numbered: true });
defType('notice', 'Уведомление', 'сообщени|уведомлени',
  [['сообщение', 6], ['уведомлени', 6], ['уведомля(?:ем|ю|ет|или)', 4], ['настоящим\\s*,?\\s*уведомля', 5], ['о\\s+чрезвычайном\\s+происшествии', 6]],
  { numbered: true, sub: 'сообщени[ея]\\s+о\\s+[а-яё]{3,}(?:\\s+[а-яё]{4,})?' });
defType('poa', 'Доверенность', 'доверенност', [['доверенность', 8], ['доверяю', 5]], { numbered: true, person: true });
defType('resume', 'Резюме', 'резюме|^^cv$$|resume',
  [['резюме', 8], ['опыт\\s+работы', 4], ['образование', 2], ['(?:ключевые\\s+)?навыки', 2], ['curriculum\\s+vitae|^^resume$$|^^cv$$', 6], ['work\\s+experience|^^skills$$|^^education$$', 2]],
  { person: true, orgs: false });
defType('offer', 'Коммерческое предложение', 'предложени|смет|прайс',
  [['коммерческое\\s+предложение', 8], ['^^смета$$', 6], ['прайс-?лист', 6], ['^^кп$$', 2]],
  { sub: 'коммерческое\\s+предложение|смета(?:\\s+на\\s+[а-яё]{4,}(?:\\s+[а-яё]{4,})?)?|прайс-?лист' });
defType('statement', 'Выписка', 'выписк|statement',
  [['выписка', 7], ['остаток\\s+на\\s+(?:начало|конец)', 3], ['^^statement$$', 3]],
  { sub: 'выписка\\s+(?:из|по)\\s+[а-яё]{3,}(?:\\s+[а-яё]{4,})?' });
defType('instruction', 'Инструкция', 'инструкци|руководств|manual|guide',
  [['инструкци', 6], ['руководство\\s+(?:по|пользователя)', 6], ['^^manual$$|user\\s+guide', 5]], { orgs: false });
defType('regulation', 'Положение', 'положени|регламент|политик|правила|policy',
  [['^^положение$$', 5], ['регламент', 6], ['политика', 5], ['правила', 3], ['^^policy$$', 5]],
  { sub: '(?:положение|регламент|политика|правила)\\s+(?:о|об|по)\\s+[а-яё]{3,}(?:\\s+[а-яё]{4,})?' });
defType('report', 'Отчёт', 'отч[её]т|report|доклад|анализ|рапорт|донесени',
  [['отч[её]т', 5], ['^^report$$', 4], ['^^доклад$$', 4], ['анализ', 2], ['^^рапорт$$', 6], ['^^донесение', 6], ['докладыва(?:ю|ем)', 3]],
  { numbered: true, sub: 'отч[её]т\\s+(?:о|об|по|за)\\s+[а-яё0-9]{2,}(?:\\s+[а-яё0-9]{3,})?|(?:рапорт|донесение)\\s+(?:о|об)\\s+[а-яё]{3,}(?:\\s+[а-яё]{4,})?(?:\\s+[а-яё]{4,})?' });
defType('diploma', 'Сертификат', 'сертификат|диплом|свидетельств|удостоверени|certificate',
  [['сертификат', 6], ['диплом', 6], ['свидетельство', 6], ['удостоверение', 6], ['^^certificate$$', 5]],
  { numbered: true, person: true, sub: '(?:сертификат|диплом|свидетельство|удостоверение)(?:\\s+(?:о|об|на)\\s+[а-яё]{3,}(?:\\s+[а-яё]{4,})?)?' });

const ANY_TYPE_STEM = new RegExp(DOC_TYPES.map(t => t.stem.source).join('|'), 'iu');
const STEM_AT_START = new RegExp('^(?:' + DOC_TYPES.map(t => t.stem.source).join('|') + ')', 'iu');

/* Тип документа по совокупности признаков во всём тексте */
function classifyDocument(text) {
  const head = text.slice(0, 500);
  const scored = DOC_TYPES.map(t => {
    let s = 0;
    for (const [re, w] of t.kw) {
      const all = (text.match(re) || []).length;
      const inHead = (head.match(re) || []).length;
      s += Math.min(all, 4) * w + Math.min(inHead, 3) * w * 1.5;
    }
    return { t, score: s };
  }).sort((a, b) => b.score - a.score);
  const best = scored[0], second = scored[1];
  if (!best || best.score < 9) return null;
  const confident = best.score >= 12 && best.score >= second.score * 1.4;
  return { t: best.t, score: best.score, confident };
}

function typeLabel(type, text) {
  if (type.t.sub) {
    const m = type.t.sub.exec(text.slice(0, 3000));
    if (m) return cap1(m[0].toLowerCase().replace(/\s+/g, ' ').trim());
  }
  return type.t.label;
}

/* № документа: ближе к слову-типу, иначе первый в начале */
function extractNumber(text, type) {
  const head = text.slice(0, 1200);
  const re = /(?:№|N[оo°]\.?|No\.?|#)\s*([\p{L}\d][\p{L}\d\-/._]{0,19})/giu;
  let m, first = '';
  while ((m = re.exec(head))) {
    const tok = m[1].replace(/[._\-/]+$/, '');
    if (!/\d/.test(tok)) continue;
    if (findDates(tok).length || /^\d{1,2}[./]\d{1,2}[./]\d{2,4}$/.test(tok)) continue;
    const ctx = head.slice(Math.max(0, m.index - 40), m.index);
    if (type.t.stem.test(ctx)) return tok.replace(/\//g, '-');
    if (!first) first = tok.replace(/\//g, '-');
  }
  return first;
}

/* Стороны: ООО «Ромашка», ИП Иванов, Acme LLC (до двух) */
function extractParties(text) {
  const head = text.slice(0, 3000), names = [], seen = new Set();
  const push = raw => {
    let n = String(raw).replace(/\s+/g, ' ').trim().replace(/[,;.]+$/, '');
    if (n.length < 2 || n.length > 40) return;
    n = fixCaps(n, true);
    const key = n.toLowerCase();
    if (!seen.has(key)) { seen.add(key); names.push(n); }
  };
  let m;
  const q = /(?:ООО|ЗАО|ПАО|ОАО|АО|НКО|МУП|ФГУП|ТСЖ|ИП|Общество\s+с\s+ограниченной\s+ответственностью|(?:Публичное\s+|Закрытое\s+|Открытое\s+)?[Аа]кционерное\s+общество|Индивидуальный\s+предприниматель)\s*[«"“]([^»"”\n]{2,40})[»"”]/g;
  while ((m = q.exec(head))) push(m[1]);
  const ip = /ИП[ \t]+([А-ЯЁ][а-яё]+(?:[ \t]+[А-ЯЁ][а-яё.]+){0,2})/g;     // только в пределах одной строки
  while ((m = ip.exec(head))) push(m[1]);
  const en = /([A-Z][A-Za-z0-9&.-]*(?:[ \t]+[A-Z][A-Za-z0-9&.-]*){0,2})[ \t]+(?:LLC|Ltd\.?|Inc\.?|GmbH|Corp\.?)/g;
  while ((m = en.exec(head))) push(m[1]);
  return names.slice(0, 2);
}

/* ФИО → «Фамилия Имя» */
function extractPerson(text) {
  const head = text.slice(0, 2500);
  const low = s => s.charAt(0) + s.slice(1).toLowerCase();
  // только именительный падеж (отчество оканчивается на -ович/-евна…): «Петрову Петру Петровичу» не берём
  let m = /([А-ЯЁ][а-яё]{2,})[ \t]+([А-ЯЁ][а-яё]{2,})[ \t]+[А-ЯЁ][а-яё]+(?:ович|евич|ьич|овна|евна|ична|инична|оглы|кызы)(?![а-яё])/.exec(head);
  if (m) return `${m[1]} ${m[2]}`;
  m = /([А-ЯЁ]{3,})[ \t]+([А-ЯЁ]{3,})[ \t]+[А-ЯЁ]+(?:ОВИЧ|ЕВИЧ|ЬИЧ|ОВНА|ЕВНА|ИЧНА|ИНИЧНА|ОГЛЫ|КЫЗЫ)(?![А-ЯЁ])/.exec(head);
  if (m) return `${low(m[1])} ${low(m[2])}`;
  return '';
}

/* ============================================================
   Заголовок: оценка строк начала текста (не бланк организации, не адрес, не «Утверждаю»)
   ============================================================ */
const LETTERHEAD = /^(?:ооо|зао|пао|оао|ао|нко|муп|фгуп|тсж|ип)(?=[\s«"“])/i;
const LETTERHEAD_BODY = /обществ\p{L}*\s+с\s+ограниченн|акционерн\p{L}*\s+обществ/iu;   // название организации, не документа
/* Заголовок на самом деле — предложение («Настоящий протокол составлен…», «Протокол предъявлен…») */
/* Заголовок на самом деле — предложение («Настоящий протокол составлен…», «Протокол предъявлен…»).
   \b для кириллицы не работает (он знает только латиницу), поэтому граница слова — lookahead. */
const SENTENCE_TITLE = /^(?:настоящ\p{L}*|данн\p{L}*|указанн\p{L}*|этот|эта|это)(?![\p{L}])|^\p{Lu}\p{Ll}+\s+\p{Ll}*(?:ен|ан|ет|ает|яет|ует|ил|ила|ило|ул|ула|али|или|тся|ться)(?![\p{L}])/iu;
const ADDRESS = /(?:^|[\s,(])(?:г\.|ул\.|пр-?т|д\.\s*\d|оф\.|тел\.?|факс|инн|кпп|огрн|р\/с|бик|индекс)(?=[\s:.,]|$)|\+7|@|www\.|(?:^|\s)\d{6}(?=[\s,])/i;
const ADDRESSEE = /^(?:утверждаю|утверждено|согласовано|приложение|генеральному|директору|руководителю|начальнику|кому|исх|вх|копия|в\s+(?:ооо|зао|пао|ао|администрацию|суд|налогов))/i;

/* Скобки и кавычки в названии должны быть парными: «… (ООО «Наш Двор» → «…»; непарная скобка
   в начале — подпись поля бланка («(подпись специалиста») → названия не остаётся */
function balanceTitle(t) {
  for (const [o, cl] of [['(', ')'], ['«', '»'], ['[', ']']]) {
    while (t.split(o).length > t.split(cl).length) t = t.slice(0, t.lastIndexOf(o));
    while (t.split(cl).length > t.split(o).length) t = t.slice(t.indexOf(cl) + 1);
  }
  t = t.replace(/\s+г\.\s*[А-ЯЁ][\p{L}-]+$/u, '');                                       // «… № 15 г. Москва» → без места подписания
  return t.replace(/^[\s.,;:–—\-_)»\]]+|[\s.,;:–—\-_(«\[]+$/g, '').trim();
}
/* Похоже ли на название документа (а не на обрывок предложения или подпись поля бланка) */
function isTitleLike(t) {
  const words = t.match(/\p{L}+/gu) || [];
  if (!words.length || words.length > 12 || !words.some(w => w.length >= 4)) return false;
  if (!/^[\p{Lu}\d«"“№]/u.test(t)) return false;                                         // «(подпись понятого)» — поле бланка, не название
  return (t.match(/,/g) || []).length <= 2;
}

/* Первое предложение длинной строки («Протокол осмотра помещения № 25. Осмотр проведён…» → «Протокол осмотра помещения № 25») */
function firstSentence(line) {
  const re = /\.\s+(?=[А-ЯЁA-Z])/g;
  let m;
  while ((m = re.exec(line))) {
    const before = line.slice(0, m.index), lastWord = before.split(/\s+/).pop();
    if (((lastWord.match(/\p{L}/gu) || []).length >= 3 || /^\d+$/.test(lastWord)) && before.length >= 8) return before;   // не «г.», «пом.» и т. п.
  }
  return line;
}

function pickHeading(text, meta, type) {
  const sc = scriptStats(text), cyrCtx = sc.cyr >= sc.lat;
  const lines = String(text).replace(/\r/g, '').split('\n').map(cleanLine)
    .map(l => stripDates(l).replace(/\s*(?:за\s+период|период|на\s+дату)\s*$/i, '').replace(/\s+г\.\s*[А-ЯЁ][\p{L}-]+\.?$/u, ''))   // без места подписания («… г. Москва»)
    .filter(l => l && !isJunkLine(l)).slice(0, 25)
    // OCR: заголовок из заглавных букв с одной ошибкой в регистре («соОБЩЕНИЕ») — всё равно заголовок
    .map(l => {
      if (!(meta && meta.ocr) || !STEM_AT_START.test(l)) return l;
      const w = /^\p{L}+/u.exec(l);
      if (!w || (w[0].match(/\p{Lu}/gu) || []).length < w[0].length * 0.6) return l;
      return w[0][0].toUpperCase() + w[0].slice(1).toLowerCase() + l.slice(w[0].length);
    });
  const cands = lines.map((line, i) => ({ line, i }));
  if (meta && meta.title) cands.unshift({ line: cleanLine(meta.title), i: -1, bonus: 3 });
  let best = null;
  for (const c of cands) {
    const line = c.line;
    let s = c.bonus || 0;
    const typeHit = ANY_TYPE_STEM.test(line);
    if (c.i === 0) s += 2; else if (c.i > 0 && c.i < 5) s += 1;
    if (typeHit) { s += 3; if (STEM_AT_START.test(line)) s += 2; }
    if (type && type.t.stem.test(line)) s += 2;
    if (!typeHit) {
      if (LETTERHEAD.test(line)) s -= 5;
      if (ADDRESS.test(line)) s -= 5;
    }
    if (ADDRESSEE.test(line) || /^от\s+[А-ЯЁ][а-яё]+/.test(line)) s -= 4;
    const digits = (line.match(/\d/g) || []).length;
    if (digits / line.length > 0.35) s -= 3;
    if (line.length > 80) s -= 2;
    if (line.length < 5) s -= 2;
    const toks = line.split(/\s+/);
    if (toks.filter(x => cleanOcrToken(x, 100, 0, cyrCtx)).length / toks.length < 0.7) s -= 6;   // много «не слов» — шум распознавания
    if (/^(?:\p{Ll}|[,;:)\]]|\d+\s*[,)])/u.test(line)) s -= 5;                                  // обрывок предложения или номер пункта «9)»
    if (/^\(/.test(line)) s -= 4;                                                             // подпись поля бланка: «(подпись)», «(Ф.И.О.)»
    if (/\.$/.test(line) && line.length > 50) s -= 3;
    const words = (line.match(/\p{L}+/gu) || []).length;
    if (!/\p{Ll}/u.test(line) && words <= 8 && (line.match(/\p{L}/gu) || []).length >= 4) s += 2;   // ЗАГЛАВНЫМИ
    if (!best || s > best.s) best = Object.assign({ s }, c);
  }
  if (!best || best.s < 1) return null;
  let snippet = (best.i >= 0 ? firstSentence(best.line) : best.line).replace(/\s+г\.\s*[А-ЯЁ][\p{L}-]+\.?$/u, '');
  const nx = best.i >= 0 ? lines[best.i + 1] : null;
  if (nx && isContinuation(nx) && (best.line.length <= 14 || isAllCaps(best.line)) && !ADDRESS.test(nx) && !LETTERHEAD.test(nx)) snippet += '\n' + nx;
  const title = balanceTitle(titleFromText(snippet));
  if (!title) return null;
  return { title, score: best.s, consistent: !!(type && type.t.stem.test(title)) };
}

/* ============================================================
   Итог: имя документа в целом
   ============================================================ */
/* ============================================================
   Смысл названия: проверяем, что заголовок осмыслен и относится к документу;
   если нет — анализируем содержание и формируем название сами (тип + главная тема).
   ============================================================ */
const STOP_RU = new Set(('и в во не что он на я с со как а то все она так его но да ты к у же вы за бы по только ее мне было вот от меня еще нет о из ему теперь когда даже ну вдруг ли если уже или ни быть был него до вас нибудь опять уж вам ведь там потом себя ничего ей может они тут где есть надо ней для мы тебя их чем была сам чтоб без будто чего раз тоже себе под будет ж тогда кто этот того потому этого какой совсем ним здесь этом один почти мой тем чтобы нее сейчас были куда зачем всех никогда можно при наконец два об другой хоть после над больше тот через эти нас про всего них какая много разве три эту моя впрочем хорошо свою этой перед иногда лучше чуть том нельзя такой им более всегда конечно всю между также либо который которая которое которые которых настоящий настоящего настоящему настоящим данный данного данной следующий именуемый именуемое именуемая именуемые стороны сторона стороной сторон является являются должен должны вправе обязан обязуется').split(' '));
const STOP_EN = new Set('the and for are was were with that this from have has had not but you your our their will shall may can into than then them these those which what when where who whom its been being also such any all each other more most some'.split(' '));
const BOILER_HEAD = /^(?:утверждаю|утверждено|согласовано|приложение|страница|стр\.|исх|вх|копия|экз|оригинал|рег\.?|к\s+договору|к\s+приказу|для\s+служебного|секретно)/i;

/* Основы значимых слов (грубое усечение окончаний — для сравнения «заголовок ↔ текст») */
function contentStems(s) {
  const ws = (String(s).toLowerCase().match(/\p{L}{4,}/gu) || []).filter(w => !STOP_RU.has(w) && !STOP_EN.has(w));
  return [...new Set(ws.map(w => w.slice(0, Math.max(4, w.length - 3))))];
}

/* Осмыслен ли заголовок. ok — убедительно (тип документа, разметка, пересечение с текстом) */
function headingSemantics(title, body, type, source) {
  const sc = scriptStats(body), cyrCtx = sc.cyr >= sc.lat;
  const toks = title.split(/\s+/);
  const plausible = toks.filter(t => cleanOcrToken(t, 100, 0, cyrCtx)).length / toks.length;
  if (plausible < 0.8) return { ok: false, valid: false, score: 0, reasons: ['много «не слов»'] };
  const typeHit = !!(type && type.t.stem.test(title));
  if (BOILER_HEAD.test(title) || LETTERHEAD.test(title) || LETTERHEAD_BODY.test(title) || (ADDRESS.test(title) && !typeHit)) return { ok: false, valid: false, score: 0, typeHit, reasons: ['служебная строка, не заголовок'] };
  if (!isTitleLike(title)) return { ok: false, valid: false, score: 0, typeHit, reasons: ['не похоже на название'] };
  const reasons = []; let score = 0;
  if (typeHit) { score += 3; reasons.push('соответствует типу документа'); }
  if (source === 'layout') { score += 2; reasons.push('заголовок по разметке страницы'); }
  const cs = contentStems(title);
  const bodyStems = new Set(contentStems(body.split(title).join(' ')));
  const ov = cs.length ? cs.filter(s => bodyStems.has(s)).length / cs.length : 0;
  if (ov >= 0.34) { score += 2; reasons.push('слова заголовка есть в тексте'); } else if (ov > 0) score += 1;
  if (cs.length >= 2) { score += 1; reasons.push('несколько значимых слов'); }
  return { ok: score >= 3, valid: true, score, typeHit, reasons };
}

/* Главные темы документа: устойчивые сочетания значимых слов (в исходных формах — читаются как фрагмент текста) */
function topicPhrases(text) {
  const clauses = String(text).split(/[\n.,;:!?()«»"—–\[\]]+/);
  const stats = new Map();
  const total = Math.max(1, String(text).length);
  let pos = 0;
  for (const cl of clauses) {
    const at = pos; pos += cl.length + 1;
    const words = cl.split(/\s+/).filter(Boolean).map(w => w.toLowerCase().replace(/^-+|-+$/g, ''));
    const ok = w => /^\p{L}[\p{L}-]{2,}$/u.test(w) && !STOP_RU.has(w) && !STOP_EN.has(w) && w.length >= 3
                    && cleanOcrToken(w, 100, 0, scriptStats(w).cyr > 0);
    for (let i = 0; i < words.length; i++) {
      for (let n = 2; n <= 3 && i + n <= words.length; n++) {
        const g = words.slice(i, i + n);
        if (!g.every(ok) || !g.some(w => w.length >= 5)) break;
        const key = g.map(w => w.slice(0, Math.max(4, w.length - 3))).join(' ');      // «оборудования склада» ≈ «оборудование склада»
        const e = stats.get(key) || { phrase: g.join(' '), n: g.length, freq: 0, first: at / total, longs: g.filter(w => w.length >= 6).length };
        e.freq++; stats.set(key, e);
      }
    }
  }
  return [...stats.values()].map(e => ({ phrase: e.phrase, freq: e.freq, score: e.freq * (1 + 0.25 * e.n) + (e.first < 0.25 ? 0.5 : 0) + e.longs * 0.3 }))
    .filter(x => x.freq >= 2 || x.score >= 2.3).sort((a, b) => b.score - a.score);
}

/* Страница-ведомость без заголовка (расчерченная таблица занимает большую часть листа, текст распознан ненадёжно):
   тип по виду страницы и самая частая пара соседних читаемых слов таблицы — «Ведомость — OUT Mix», нет пары —
   одно такое слово. Обрывки распознавания («100*360*110», «FA11801_1280») названием не становятся: слово — только
   буквы, и не союз с предлогом; словарь не обязателен: название продукции («Полипропилен РР») словаря не знает */
function ledgerName(meta) {
  if (!meta || !(meta.tableShare >= 0.4) || !meta.tableText) return null;
  const runs = String(meta.tableText).split(/[^A-Za-zА-Яа-яЁё]+/).filter(Boolean);
  const low = w => w.toLowerCase();
  const word = w => /^[a-zа-яё]{3,}$/i.test(w) && !STOP_RU.has(low(w)) && !STOP_EN.has(low(w)) && cleanOcrToken(w, 100, 0, scriptStats(w).cyr > 0);
  const known = w => /^[а-яё]+$/i.test(w) ? isKnownWord(low(w)) : isKnownEnWord(low(w));
  // считаем без регистра, а пишем так, как слово написано в таблице чаще всего («OUT Mix»)
  const count = a => { const m = new Map(); for (const w of a) { const k = low(w); const e = m.get(k) || { n: 0, forms: new Map() }; e.n++; e.forms.set(w, (e.forms.get(w) || 0) + 1); m.set(k, e); } return [...m.entries()]; };
  const form = e => [...e[1].forms.entries()].sort((x, y) => y[1] - x[1])[0][0];
  const singles = count(runs.filter(word)).filter(e => e[1].n >= 3 && (known(e[0]) || e[1].n >= 5));
  if (!singles.length) return null;
  const pairs = [];
  for (let i = 0; i + 1 < runs.length; i++) if (word(runs[i]) && word(runs[i + 1])) pairs.push(runs[i] + ' ' + runs[i + 1]);
  const score = e => e[1].n * (1 + 0.1 * Math.min(...e[0].split(' ').map(w => w.length)));   // длинные слова читаются лучше кодов («OUT Mix», а не «Mix NE»)
  const pair = count(pairs).filter(e => e[1].n >= 3).sort((x, y) => score(y) - score(x))[0];
  const all = count(runs.filter(word)), byLow = new Map(all.map(e => [e[0], e]));
  const topic = pair ? pair[0].split(' ').map(w => form(byLow.get(w))).join(' ') : form(singles[0]);
  return { name: 'Ведомость — ' + cap1(topic), why: 'страница-ведомость без заголовка: тип страницы и самые частые читаемые слова таблицы',
           type: 'vedomost', date: null, number: '', heading: '' };
}

/* Лист без заголовка (письмо, фото таблица): адресат в дательном падеже в начале текста — «Письмо — Миронову И.В.»;
   нет его — тип документа по словам текста («Уважаемый», «Направляю»); нет и его — первая строка, которая читается
   без догадок. Иначе имя остаётся шаблонным */
function untitledName(text, type, wordsKnown) {
  const lines = String(text).split('\n').map(l => l.trim()).filter(l => l.length >= 3).slice(0, 25);
  // строка читается без догадок: все слова чистые, словарь знает не меньше 60 % слов от 4 букв («Фото» и «пакет»
  // короткий словарь не знает); оборванная по краю листа строка (начинается со строчной, кончается союзом) — не имя
  const readable = l => {
    const ws = l.split(/\s+/), long = ws.filter(w => /\p{L}{4,}/u.test(w));
    const bad = long.filter(w => { const t = w.match(/\p{L}{4,}/u)[0]; return /[\u0400-\u04FF]/.test(t) ? !isKnownWord(t) : /[A-Za-z]/.test(t) && !isKnownEnWord(t); });
    const odd = ws.filter(w => /[\p{L}\d]/u.test(w) && !cleanOcrToken(w, 100, 0, true));
    // целое предложение («Осмотр производился в условиях пасмурной погоды.») — не название: глагол на -ся/-сь
    // либо точка в конце строки из четырёх и больше слов
    const sentence = /[а-яё]{4,}с[яь](?:\s|$)/i.test(l) || /\.\s*$/.test(l) && ws.length >= 4;
    return ws.length <= 8 && !odd.length && !sentence && long.length - bad.length >= 2 && bad.length <= 0.4 * long.length
      && /^[\p{Lu}\d]/u.test(l) && !/^(?:[а-яёa-z]{1,2}|[а-яё]{3,}(?:ть|ться))$/i.test(ws[ws.length - 1]);
  };
  const person = /^([А-ЯЁ][а-яё]+(?:ову|еву|ину|ыну|ому|ему|у|е)\s+(?:[А-ЯЁ]\.\s*){1,2}[А-ЯЁ]?\.)$/, post = /^((?:Начальник|Директор|Руководител|Заведующ)[а-яё]+\s+[а-яё\s]{6,60})$/;
  for (const l of lines) {                       // адресат ищем и дальше по листу: под штампом «Получено» и резолюцией он на 5–6-й строке
    const who = person.exec(l), duty = who ? null : post.exec(l);
    if (!(who || duty) || l.split(/\s+/).length > 8 || !cleanOcrToken(l, 100, 0, true) || duty && !wordsKnown(l)) continue;   // фамилию словарь не знает — достаточно чистого написания
    return { name: 'Письмо — ' + (who || duty)[1].replace(/\s+/g, ' '), why: 'письмо без заголовка: адресат в начале текста', type: 'letter', date: null, number: '', heading: '' };
  }
  if (type && type.confident) {
    const label = typeLabel(type, String(text));
    if (wordsKnown(label)) return { name: label, why: 'заголовка нет — тип документа по словам текста', type: type.t.key, date: null, number: '', heading: '' };
  }
  const first = lines.find(l => readable(l) && !BOILER_HEAD.test(l) && !LETTERHEAD.test(l) && !ADDRESS.test(l) && !/^Получено/i.test(l));
  return first ? { name: cap1(first.replace(/\.\s+/, ' — ')), why: 'заголовка нет — первая читаемая строка листа', type: 'letter', date: null, number: '', heading: '' } : null;
}

function analyzeDocument(text, meta) {
  text = String(text || '').slice(0, DOC_TEXT_MAX);
  meta = meta || {};
  // Текст получен распознаванием: ему верим, только если страница прошла языковую проверку.
  // Слабые ветки имени (первая попавшаяся строка, «главная тема») для OCR закрыты: на обрывках
  // и почерке они дают «(подпись понятого) (подпись понятого)» и «Внутреннем объёме пом» ×6.
  const ocr = !!meta.ocr;
  // Распознаванию в целом не верим (ведомость, обрывок листа, почерк): имя — только по заголовку разметки
  // страницы, если каждое его слово читается без догадок; иначе остаётся имя по шаблону
  const layoutOnly = ocr && !meta.reliable;
  if ((text.match(/\p{L}/gu) || []).length < 5 && !meta.title && !(meta.headings && meta.headings.length)) return null;

  text = text.split('\n').map(normalizeSpacing).join('\n');           // «С у м м ы» → «Суммы»
  const type = classifyDocument(text);
  const head = pickHeading(text, meta, type);
  const dateInfo = pickDocDate(text, type && type.t.key);
  let number = type ? extractNumber(text, type) : '';

  // 1. Заголовок: кандидаты из разметки страницы / стилей документа и из строк начала текста; смысл проверяем
  const cands = [];
  for (const h of (meta.headings || [])) {
    const t = balanceTitle(titleFromText(stripDates(cleanLine(h))));
    if (t) cands.push({ title: t, source: 'layout' });
  }
  if (head && !layoutOnly) cands.push({ title: head.title, source: 'text' });
  // OCR: в названии не должно быть псевдослов — кириллические слова проверяем русским словарём, латинские английским
  const firstUnknownTitleWord = title => (title.match(/\p{L}{4,}/gu) || []).find(t =>
    /[\u0400-\u04FF]/.test(t) ? !isKnownWord(t) : /[A-Za-z]/.test(t) ? !isKnownEnWord(t) : true);
  const titleWordsKnown = title => !firstUnknownTitleWord(title);
  // OCR: верим только заголовку, который узнаётся без догадок, — тип документа в начале или заголовок
  // по разметке страницы, не предложение («Протокол предъявлен для ознакомления»). Испорченное слово
  // отрезаем вместе с хвостом: «Сообщение о чрезвычайном ироисшествии» → «Сообщение». Возвращает название или ''.
  const ocrHeading = hit => {
    let title = hit.cnd.title;
    const bad = firstUnknownTitleWord(title);
    if (bad) title = title.slice(0, title.indexOf(bad));
    const sem = hit.sem;
    title = balanceTitle(title);
    if (!title || !isTitleLike(title) || !(sem.typeHit || hit.cnd.source === 'layout')) return '';   // «000» после обрезки — не название
    if (title.split(/\s+/).length > 8 || SENTENCE_TITLE.test(title)) return '';
    if (hit.cnd.source !== 'layout' && !STEM_AT_START.test(title)) return '';
    return title;
  };
  let strong = null, medium = null, weak = null;
  for (const cnd of cands) {
    const sem = headingSemantics(cnd.title, text, type, cnd.source);
    const hit = { cnd, sem };
    const title = sem.ok ? (ocr ? ocrHeading(hit) : cnd.title) : '';
    // по ненадёжному тексту берём первый сверху заголовок, который читается: нижний «Начальник …» — подпись,
    // а не название, хотя его слова и встречаются в тексте чаще
    if (title) { if (!strong || (!layoutOnly && sem.score > strong.sem.score)) strong = { cnd, sem, title }; }
    else if (sem.valid && sem.score >= 1 && (!medium || sem.score > medium.sem.score)) medium = hit;
    else if (sem.valid && !weak) weak = hit;
  }

  // 2. Собственный анализ содержания: тип документа и главная тема
  const topics = ocr ? [] : topicPhrases(text);
  const topic = topics.length ? topics[0] : null;

  let base = '', how = '', topicForType = '';
  if (layoutOnly && !strong) return ledgerName(meta) || untitledName(text, type, titleWordsKnown);   // без надёжного текста анализа содержания нет: заголовок разметки, ведомость, адресат либо первая читаемая строка
  if (strong) { base = strong.title; how = `смысл заголовка проверен: ${strong.sem.reasons.join(', ')}`; }
  else if (type && type.confident) {
    base = typeLabel(type, text);
    if (ocr && !titleWordsKnown(base)) base = type.t.label;                                // подтип распознан с ошибками — общее имя типа
    const ledger = ocr && meta.tableShare >= 0.4 && ledgerName(meta);                       // страница-ведомость: к короткому типу — тема таблицы («Акт — OUT Mix»)
    if (ledger && base.split(/\s+/).length <= 2) base += ' — ' + ledger.name.replace(/^Ведомость — /, '');
    if (topic && !base.toLowerCase().includes(topic.phrase.split(' ')[0])) topicForType = topic.phrase;   // добавим, только если нет сторон/ФИО
    how = 'заголовок смыслом не подтверждён — название по анализу содержания';
  }
  else if (!ocr && medium) { base = medium.cnd.title; how = 'заголовок связан с текстом (подтверждение частичное)'; }
  else if (!ocr && topic && !type && topic.freq >= 2) { base = cap1(topic.phrase); how = 'тип не определён — название по главной теме текста'; }
  else if (!ocr && weak) { base = weak.cnd.title; how = 'по заголовку (смысловое подтверждение слабое)'; }
  else return ledgerName(meta) || (ocr ? untitledName(text, type, titleWordsKnown) : null);   // ведомость или лист без заголовка — и по надёжному тексту

  base = stripDates(base);
  if (!base) return null;
  if (ocr) {
    // «Донесение о пожаре №ь9 2» → «Донесение о пожаре»; «… № 6 У м» → «… № 6» (обрывок после обрезки по длине)
    let parts = base.split(/\s+/);
    const bad = parts.findIndex(t => /\p{L}/u.test(t) && /\d/u.test(t));
    if (bad > 0) parts = parts.slice(0, bad);
    while (parts.length > 1 && /^(?:[^\p{L}]*\p{L}[^\p{L}]*|о|об|по|от|для|в|на|к|с|со|и|или|при|за|про|№|N|No)$/u.test(parts[parts.length - 1])) parts.pop();
    base = balanceTitle(parts.join(' '));
    const sub = strong && type && type.t.sub && type.t.sub.exec(base);   // «СОГЛАСИЕ …» — берём подтип целиком, без хвоста
    if (sub && sub.index === 0) base = cap1(sub[0].toLowerCase().replace(/\s+/g, ' ').trim());
    if (!base) return null;
  }
  const wc = s => (s.match(/\p{L}+/gu) || []).length;
  // OCR: номер — только рядом с заголовком, в той же строке, что и слово типа, и начинается цифрой:
  // «№ 25» из середины текста — номер помещения, а не документа; «№ь9» — не номер вовсе
  if (ocr) {
    number = '';
    if (type) {
      const head4 = text.split('\n').slice(0, 4);
      for (let i = 0; i < head4.length && !number; i++) {
        if (!type.t.stem.test(head4[i])) continue;
        const next = head4[i + 1] || '';
        const m = /(?:№|N[оo°]|No\.?|#)\s*(\d[\d\-.\/]*)/.exec(head4[i])   // «Договор аренды № 15» …
              || (/^\s*№/.test(next) ? /№\s*(\d[\d\-.\/]*)/.exec(next) : null);   // … или «ДОГОВОР» и следом «№ 15»
        if (m && !findDates(m[1]).length) number = m[1].replace(/[.\-\/]+$/, '').replace(/\//g, '-');
      }
    }
  }
  if (number && type && type.t.numbered && !/[№#]|\d/.test(base)) base += ' № ' + number;

  let extra = '';                                    // стороны / ФИО — только к коротким названиям
  if (!ocr && type && wc(base) <= 4) {
    if (type.t.person) extra = extractPerson(text);
    if (!extra && type.t.orgs) extra = extractParties(text).join(', ');
    if (extra) base += ' — ' + extra;
  }
  if (topicForType && !extra) base += ' — ' + topicForType;          // тема — только когда сторон/ФИО найти не удалось

  let name = (dateInfo ? dateInfo.iso + ' ' : '') + base;
  name = name.replace(/\s+/g, ' ').trim();
  if (name.length > 100) {
    name = name.slice(0, 100);
    const sp = name.lastIndexOf(' ');
    if (sp > 40) name = name.slice(0, sp);
  }
  name = name.replace(/[\s.,;:–—\-_]+$/, '');
  if (!name) return null;

  const why = [type ? `Тип: ${type.t.label}${type.confident ? '' : ' (неуверенно)'}` : 'Тип не определён', how,
               dateInfo ? `дата ${dateInfo.iso} (${dateInfo.why})` : 'дата не найдена'].join(' · ');
  return { name, why, type: type ? type.t.key : null, date: dateInfo ? dateInfo.iso : null, number, heading: head ? head.title : '' };
}

/* ============================================================
   Получение текста файла и переименование результата
   ============================================================ */
async function openPdfQuiet(file) {          // PDF без запроса пароля (если нужен — тихо пропускаем)
  if (typeof pdfjsLib === 'undefined') return null;
  const task = pdfjsLib.getDocument({ data: new Uint8Array(await file.arrayBuffer()), isEvalSupported: false, stopAtErrors: false });
  task.onPassword = () => { try { task.destroy(); } catch (e) {} };
  try { return await task.promise; } catch (e) { return null; }
}

async function ocrTextFromCanvas(canvas, file) {
  if (!ocrEngineReady()) return '';
  const ocr = await ocrCanvas(canvas);
  if (ocr.canvas !== canvas) releaseCanvas(ocr.canvas);
  const nameText = ocr.titleText != null ? ocr.titleText : (ocr.text || '');
  file._docText = nameText;
  file._docHeadings = ocr.headings || [];
  file._docMeta = { ocr: true, reliable: !!(ocr.quality && ocr.quality.reliable) };   // имя по содержимому — только если тексту можно верить
  return nameText;
}

/* Текст для анализа: из кэша конвертации или заново (дёшево; OCR — только первая страница скана).
   meta.ocr / meta.reliable — текст получен распознаванием и прошёл (не прошёл) языковую проверку. */
async function getDocText(file, ext) {
  if (file._docText && file._docText.trim().length >= 15) return { text: file._docText, meta: Object.assign({ headings: file._docHeadings || [] }, file._docMeta || {}) };

  if (['txt', 'md', 'markdown'].includes(ext)) {
    // Крупный файл читаем не целиком, но с тем же откатом на cp1251 — иначе
    // русский txt в 1251 давал мусор и автоимя по содержимому не определялось.
    const text = file.size <= 2097152
      ? await readTextSmart(file)
      : await readTextSmart(file.slice(0, 262144));
    return { text: text.slice(0, DOC_TEXT_MAX), meta: {} };
  }

  if (ext === 'docx') {
    if (typeof JSZip === 'undefined') return null;
    const zip = await JSZip.loadAsync(file);
    const cf = zip.file('docProps/core.xml'), df = zip.file('word/document.xml');
    const meta = {};
    if (cf) {
      const m = /<dc:title[^>]*>([^<]+)<\/dc:title>/.exec(await cf.async('string'));
      if (m) { const t = titleFromText(decodeXmlText(m[1])); if (t && !GENERIC_TITLE.test(t)) meta.title = t; }
    }
    const dxml = df ? await df.async('string') : '';
    meta.headings = [];                                                   // заголовки по стилям абзацев: Title, Heading N, «Заголовок N»
    for (const p of dxml.split('</w:p>').slice(0, 80)) {
      if (!/<w:pStyle w:val="(?:Title|Heading\d|Заголовок\d?|Subtitle)"/i.test(p)) continue;
      const s = decodeXmlText((p.match(/<w:t(?:\s[^>]*)?>[^<]*<\/w:t>/g) || []).map(x => x.replace(/<[^>]+>/g, '')).join('')).trim();
      if (s) meta.headings.push(s);
    }
    return { text: docxXmlToText(dxml, DOC_TEXT_MAX), meta };
  }

  if (SHEET_EXTS.includes(ext)) {
    if (typeof XLSX === 'undefined') return null;
    const wb = ext === 'csv'
      ? XLSX.read(await readTextSmart(file), { type: 'string' })
      : XLSX.read(await file.arrayBuffer(), { type: 'array' });
    const name = wb.SheetNames[0];
    const rows = XLSX.utils.sheet_to_json(wb.Sheets[name], { header: 1, raw: false, blankrows: false });
    const text = rows.slice(0, 40).map(r => (r || []).map(x => String(x == null ? '' : x).trim()).filter(Boolean).join(' | ')).filter(Boolean).join('\n');
    const t = titleFromRows(rows, name);
    return { text, meta: t ? { title: t } : {} };
  }

  if (ext === 'pdf') {
    const pdf = await openPdfQuiet(file);
    if (!pdf) return null;
    try {
      let text = '';
      for (let p = 1; p <= Math.min(pdf.numPages, 3) && text.length < DOC_TEXT_MAX; p++) {
        const page = await pdf.getPage(p);
        text += '\n' + await extractPageText(page);
        page.cleanup();
      }
      if (isTextReadable(text) && text.replace(/\s/g, '').length >= 20) return { text: text.slice(0, DOC_TEXT_MAX), meta: {} };   // есть текстовый слой — OCR не нужен
      const canvas = await renderPageAdaptive(pdf, 1, 1800);            // скан: только первая страница
      try { return { text: await ocrTextFromCanvas(canvas, file), meta: Object.assign({ headings: file._docHeadings || [] }, file._docMeta || {}) }; } finally { releaseCanvas(canvas); }
    } finally { try { pdf.destroy(); } catch (e) {} }
  }

  if (IMAGE_EXTS.includes(ext)) {
    const canvas = await loadImageToCanvas(file);
    try { return { text: await ocrTextFromCanvas(canvas, file), meta: Object.assign({ headings: file._docHeadings || [] }, file._docMeta || {}) }; } finally { releaseCanvas(canvas); }
  }
  return null;
}

async function deriveName(file, ext) {
  try {
    const src = await getDocText(file, ext);
    return src ? analyzeDocument(src.text, src.meta) : null;
  } catch (e) {
    console.warn('Имя по содержимому не определено:', e && e.message || e);
    return null;
  }
}

/* Переименование результата по содержимому — только для файлов с автоматическим именем,
   получивших имя по шаблону. Если определить имя не удалось — остаётся имя по шаблону. */
async function renameByContent(i, item) {
  try {
    if (!renameFilesCheckbox.checked || item.namingMethod !== 'template') return;
    if (!item.result || !item.result.length || stopRequested) return;
    progressCurrentFile.textContent = `Анализ содержимого: ${item.file.name}`;
    const info = await deriveName(item.file, detectFileType(item.file));
    if (!info || !info.name || stopRequested) return;

    const taken = new Set(filesToProcess.filter((x, k) => k !== i).map(x => getBaseName(x.newName).toLowerCase()));
    const base = sanitizeFileName(info.name);
    let cand = base, n = 2;
    while (taken.has(cand.toLowerCase())) cand = `${base}_${n++}`;

    item.result = item.result.map(r => {
      const ext = getExtension(r.name) || item.targetExt;
      const m = /_стр(\d+)\.[^.]+$/.exec(r.name || '');
      const tag = r.tag ? ` (${r.tag})` : '';   // файл-вариант: «Имя (макет).docx»
      return Object.assign({}, r, { name: `${cand}${m ? '_стр' + m[1] : ''}${tag}.${ext}` });
    });
    item.newName = `${cand}.${item.targetExt}`;
    item.namingMethod = 'content';

    const li = fileList.querySelector(`li[data-index="${i}"]`);
    if (li) {
      let el = li.querySelector('.file-new-name');
      if (!el) { el = document.createElement('div'); el.className = 'file-new-name'; li.querySelector('.file-name').after(el); }
      el.textContent = `✨ ${item.newName}`;
      el.classList.add('content');
      el.title = info.why;
    }
  } catch (e) {
    console.warn('renameByContent:', e);
  }
}

function applySmartNaming(file, targetExt, number) {
  const baseName = getBaseName(file.name);
  if (!renameFilesCheckbox.checked) return { name: sanitizeFileName(baseName) + '.' + targetExt, method: 'extension-only' };
  if (hasMeaningfulName(file.name)) return { name: sanitizeFileName(baseName) + '.' + targetExt, method: 'kept' };

  const template = (templateInput.value || '{дата}_{тип}_{номер}').trim();
  const now = new Date();                                           // местная дата (не UTC)
  const dateStr = `${now.getFullYear()}${String(now.getMonth() + 1).padStart(2, '0')}${String(now.getDate()).padStart(2, '0')}`;
  const newName = template
    .replace(/{дата}/g, dateStr)
    .replace(/{номер}/g, String(number).padStart(3, '0'))
    .replace(/{тип}/g, targetExt.toUpperCase())
    .replace(/{приложение}/g, getBaseName(file.name));
  return { name: sanitizeFileName(newName) + '.' + targetExt, method: 'template' };
}

function uniqueName(name, taken) {
  if (!taken.has(name)) { taken.add(name); return name; }
  const base = getBaseName(name);
  const ext = getExtension(name) || '';
  const tail = ext ? '.' + ext : '';
  let i = 2, candidate;
  do { candidate = `${base}_${i}${tail}`; i++; } while (taken.has(candidate));
  taken.add(candidate);
  return candidate;
}

function getCurrentRules() {
  const checked = document.querySelector('input[name="targetFormat"]:checked');
  const key = checked ? checked.value : 'all-md';
  return formatRules[key] || formatRules['all-md'];
}

async function handleFiles(files, source) {
  if (isProcessing) { alert('Дождитесь окончания обработки'); return; }
  if (convertedFiles.length && !confirm('Добавление файлов сбросит готовые результаты. Продолжить?')) return;
  const seen = new Set();
  allFiles = Array.from(files || []).filter(f => {
    const k = `${f.webkitRelativePath || f.__relPath || ''}|${f.name}|${f.size}|${f.lastModified}`;
    if (seen.has(k)) return false;
    seen.add(k); return true;
  });
  if (source === 'folder') showFolderPreview(allFiles);   // панель «что внутри выбранной папки»
  await rebuildFileList();
}

async function rebuildFileList() {
  const seq = ++rebuildSeq;
  const rules = getCurrentRules();
  filesToProcess = [];
  convertedFiles = [];
  fileList.innerHTML = '';
  overallProgress.classList.remove('active');
  progressBarFill.style.width = '0%';
  progressPercent.textContent = '0%';
  progressDone.textContent = '0';
  progressTotal.textContent = '0';
  progressTitle.textContent = 'Ожидание...';
  progressCurrentFile.textContent = '';

  const taken = new Set();
  let ignored = 0;

  for (const file of allFiles) {
    let ext = detectFileType(file);
    if (!ext) { ext = await sniffExtension(file); file._sniffedExt = ext; if (seq !== rebuildSeq) return; }

    let action = null;
    if (rules.convert.includes(ext)) action = 'convert';
    else if (rules.copy.includes(ext)) action = 'copy';
    else if (rules.keepAsIs && rules.keepAsIs.includes(ext)) action = 'keep';

    if (!action) {
      addToList(file.name, '', 'ignored', 'Игнорируется', 'ignored', -1);
      ignored++;
      continue;
    }

    const finalExt = action === 'convert' ? rules.targetExt : ext;
    const naming = applySmartNaming(file, finalExt, filesToProcess.length + 1);
    naming.name = uniqueName(naming.name, taken);

    const index = filesToProcess.length;
    filesToProcess.push({
      file, action, targetExt: finalExt,
      newName: naming.name, namingMethod: naming.method,
      result: null, errorDetails: null, originalBlob: null, pdfInfo: null
    });

    let status = action === 'convert' ? `→ ${finalExt.toUpperCase()}`
      : action === 'copy' ? 'Копирование' : `Оставляется как ${ext.toUpperCase()}`;
    if (action === 'convert' && ext === 'pdf' && (finalExt === 'md' || finalExt === 'docx')) {
      status = `→ ${finalExt.toUpperCase()} (текст + OCR)`;
    }
    const cls = action === 'convert' ? 'converted' : action === 'copy' ? 'copied' : 'xls-keep';
    addToList(file.name, naming.name, naming.method, status, cls, index);
  }

  selectedRows.clear(); selectionAnchor = null;      // пересборка очереди сбрасывает выборку
  updateConvertAvailability();
  refreshQueueButtons();
  progressTotal.textContent = filesToProcess.length;
  if (allFiles.length) {
    progressTitle.textContent = `К обработке: ${filesToProcess.length}, пропущено: ${ignored}`;
  }
}

/* Бейдж строки по её элементу очереди (единый источник истины для rebuild и «Вернуть») */
function badgeForItem(item) {
  const ext = detectFileType(item.file) || item.file._sniffedExt || '';
  if (item.action === 'copy') return 'Копирование';
  if (item.action === 'keep') return `Оставляется как ${String(ext).toUpperCase()}`;
  let s = `→ ${item.targetExt.toUpperCase()}`;
  if (ext === 'pdf' && (item.targetExt === 'md' || item.targetExt === 'docx')) {
    s = `→ ${item.targetExt.toUpperCase()} (текст + OCR)`;
  }
  return s;
}

function rowClassForItem(item) {
  return item.action === 'convert' ? 'converted' : item.action === 'copy' ? 'copied' : 'xls-keep';
}

function updateConvertAvailability() {
  convertBtn.disabled = !filesToProcess.some(it => !it.skipped);
}

function refreshQueueButtons() {
  const has = selectedRows.size > 0 && !isProcessing;
  skipSelectedBtn.disabled = !has;
  restoreSelectedBtn.disabled = !has;
  updateConvertAvailability();                       // пропуск/возврат меняют множество активных файлов
}

function setSkippedSelected(skip) {
  if (isProcessing) return;
  for (const i of [...selectedRows]) {
    const item = filesToProcess[i];
    if (!item) continue;
    item.skipped = skip;
    const li = fileList.querySelector(`li[data-index="${i}"]`);
    if (li) {
      li.classList.remove('processing', 'ready', 'error', 'ocr-processing', 'fallback', 'ignored', 'converted', 'copied', 'xls-keep', 'row-selected');
      li.classList.add(skip ? 'ignored' : rowClassForItem(item));
      const badge = li.querySelector('.status-badge');
      if (badge) badge.textContent = skip ? '⏭️ Пропущен' : badgeForItem(item);
      const err = li.querySelector('.file-error-reason');
      if (err) { err.style.display = 'none'; err.innerHTML = ''; }
    }
  }
  selectedRows.clear();
  selectionAnchor = null;
  refreshQueueButtons();
}

function addToList(originalName, newName, namingMethod, status, className, index) {
  const li = document.createElement('li');
  li.className = className;
  li.dataset.index = index;

  let newNameHtml = '';
  if (newName && (newName !== originalName || namingMethod === 'kept')) {
    newNameHtml = `<div class="file-new-name ${namingMethod === 'kept' ? 'kept' : ''}">${escapeHtml(newName)}</div>`;
  }
  const disabled = index < 0 ? 'disabled' : '';

  li.innerHTML = `
    <div class="file-row">
      <div class="file-info">
        <div class="file-name">${escapeHtml(originalName)}</div>
        ${newNameHtml}
        <div class="file-page-progress"></div>
        <div class="file-error-reason" style="display:none;"></div>
      </div>
      <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;justify-content:flex-end;">
        <span class="status-badge">${escapeHtml(status)}</span>
        <button class="download-btn main" data-index="${index}" title="Скачать результат" aria-label="Скачать результат" ${disabled}>💾</button>
        <button class="download-btn retry" data-index="${index}" data-retry="true" title="Повторить" aria-label="Повторить" ${disabled}>🔄</button>
        <button class="download-btn original" data-index="${index}" data-original="true" title="Скачать оригинал" aria-label="Скачать оригинал" ${disabled}>📄</button>
        <button class="download-btn details" data-index="${index}" data-details="true" title="Детали ошибки" aria-label="Детали ошибки" ${disabled}>🔍</button>
      </div>
    </div>
    <div class="file-progress-bar"><div class="file-progress-fill" style="width:0%"></div></div>`;
  fileList.appendChild(li);
  return li;
}

fileList.addEventListener('click', (e) => {
  const btn = e.target.closest('.download-btn');
  if (btn) {
    if (btn.disabled) return;
    const index = parseInt(btn.dataset.index, 10);
    if (Number.isNaN(index) || index < 0) return;
    if (btn.dataset.retry === 'true') retrySingleFile(index);
    else if (btn.dataset.original === 'true') downloadSingleFile(index, true);
    else if (btn.dataset.details === 'true') showErrorDetails(index);
    else downloadSingleFile(index, false);
    return;
  }
  // Выборка строк: клик — одна строка, Ctrl+клик — добавить/убрать, Shift+клик — диапазон
  const li = e.target.closest('li[data-index]');
  if (!li || isProcessing) return;
  const index = parseInt(li.dataset.index, 10);
  if (Number.isNaN(index) || index < 0) return;        // игнорируемые строки не выбираются
  if (e.shiftKey && selectionAnchor !== null) {
    const lo = Math.min(selectionAnchor, index), hi = Math.max(selectionAnchor, index);
    selectedRows.clear();
    for (let i = lo; i <= hi; i++) selectedRows.add(i);
  } else if (e.ctrlKey || e.metaKey) {
    if (selectedRows.has(index)) selectedRows.delete(index); else selectedRows.add(index);
    selectionAnchor = index;
  } else {
    selectedRows.clear();
    selectedRows.add(index);
    selectionAnchor = index;
  }
  document.querySelectorAll('#fileList li.row-selected').forEach(el => el.classList.remove('row-selected'));
  for (const i of selectedRows) {
    const el = fileList.querySelector(`li[data-index="${i}"]`);
    if (el) el.classList.add('row-selected');
  }
  refreshQueueButtons();
});

/* errorReason — уже готовая HTML-строка; пользовательские данные
   должны быть заэкранированы ДО вызова (escapeHtml). */
function updateFileStatus(index, status, badgeText, errorReason, errorDetails) {
  const li = fileList.querySelector(`li[data-index="${index}"]`);
  if (!li) return;
  li.classList.remove('processing', 'ready', 'error', 'ocr-processing', 'fallback', 'ignored');
  li.classList.add(status);

  const badge = li.querySelector('.status-badge');
  if (badge && badgeText) badge.textContent = badgeText;

  const mainBtn = li.querySelector('.download-btn.main');
  if (mainBtn) mainBtn.classList.toggle('visible', status === 'ready' || status === 'fallback');

  const errorDiv = li.querySelector('.file-error-reason');
  if (errorDiv) {
    if (errorReason) { errorDiv.innerHTML = errorReason; errorDiv.style.display = 'block'; }
    else { errorDiv.innerHTML = ''; errorDiv.style.display = 'none'; }
  }

  const originalBtn = li.querySelector('.download-btn.original');
  const detailsBtn = li.querySelector('.download-btn.details');
  const retryBtn = li.querySelector('.download-btn.retry');
  const showAux = (status === 'error' || status === 'fallback');
  if (originalBtn) originalBtn.style.display = showAux ? 'inline-block' : 'none';
  if (retryBtn) retryBtn.style.display = status === 'error' ? 'inline-block' : 'none';
  if (detailsBtn) {
    if (status === 'error' && errorDetails) {
      detailsBtn.style.display = 'inline-block';
      if (filesToProcess[index]) filesToProcess[index].errorDetails = errorDetails;
    } else detailsBtn.style.display = 'none';
  }
}

/* Очищаем .file-page-progress, когда pageText пуст */
function updateFileProgress(index, percent, pageText) {
  const li = fileList.querySelector(`li[data-index="${index}"]`);
  if (!li) return;
  const bar = li.querySelector('.file-progress-bar');
  const fill = li.querySelector('.file-progress-fill');
  if (bar) bar.classList.add('active');
  if (fill) fill.style.width = clamp(percent, 0, 100).toFixed(1) + '%';

  const pageDiv = li.querySelector('.file-page-progress');
  if (pageDiv) {
    if (pageText) {
      pageDiv.textContent = pageText;
      pageDiv.classList.add('active');
    } else {
      pageDiv.textContent = '';
      pageDiv.classList.remove('active');
    }
  }
}

function setOverallProgress(done, total, title, current) {
  if (title) progressTitle.textContent = title;
  if (current !== undefined) progressCurrentFile.textContent = current;
  progressDone.textContent = done;
  progressTotal.textContent = total;
  const percent = total ? Math.round((done / total) * 100) : 0;
  progressPercent.textContent = percent + '%';
  progressBarFill.style.width = percent + '%';
}

function diagnoseError(error, file, attempts = []) {
  const msg = (error && error.message) || String(error);
  const name = (error && error.name) || '';
  let type = 'unknown', title = '❗ Ошибка', recommendation = 'Попробуйте нажать «🔄» для повтора.';

  if (error && error.ocrUnavailable) {
    type = 'ocr'; title = '🔌 Нет движка распознавания (Indra)';
    recommendation = msg;
  } else if (/password|парол/i.test(msg) || name === 'PasswordException') {
    type = 'encrypted'; title = '🔒 Файл защищён паролем';
    recommendation = 'Снимите защиту в Adobe Acrobat.';
  } else if (/InvalidPDF|не является PDF/i.test(msg)) {
    type = 'corrupted'; title = '💔 Файл повреждён';
    recommendation = 'Пересохраните PDF в Adobe Acrobat.';
  } else if (/memory|RangeError/i.test(msg) || name === 'RangeError') {
    type = 'memory'; title = '💾 Не хватает памяти';
    recommendation = 'Файл слишком большой: разделите его.';
  } else if (/timeout/i.test(msg)) {
    type = 'timeout'; title = '⏱️ Превышено время';
    recommendation = 'Повторите обработку.';
  } else if (/не загружена|CDN|Failed to fetch/i.test(msg)) {
    type = 'network'; title = '🌐 Библиотека не загрузилась';
    recommendation = 'Проверьте интернет и перезагрузите страницу.';
  } else if (/^Не поддерживается:\s*(неизвестный тип|[^\s→]+\s*→\s*\S+)/i.test(msg)) {
    type = 'unsupported'; title = '🚫 Формат не поддерживается';
    recommendation = 'Пересохраните файл в поддерживаемом формате (docx, pdf, txt, md, xls/xlsx, изображение).';
  }

  const item = filesToProcess.find(f => f.file === file);
  return {
    type, title, recommendation, attempts,
    message: msg.substring(0, 300),
    fileSize: file ? file.size : null,
    pages: item?.pdfInfo?.pages,
    hasText: item?.pdfInfo?.hasText,
    hasImages: item?.pdfInfo?.hasImages,
    technicalError: `${name}: ${msg}`
  };
}

function showErrorDetails(index) {
  const item = filesToProcess[index];
  if (!item || !item.errorDetails) { alert('Детали недоступны'); return; }
  const d = item.errorDetails;

  const attemptsText = (d.attempts || [])
    .map((a, i) => `${i + 1}. ${a.method}: ${a.success ? '✓ успех' : '✗ ' + (a.error || 'ошибка')}`)
    .join('\n') || '  (нет данных)';

  const text =
`ДЕТАЛИ ОШИБКИ: ${item.file.name}
═══════════════════════════════════
📋 Тип: ${d.type}
📌 ${d.title}
💬 Сообщение: ${d.message}

🔧 Попытки обработки:
${attemptsText}

📊 Информация о файле:
• Размер: ${formatBytes(d.fileSize)}
• Страниц: ${d.pages ?? 'неизвестно'}
• Есть текст: ${d.hasText === true ? 'да' : d.hasText === false ? 'нет' : 'неизвестно'}
• Есть изображения: ${d.hasImages === true ? 'да' : d.hasImages === false ? 'нет' : 'неизвестно'}

💡 Рекомендация:
${d.recommendation}

🧪 Технически: ${d.technicalError}
═══════════════════════════════════`;

  const backdrop = document.createElement('div');
  backdrop.className = 'modal-backdrop';
  const modal = document.createElement('div');
  modal.className = 'modal';
  modal.innerHTML = `<h3 style="margin:0 0 12px">🔍 Детали ошибки</h3><pre></pre>
    <div style="display:flex;justify-content:flex-end;margin-top:14px">
      <button class="btn primary" type="button">Закрыть</button>
    </div>`;
  modal.querySelector('pre').textContent = text;
  backdrop.appendChild(modal);
  document.body.appendChild(backdrop);

  const close = () => { backdrop.remove(); document.removeEventListener('keydown', onKey); };
  const onKey = (e) => { if (e.key === 'Escape') close(); };
  backdrop.addEventListener('click', (e) => { if (e.target === backdrop) close(); });
  modal.querySelector('button').addEventListener('click', close);
  document.addEventListener('keydown', onKey);
}

async function loadImageToCanvas(source) {
  if (source instanceof HTMLCanvasElement) return source;
  let bitmap = null;
  try {
    if (typeof createImageBitmap === 'function' && (source instanceof Blob)) {
      bitmap = await createImageBitmap(source, { imageOrientation: 'from-image' });
    }
  } catch (e) { bitmap = null; }

  if (!bitmap) {
    bitmap = await new Promise((resolve, reject) => {
      const img = new Image();
      const url = (typeof source === 'string') ? source : URL.createObjectURL(source);
      const cleanup = () => { if (url.startsWith('blob:')) URL.revokeObjectURL(url); };
      img.crossOrigin = 'anonymous';
      img.onload = () => { cleanup(); resolve(img); };
      img.onerror = () => { cleanup(); reject(new Error('Не удалось загрузить изображение')); };
      img.src = url;
    });
  }

  const w = bitmap.width || bitmap.naturalWidth;
  const h = bitmap.height || bitmap.naturalHeight;
  if (!w || !h) throw new Error('Изображение имеет нулевой размер');
  // Слишком крупные фото уменьшаем, а не отклоняем
  const k = (w * h > CONFIG.maxCanvasArea) ? Math.sqrt(CONFIG.maxCanvasArea / (w * h)) : 1;
  const cw = Math.max(1, Math.floor(w * k)), ch = Math.max(1, Math.floor(h * k));

  const canvas = document.createElement('canvas');
  canvas.width = cw; canvas.height = ch;
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, cw, ch);
  ctx.drawImage(bitmap, 0, 0, cw, ch);
  if (bitmap.close) bitmap.close();
  return canvas;
}

/* Картинка для вставки в DOCX: длинную сторону ограничиваем maxSide — фото в 16 Мп в документе
   нечитаемее не станет, а размер файла вырастет в разы. Исходный холст не трогаем. */
function canvasForEmbed(src, maxSide) {
  const w = src.width, h = src.height, k = Math.min(1, maxSide / Math.max(w, h));
  if (k >= 1) return src;
  const c = document.createElement('canvas');
  c.width = Math.max(1, Math.round(w * k));
  c.height = Math.max(1, Math.round(h * k));
  const ctx = c.getContext('2d');
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, c.width, c.height);
  ctx.drawImage(src, 0, 0, c.width, c.height);
  return c;
}

/* ============================================================
   Качество распознавания: что считать надёжным текстом, а что — шумом.
   Рукописные вставки, штампы, фото и зернистость дают «мешанину» из случайных символов.
   Indra отдаёт уверенность для каждой строки — используем её вместе с проверкой «похоже ли на слово».
   ============================================================ */
const LAT_LIKE = { a: 'а', c: 'с', e: 'е', o: 'о', p: 'р', x: 'х', y: 'у', A: 'А', B: 'В', C: 'С', E: 'Е', H: 'Н', K: 'К', M: 'М', O: 'О', P: 'Р', T: 'Т', X: 'Х', Y: 'У' };
const NOISE_CHARS = /[¢£¥§©®¤¦¬°±µ¶¸¿¡~^|\\{}\[\]<>_`]/;
const RU_VOWELS = /[аеёиоуыэюяАЕЁИОУЫЭЮЯ]/, EN_VOWELS = /[aeiouyAEIOUY]/;
const KEEP_SHORT = new Set(['в', 'с', 'к', 'о', 'у', 'и', 'а', 'я', 'на', 'по', 'от', 'до', 'из', 'за', 'не', 'но', 'ни', 'об', 'во', 'со', 'ко', 'то', 'он', 'же', 'ли', 'бы', 'ст', 'ч', 'п', 'г', 'д', 'ул', 'пр', 'ООО'.toLowerCase()]);
/* Сочетания, невозможные в русских словах: «жы», «чя», «ъ» не перед е/ё/ю/я, «ь» после гласной, 6+ согласных подряд */
const RU_IMPOSSIBLE = /[жшчщ]ы|[чщ][яю]|ъ(?![еёюя])|(?:^|[^а-яё])ъ|[аеёиоуыэюяъь]ь|ъъ|[бвгджзклмнпрстфхцчшщ]{6,}/;
const EDGE_PUNCT = /^[\s.,;:!?()«»"'“”„‘’—–\-/]+|[\s.,;:!?()«»"'“”„‘’—–\-/]+$/g;

/* Встроенный словарь частых русских слов (словарная форма, окончание отбрасывается при сборке).
   Нужен, чтобы отличать настоящий текст от ПСЕВДОСЛОВ: распознаватель превращает почерк в
   правдоподобные слова («релепомотно», «Помациий») с той же уверенностью, что и печатный текст,
   поэтому по уверенности их не отсеять. Словарь небольшой и не претендует на полноту: им
   проверяют только строки, где ни одно из нескольких длинных слов не найдено вообще. */
const RU_LEX_WORDS = [
  'год месяц неделя день сутки час минута секунда время период срок момент начало конец середина продолжительность дата число сумма размер величина количество объем масса вес длина ширина высота глубина площадь протяженность уровень степень часть доля половина сторона направление линия граница предел восток запад север юг центр угол точка участок зона',
  'страна государство регион область край район город поселок село деревня поселение улица проспект шоссе переулок дом здание сооружение строение корпус помещение комната квартира офис кабинет зал склад магазин цех завод фабрика станция объект территория этаж подвал чердак крыша стена пол потолок окно дверь вход выход проход ворота лестница коридор лифт фундамент основание каркас рама конструкция элемент деталь узел агрегат компонент покрытие слой поверхность',
  'человек люди лицо гражданин ребенок дети мужчина женщина семья родитель отец мать муж жена сын дочь родственник фамилия имя отчество инициалы подпись печать штамп',
  'документ бланк форма страница лист экземпляр копия оригинал архив дело материал папка опись журнал книга реестр регистрация запись номер квитанция чек накладная счет акт протокол постановление решение определение приказ распоряжение указ закон кодекс статья пункт раздел глава параграф приложение дополнение изменение согласование утверждение заявление обращение жалоба претензия иск ходатайство объяснение пояснение показание рапорт донесение сообщение доклад отчет справка выписка заключение экспертиза оценка договор контракт соглашение сделка оферта доверенность полномочие согласие уведомление извещение приглашение письмо ответ запрос требование предписание запрет разрешение лицензия свидетельство сертификат паспорт удостоверение виза анкета резюме автобиография характеристика рекомендация расписка обязательство гарантия',
  'право обязанность ответственность свобода законность порядок правило норма условие режим контроль надзор проверка осмотр инспекция ревизия аудит мониторинг учет отчетность статистика власть управление орган учреждение организация предприятие общество компания фирма корпорация объединение союз ассоциация фонд бюджет программа проект план график смета расчет налог сбор пошлина платеж оплата стоимость цена тариф скидка деньги рубль валюта кредит заем долг задолженность прибыль доход расход убыток ущерб вред страхование полис премия взнос выплата компенсация возмещение',
  'работа труд должность профессия специальность квалификация опыт стаж образование обучение инструкция навык знание умение руководитель директор начальник заведующий управляющий заместитель помощник советник специалист эксперт инженер техник мастер рабочий служащий сотрудник работник персонал кадры коллектив отдел департамент отделение сектор подразделение служба комиссия комитет министерство ведомство агентство администрация правительство дума суд прокуратура полиция следствие дознание следователь дознаватель прокурор судья адвокат нотариус пристав понятой свидетель потерпевший обвиняемый подозреваемый ответчик истец заявитель представитель участник арендатор арендодатель поставщик подрядчик заказчик покупатель продавец клиент пациент потребитель производитель собственник владелец пользователь',
  'имущество собственность владение пользование распоряжение аренда наем дарение наследство завещание купля продажа поставка перевозка хранение ремонт строительство монтаж обслуживание эксплуатация износ амортизация транспорт автомобиль машина механизм оборудование техника аппарат прибор устройство установка инструмент приспособление система сеть коммуникация электроснабжение электричество провод кабель освещение отопление вентиляция водоснабжение канализация газ топливо вещество материал сырье продукция товар груз багаж посылка упаковка тара контейнер',
  'жизнь здоровье безопасность охрана защита опасность риск угроза травма смерть помощь спасение эвакуация пожар возгорание горение огонь пламя дым тление очаг воспламенение взрыв авария катастрофа происшествие затопление обрушение разрушение повреждение деформация коррозия вода огнетушитель гидрант ствол рукав шланг насос снаряжение расчет караул дежурство смена выезд прибытие локализация ликвидация тушение разведка',
  'причина обстоятельство факт событие случай последствие результат итог следствие вывод версия предположение мнение выбор цель задача функция назначение роль значение смысл сущность содержание вид тип категория класс группа род марка модель образец единица состояние положение качество свойство характеристика признак показатель параметр критерий стандарт информация сведения данные новость известие утверждение вопрос проблема тема предмет субъект отношение связь взаимодействие влияние воздействие изменение развитие процесс этап стадия фаза шаг действие поступок поведение деятельность мероприятие операция процедура последовательность метод способ путь вариант возможность основание повод источник ресурс запас резерв потенциал эффект эффективность польза выгода интерес',
  'являться становиться считаться называться представлять составлять образовывать формировать создавать строить делать производить изготовлять выполнять исполнять осуществлять реализовывать проводить вести заниматься работать трудиться служить действовать функционировать эксплуатировать использовать применять пользоваться употреблять расходовать тратить затрачивать получать приобретать брать доставать извлекать забирать принимать доставлять привозить перевозить транспортировать перемещать переносить отправлять посылать направлять передавать отдавать сдавать выдавать предоставлять присылать входить поступать приходить прибывать приезжать возвращаться возвращать уходить уезжать покидать начинать приступать продолжать возобновлять завершать заканчивать прекращать останавливать приостанавливать откладывать отменять аннулировать расторгать заключать подписывать оформлять регистрировать учитывать вносить записывать фиксировать отмечать указывать обозначать определять устанавливать выявлять обнаруживать находить уточнять проверять контролировать наблюдать следить осматривать исследовать изучать анализировать рассматривать оценивать сравнивать сопоставлять измерять взвешивать считать подсчитывать рассчитывать вычислять давать присваивать назначать утверждать согласовывать одобрять разрешать позволять запрещать препятствовать ограничивать обязывать требовать запрашивать просить обращаться подавать предъявлять доказывать подтверждать опровергать свидетельствовать показывать демонстрировать описывать излагать сообщать информировать уведомлять извещать оповещать предупреждать объявлять публиковать распространять пересылать отвечать реагировать влиять менять модифицировать преобразовывать улучшать совершенствовать повышать увеличивать снижать уменьшать сокращать экономить беречь оберегать обеспечивать гарантировать нести соблюдать нарушать соответствовать противоречить отличаться различаться совпадать подходить годиться включать содержать состоять заключаться относиться принадлежать касаться затрагивать интересоваться увлекаться любить уважать ценить доверять верить надеяться ожидать предвидеть предполагать допускать исключать устранять удалять убирать очищать мыть стирать сушить нагревать охлаждать кипятить топить греть освещать светить гореть тлеть воспламеняться взрываться разрушаться повреждаться ломаться отказывать находиться располагаться размещаться лежать стоять висеть происходить случаться возникать появляться формироваться развиваться расти расширяться исчезать пропадать прекращаться заканчиваться погибать умирать уничтожать сгорать выгорать загораться возгораться тушить локализовать ликвидировать спасать эвакуировать выводить выносить помогать оказывать звонить докладывать рапортовать доносить выяснять',
  'настоящий данный текущий предыдущий следующий последний первый второй третий указанный установленный выявленный обнаруженный проведенный примененный использованный полученный составленный подписанный зарегистрированный утвержденный согласованный оформленный выданный принятый переданный поврежденный уничтоженный сгоревший обгоревший разрушенный деформированный неисправный исправный надлежащий правильный верный точный полный неполный пустой свободный занятый закрытый открытый запертый целый новый старый молодой ранний поздний быстрый медленный большой маленький крупный мелкий небольшой значительный существенный важный главный основной второстепенный дополнительный вспомогательный общий отдельный частный конкретный определенный известный неизвестный скрытый явный очевидный возможный невозможный необходимый обязательный желательный допустимый разрешенный запрещенный законный незаконный виновный ответственный должностной служебный рабочий выходной праздничный учебный производственный технологический технический электрический газовый тепловой противопожарный аварийный опасный безопасный вредный ядовитый горючий взрывоопасный жилой нежилой административный бытовой хозяйственный подсобный складской офисный торговый коммерческий государственный муниципальный региональный федеральный местный городской сельский областной русский зарубежный иностранный международный внутренний внешний входной выходной верхний нижний левый правый средний центральный боковой передний задний северный южный восточный западный прямой ровный плоский объемный твердый мягкий жидкий газообразный сухой мокрый влажный горячий холодный теплый светлый темный белый черный красный синий зеленый желтый серый коричневый металлический деревянный бетонный кирпичный стеклянный пластиковый бумажный картонный письменный устный печатный рукописный электронный официальный неофициальный личный публичный конфиденциальный материальный физический юридический финансовый экономический тяжелый легкий серьезный подобный аналогичный одинаковый различный разный иной прочий остальной любой каждый некоторый соответствующий самостоятельный',
  'место средство состав участие явление телефон факс почта сайт реквизиты преступление источник обращение старший младший лейтенант капитан майор полковник генерал генеральный представитель округ просьба профилактика чрезвычайный обстановка фиксировать иллюстрация таблица резолюция технология обследование доверительный полис устав судимость'
].join(' ');
/* Основа: отбрасываем -ться/-ть/-ся и конечные гласные («обстановка» → «обстановк», «получить» → «получ»). */
const lexStem = w => w.replace(/(?:ться|ть|ся|сь|й)$/, '').replace(/[аеёиоуыэюя]+$/, '').replace(/ё/g, 'е');
const RU_LEX = new Map();                                            // первые 3 буквы основы → основы словаря
for (const w of RU_LEX_WORDS.split(/\s+/)) {
  const s = lexStem(w);
  if (s.length < 3) continue;
  const k = s.slice(0, 3);
  if (!RU_LEX.has(k)) RU_LEX.set(k, []);
  if (!RU_LEX.get(k).includes(s)) RU_LEX.get(k).push(s);
}

/* Слово знакомо словарю: служебное, аббревиатура или слово на основе из словаря с окончанием.
   Последняя буква основы может отличаться («является» ← «являться»), за основой — не больше
   7 букв окончания («соответствии»). Короткие основы («год», «акт») узнаём только в коротких
   словах, иначе «год» вытащит любое «год…». */
function isKnownWord(tok) {
  const raw = String(tok == null ? '' : tok);
  const w = raw.toLowerCase().replace(/ё/g, 'е').replace(/[^a-zа-я]/g, '');
  if (w.length < 4) return true;
  if (STOP_RU.has(w) || STOP_EN.has(w) || CAPS_ABBR.has(w)) return true;
  if (!/[а-я]/.test(w)) return true;                                 // не кириллица — русским словарём не судим
  if (/^[А-ЯЁA-Z]{2,5}$/.test(raw.replace(/[^\p{L}]/gu, ''))) return true;   // УПК, ООО, BMW
  const base = x => x.replace(/(?:ся|сь|ть|ти|й)$/, '').replace(/[аеиоуыэюя]+$/, '');
  const onStem = c => {
    const list = RU_LEX.get(c.slice(0, 3)) || [];
    return list.some(s => {
      let i = 0;
      while (i < c.length && i < s.length && c[i] === s[i]) i++;
      const tail = c.length - i;                                     // letters beyond the matched part of the stem
      const maxTail = s.length <= 4 ? 3 : 7;                         // «год» → «года», but not «годование»
      return (i === s.length && tail <= maxTail && c.length >= s.length - 3)
          || (s.length >= 6 && i === s.length - 1 && tail <= 3 && c.length >= s.length - 3);   // «является» ← «являться»
    });
  };
  const c = base(w);
  if (onStem(c)) return true;
  const un = c.replace(/^(?:пере|при|про|пред|под|раз|роз|воз|из|ис|вы|на|за|по|до|об|от|со|у|о)/, '');
  return un.length >= 4 && onStem(un);                               // «сделал» → «делал»
}

/* Английский — тот же приём: частые слова + окончание (-s, -ed, -ing, -ly…). Ими судим страницу,
   где нет ни одного знакомого русского слова: почерк распознаватель часто превращает в латинские псевдослова. */
const EN_LEX = new Set([
  'time year day month week hour minute date number amount total sum part place',
  'point case fact example kind sort type way method form level stage step process',
  'result effect change difference work job task business company firm organization institution agency office',
  'department service system program project plan order rule law regulation policy standard requirement document',
  'record report letter notice message statement request application agreement contract invoice receipt account payment',
  'budget cost price value rate tax profit loss income expense fund asset property material',
  'product goods customer client user owner manager director employee worker staff people person child',
  'man woman family member partner supplier address administration article authority bank benefit bill board',
  'building car care center century chairman charge chief city class committee community conference contact',
  'council country county court cover culture cup current data decision design development door duty',
  'education effort energy engineering environment equipment estate event evidence exchange experience father fee figure',
  'fire food foot force foundation free friend future game girl glass government group growth',
  'health help history home house housing idea image improvement increase industry injury instruction insurance',
  'intent interest investment issue joint journal judge jury justice key knowledge lab lawyer leadership',
  'life light line link list literature love machine magazine management market marriage matter measure',
  'meeting memory metal model money motion name nation nature need news note object observation',
  'officer opinion outcome page party patient percent performance piece politics population position power practice',
  'presence president pressure quality question radio reader reality reason reference region relationship religion research',
  'resource response revenue right river road role room sale sample scale school science section',
  'security series shape share side site situation society son source space state status structure',
  'stock story stress student study style subject success support table teacher teaching technology television',
  'term test theory thing thought today topic town trade traffic training treatment trial use',
  'vehicle war watch water weight west window word world writer action activity area body',
  'book camera direction east field ground hand head hospital hotel human husband instrument intention',
  'length local north oil operation original painting perhaps picture prefer press problem production professor',
  'protection public purpose reading responsibility station , also just only own same such very',
  'too can could may might must shall should will would about above across after',
  'against along among around because before behind below beneath beside between beyond during except',
  'inside outside toward through under until upon within without new old good bad high',
  'low big small large little long short early late hard easy strong weak wrong',
  'young great important private major general special common normal possible necessary national international federal',
  'official financial economic legal political social cultural technical industrial commercial environmental safe dangerous full',
  'empty open closed busy available useful allow answer apply ask become believe bring build',
  'buy carry check choose clear close cold complete consider continue control cook count create',
  'cut decide develop die disappear discover draw dream drive drop earn eat explain explore',
  'fall fill find finish fly follow forget gain get give go grow happen hate',
  'hear hide hit hold hope hurt imagine improve include introduce invent invite join jump',
  'keep kick kill know land last laugh lay lead learn leave lend let lie',
  'like listen live look lose make manage mark mean meet miss move offer pass',
  'pay play pour prepare pull push put raise reach read realize receive reduce remain',
  'remember repeat reply require rest return ride ring rise run save say search see',
  'sell send serve set shake shine shoot show shout sing sit sleep smile speak',
  'spell spend stand start stay steal stop succeed suggest swim take talk teach tell',
  'think throw touch travel try turn understand visit vote wait walk want wave wear',
  'win wish wonder write'
].join(' ').split(/\s+/));
function isKnownEnWord(tok) {
  const raw = String(tok == null ? '' : tok);
  const w = raw.toLowerCase().replace(/[^a-z']/g, '').replace(/'/g, '');
  if (w.length < 4) return true;
  if (STOP_EN.has(w)) return true;
  if (/^[A-Z]{2,5}$/.test(raw.replace(/[^A-Za-z]/g, ''))) return true;
  const stem = w.replace(/(?:'s|s|es|ed|ing|ly|er|est|ion|ions|al|ity|ment)$/, '');
  return EN_LEX.has(w) || (stem.length >= 3 && (EN_LEX.has(stem) || EN_LEX.has(stem.slice(0, -1))));
}
/* Служебные слова прочих языков: если страница на них похожа, русским и английским словарём её не судим —
   иначе французская или украинская страница ждала бы та же участь, что и псевдослова.
   FX_WORDS — языки латиницей (сравниваем без диакритики), FX_CYR — буквы кириллицы вне русского алфавита. */
const FX_WORDS = new Set(('de la le et les des est une dans pour que sur avec pas au par en du ce il elle ils sont cette son sa ses ne plus mais comme'
  + ' der die das und mit fur von den dem des ein eine nicht ist auf zu bei durch um uber als wie nach vor seit'
  + ' el los del se por un una para con no su al lo como mas pero sus di che per della sono nel si da anche gli o do dos das em'
  + ' van het een voor op zijn niet nie na jest przez jako i w ta do ze sa ale od czy'
  + ' ve bir bu icin ile olarak daha cok').split(/\s+/));
const FX_CYR = new Set('іїєґўјљњћђџ'.split(''));
const stripDiacritics = s => s.normalize('NFD').replace(/[̀-ͯ]/g, '');

function scriptStats(s) {
  let cyr = 0, lat = 0;
  for (const ch of String(s)) { if (/[\u0400-\u04FF]/.test(ch)) cyr++; else if (/[A-Za-z]/.test(ch)) lat++; }
  return { cyr, lat };
}

/* Очищенное слово или '' (слово — шум). conf: 0–100, minConf: порог, cyrContext: текст в основном кириллический */
function cleanOcrToken(text, conf, minConf, cyrContext) {
  let t = String(text == null ? '' : text).trim();
  if (!t || conf < minConf || NOISE_CHARS.test(t)) return '';
  let core = t.replace(EDGE_PUNCT, '');
  const letters = (core.match(/\p{L}/gu) || []).length;
  if (!letters) return /\d/.test(core) ? t : (/^(?:№|—|–|-)$/.test(t) ? t : '');   // цифры оставляем, одинокая пунктуация — шум
  const st = scriptStats(core);
  if (st.cyr && st.lat) {                                    // смесь алфавитов в одном слове
    if (st.cyr < st.lat) return '';
    const fixed = core.replace(/[A-Za-z]/g, c => LAT_LIKE[c] || c);   // «Дoговop» → «Договор»
    if (/[A-Za-z]/.test(fixed)) return '';
    t = t.replace(core, fixed); core = fixed;
  }
  const isCyr = /[\u0400-\u04FF]/.test(core), isLat = /[A-Za-z]/.test(core);
  if (isLat && !isCyr && cyrContext && !(conf >= 85 && letters >= 3)) return '';     // латиница в русском тексте — почти всегда шум
  if (letters <= 2 && !/\d/.test(core) && !KEEP_SHORT.has(core.toLowerCase()) && conf < 85) return '';
  if (letters >= 5 && !(isCyr ? RU_VOWELS : EN_VOWELS).test(core)) return '';        // длинное слово без гласных
  if (/(.)\1{3,}/u.test(core)) return '';                                            // «ааааа», «-----»
  if (isCyr && letters >= 4 && RU_IMPOSSIBLE.test(core.toLowerCase())) return '';    // нарушает правила русской орфографии → ошибка распознавания
  return t;
}

/* ============================================================
   Распознавание текста: Indra (локальный движок univerter_server.py).
   ============================================================ */
function ocrUnavailable(kind, detail) {
  const msg = kind === 'server'
    ? 'Для распознавания нужен локальный движок: запустите «py univerter_server.py --open» (см. README).'
    : kind === 'indra'
      ? 'Indra не установлена: выполните «py install_indra.py», затем перезапустите univerter_server.py.'
      : `Indra недоступна: ${detail || 'неизвестная ошибка'}`;
  const e = new Error(msg);
  e.ocrUnavailable = true;
  return e;
}
function ocrEngineReady() { return typeof helperInfo !== 'undefined' && !!helperInfo && !!helperInfo.indra && helperInfo.indra_state !== 'error'; }

/* Агрессивная склейка слов: части слова соединяются даже если между ними большие пробелы.
   «С у м м ы» → «Суммы», «2 0 2 4» → «2024», а также короткие фрагменты разрядки. */
function normalizeSpacing(text) {
  const src = String(text == null ? '' : text).replace(/\u00A0/g, ' ').replace(/[\t\r\n]+/g, ' ').trim();
  if (!src) return '';

  const isLetter = t => /^\p{L}$/u.test(t);
  const isDigit = t => /^\d$/.test(t);
  const isShort = t => t.length <= 2 && /^[\p{L}\d]+$/u.test(t);

  /* В разрядке «С у м м ы  п р о п и с ь ю» одиночный пробел — внутри слова,
     двойной — между словами. Склейку делаем внутри куска, разрезанного по 2+ пробелам:
     иначе двойные пробелы схлопываются раньше и границы слов теряются. */
  const collapse = (part) => {
    const toks = part.split(' ').filter(Boolean);
    if (toks.length < 2) return toks.join(' ');
    const out = [];
    let i = 0;
    while (i < toks.length) {
      // Склеиваем последовательность одиночных букв или цифр (от 2 штук)
      if (isLetter(toks[i]) || isDigit(toks[i])) {
        const kind = isLetter(toks[i]) ? isLetter : isDigit;
        let j = i;
        while (j < toks.length && kind(toks[j])) j++;
        if (j - i >= 2) {
          out.push(toks.slice(i, j).join(''));
          i = j;
          continue;
        }
      }
      // Склеиваем 3+ коротких фрагмента подряд (разрядка)
      if (isShort(toks[i])) {
        let j = i, shortCount = 0;
        while (j < toks.length && isShort(toks[j])) { shortCount++; j++; }
        if (shortCount >= 3) {
          out.push(toks.slice(i, j).join(''));
          i = j;
          continue;
        }
      }
      out.push(toks[i]);
      i++;
    }
    return out.join(' ');
  };

  return src.split(/ {2,}/).map(collapse).filter(Boolean).join(' ');
}

/* Склеивает фрагменты одной строки по вертикальной координате, даже если между ними большой горизонтальный промежуток */
function mergeDistantLineParts(lines) {
  if (!lines || lines.length < 2) return lines || [];
  const sorted = [...lines].sort((a, b) => {
    if (!a.box || !b.box) return 0;
    const ay = (a.box[1] + a.box[3]) / 2, by = (b.box[1] + b.box[3]) / 2;
    if (Math.abs(ay - by) > 10) return ay - by;
    return a.box[0] - b.box[0];
  });
  const merged = [];
  let cur = null;
  for (const l of sorted) {
    if (!l.box || !l.text || l.rr) { if (cur) { merged.push(cur); cur = null; } merged.push(l); continue; }   // перечитанная строка — целая строка своей вырезки
    const cy = (l.box[1] + l.box[3]) / 2;
    const h = Math.max(4, l.box[3] - l.box[1]);
    if (cur && Math.abs(cy - cur._cy) < Math.max(10, h * 0.7)) {
      cur.text = (cur.text + ' ' + l.text).replace(/ +/g, ' ').trim();
      cur.box[0] = Math.min(cur.box[0], l.box[0]);
      cur.box[1] = Math.min(cur.box[1], l.box[1]);
      cur.box[2] = Math.max(cur.box[2], l.box[2]);
      cur.box[3] = Math.max(cur.box[3], l.box[3]);
    } else {
      if (cur) merged.push(cur);
      cur = { ...l, text: String(l.text), box: [...l.box], _cy: cy };
    }
  }
  if (cur) merged.push(cur);
  return merged;
}

function base64ToBlob(b64, type) {
  const bin = atob(b64), u8 = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
  return new Blob([u8], { type });
}

/* Рамка строки → [x0, y0, x1, y1] (если пришло [x, y, ширина, высота] — пересчитываем) */
function normalizeBox(b) {
  if (!Array.isArray(b) || b.length < 4 || b.some(v => !Number.isFinite(v))) return null;
  let [x0, y0, x1, y1] = b;
  if (x1 <= x0 || y1 <= y0) { x1 = x0 + Math.abs(b[2]); y1 = y0 + Math.abs(b[3]); }
  return x1 > x0 && y1 > y0 ? [x0, y0, x1, y1] : null;
}

async function indraRecognize(canvas) {
  if (typeof helperInfo === 'undefined' || !helperInfo) throw ocrUnavailable('server');
  if (!helperInfo.indra) throw ocrUnavailable('indra');
  if (helperInfo.indra_state === 'error') throw ocrUnavailable('error', helperInfo.indra_error);
  const blob = await canvasToBlob(canvas, 'image/jpeg', 0.92);
  const res = await rejectOnStop(fetchAbortable(`${helperInfo.url}/ocr`,
    { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: blob },
    CONFIG.ocrPageTimeout, 'Indra'));
  let j = null;
  try { j = await res.json(); } catch (e) { /* не JSON */ }
  if (!res.ok || !j || !j.ok) {
    if (j && j.code === 'indra_missing') throw ocrUnavailable('indra');
    throw new Error((j && j.error) || `Indra: HTTP ${res.status}`);
  }
  return j;
}

/* Разбор ответа Indra: строки с уверенностью и разметкой → очищенный текст, заголовки, слова для текстового слоя */
function formatIndraResult(res) {
  // Сначала склеиваем фрагменты одной строки, даже если между ними большой промежуток
  // Рамки приводим к [x0, y0, x1, y1] ДО склейки: mergeDistantLineParts считает
  // box[2] правым краем, поэтому для формата [x, y, ширина, высота] рамка ломалась.
  const preNormalized = (res.lines || [])
    .map(l => ({ box: normalizeBox(l.box), conf: l.conf, text: l.text }))
    .filter(l => l.box);
  const rawLines = mergeDistantLineParts(preNormalized);
  const lines = rawLines.map(l => ({ box: l.box, conf: Number(l.conf), text: normalizeSpacing(l.text) }))
    .filter(l => l.text && l.box);
  for (const l of lines) if (!Number.isFinite(l.conf)) l.conf = 100;

  let cyrN = 0, latN = 0;                                             // алфавит документа — по уверенным строкам
  for (const l of lines) if (l.conf >= CONFIG.ocrLineMinConf) { const s = scriptStats(l.text); cyrN += s.cyr; latN += s.lat; }
  const cyrContext = cyrN > 0 && cyrN >= latN;
  const pageCyr = cyrN + latN > 0 && cyrContext, pageLatin = cyrN + latN > 0 && !cyrContext;

  /* Языковая проверка. Псевдослова, в которые распознаватель превращает почерк и обрезки строк,
     приходят с той же уверенностью, что и печатный текст, — по уверенности их не отсеять.
     Язык страницы узнаём по знакомым словам каждого словаря (псевдослова не знакомы никому), а не
     по числу букв: бланк с русскими подписями и почерком, прочитанным латиницей, — русская страница. */
  const foreignWord = t => [...t].some(ch => /\p{L}/u.test(ch) && !/[A-Za-z\u0400-\u04FF]/.test(ch));
  if (pageCyr || pageLatin) {                                        // тайские, арабские… буквы на странице латиницей/кириллицей — шум
    for (const l of lines) l.text = l.text.split(' ').filter(t => !foreignWord(t)).join(' ');
  }
  const bare = t => t.toLowerCase().replace(/[^a-zа-яёіїєґўјљњћђџ]/g, '');
  const rawToks = lines.flatMap(l => l.text.split(' '));
  const toks = rawToks.map(bare);
  const knownRu = toks.filter(t => /^[а-яё]+$/.test(t) && t.length >= 4 && isKnownWord(t)).length;
  const knownEn = toks.filter(t => /^[a-z]+$/.test(t) && t.length >= 4 && isKnownEnWord(t)).length;
  const fxEvidence = toks.filter(t => t.length >= 2 && FX_WORDS.has(stripDiacritics(t))).length;   // служебные слова языков латиницей
  const foreignCyr = toks.filter(t => [...t].some(ch => FX_CYR.has(ch))).length;             // слова с буквами вне русского алфавита
  const diacritics = rawToks.filter(t => /[àáâãäåèéêëìíîïòóôõöùúûüýÿñçšžřčťďňůěĺŕķģżźćłąęśğış]/i.test(t)).length;
  const otherLang = (fxEvidence >= 3 && fxEvidence >= Math.max(knownRu, knownEn))      // французский, немецкий, испанский…
                 || (foreignCyr >= 3 && foreignCyr >= knownRu)                          // украинский, сербский…
                 || (diacritics >= 3 && diacritics >= Math.max(knownRu, knownEn));     // чешский, польский, румынский…
  let mode;                                                          // каким словарём судим строки
  if (otherLang) mode = 'other';                                     // другой язык — не судим
  else if (knownRu >= 2 && knownRu >= knownEn) mode = 'ru';
  else if (knownEn >= 3) mode = 'en';
  else mode = cyrN >= latN ? 'ru' : 'en';                            // ни одного знакомого слова: страница почти наверняка из псевдослов
  const ruPage = mode === 'ru' || (mode === 'other' && cyrContext);                    // «русская» = по знакомым словам, не по буквам
  const lineIsNoise = l => {
    const s = scriptStats(l.text);
    if (ruPage && s.lat >= 6 && s.lat >= s.cyr * 4 && !/@|https?:|www\./i.test(l.text)) return true;   // латиница на русской странице
    if (!ruPage && s.cyr >= 6 && s.cyr >= s.lat * 4) return true;                                     // кириллица на странице латиницей
    if (mode === 'other') return false;
    // 3+ слова от 5 букв — и ни одного настоящего. Короткие служебные («и», «в», «this») не в счёт:
    // в строке из псевдослов они случаются, а настоящую строку вытягивает именно длинное слово.
    // Словарь невелик: строке, в которой распознаватель уверен (перекошенные строки он читает с
    // уверенностью ниже 93), верим и без словаря — но не на странице, сплошь состоящей из псевдослов
    if (l.conf >= CONFIG.ocrDictMinConf && !pseudoPage) return false;
    const long = l.text.split(' ').map(bare).filter(t => t.length >= 5 && (mode === 'ru' ? /^[а-яё]+$/ : /^[a-z]+$/).test(t));
    return long.length >= 3 && !long.some(mode === 'ru' ? isKnownWord : isKnownEnWord);
  };
  // страница из одних псевдослов: длинных слов не меньше десятка и почти ни одного знакомого —
  // тогда словарь судит и те строки, в которых распознаватель уверен
  const pageToks = toks.filter(t => t.length >= 4 && (mode === 'ru' ? /^[а-яё]+$/ : /^[a-z]+$/).test(t));
  const pseudoPage = mode !== 'other' && pageToks.length >= 12 && knownRu + knownEn <= 0.1 * pageToks.length;
  const blocks = (res.blocks || []).map(b => ({ label: String(b.label || ''), box: normalizeBox(b.bbox) })).filter(b => b.box);
  const blockOf = l => {
    const cx = (l.box[0] + l.box[2]) / 2, cy = (l.box[1] + l.box[3]) / 2;
    let best = -1;
    blocks.forEach((b, i) => { if (cx >= b.box[0] && cx <= b.box[2] && cy >= b.box[1] && cy <= b.box[3]) best = i; });
    return best;
  };
  const cleanLine = (l, minConf) => {
    const toks = l.text.split(' ');
    const kept = toks.map(t => cleanOcrToken(t, l.conf, minConf, cyrContext)).filter(Boolean);
    const letters = kept.reduce((n, k) => n + (k.match(/\p{L}/gu) || []).length, 0);
    const digits = kept.reduce((n, k) => n + (k.match(/\d/g) || []).length, 0);
    if (!kept.length || letters + digits < 3 || kept.length / toks.length < 0.5) return null;   // строка в основном из шума
    return { text: kept.join(' '), n: kept.length, weight: letters + digits * 0.5 };
  };

  const items = lines.filter(l => l.text).map(l => {
    const bi = blockOf(l);
    return { l, block: bi, label: bi >= 0 ? blocks[bi].label : '', lo: cleanLine(l, CONFIG.ocrLineMinConf), hi: cleanLine(l, CONFIG.ocrTitleMinConf), drop: lineIsNoise(l) };
  });

  let goodWords = 0, weight = 0, totalWords = 0, confSum = 0, confN = 0, totalWeight = 0;
  const detectedLines = items.filter(it => (it.l.text.match(/\p{L}/gu) || []).length >= 3).length;
  for (const it of items) {
    totalWords += it.l.text.split(' ').length;
    if (!it.lo) continue;
    totalWeight += it.lo.weight;
    if (it.drop) continue;
    goodWords += it.lo.n; weight += it.lo.weight; confSum += it.l.conf; confN++;
  }
  // Надёжность — доля текста, пережившая языковую проверку. На странице с почерком она мала:
  // тогда распознанным текстом не пользуемся (в DOCX идёт сама страница, имя — по шаблону).
  // Обрезок фото узнаём по строкам, доходящим до края картинки. Одного касания мало — так выглядит
  // и скан, обрезанный вплотную к тексту; нужен ещё признак среза: слово у края, которого нет в словаре.
  const W = Number(res.width) || 0;
  const textItems = items.filter(it => (it.l.text.match(/\p{L}/gu) || []).length >= 3);
  const atEdge = b => W > 0 && b[0] >= -W * 0.02 && b[2] <= W * 1.02 && (b[0] <= W * 0.02 || b[2] >= W * 0.98);   // рамки вне картинки — не край
  const edgeItems = textItems.filter(it => atEdge(it.l.box));
  const edgeShare = textItems.length ? edgeItems.length / textItems.length : 0;
  const knownWord = mode === 'ru' ? isKnownWord : isKnownEnWord;
  const longWord = t => { const w = bare(t); return w.length >= 4 && (mode === 'ru' ? /^[а-яё]+$/ : /^[a-z]+$/).test(w); };
  const cut = edgeItems.filter(it => {
    const toks = it.l.text.split(' ').filter(Boolean), b = it.l.box;
    if (!toks.length || mode === 'other') return false;
    if (b[0] <= W * 0.02 && longWord(toks[0]) && !knownWord(toks[0])) return true;
    return b[2] >= W * 0.98 && longWord(toks[toks.length - 1]) && !knownWord(toks[toks.length - 1]);
  }).length;
  const cutShare = edgeItems.length ? cut / edgeItems.length : 0;
  const cropped = edgeShare >= CONFIG.ocrCroppedEdgeShare && cutShare >= CONFIG.ocrCroppedCutShare;
  const keptShare = totalWeight ? weight / totalWeight : 0;
  const quality = { mode, goodWords, totalWords, weight, avgConf: confN ? confSum / confN : 0, detectedLines, keptShare, edgeShare, cutShare, cropped,
                    useful: goodWords >= CONFIG.ocrUsefulMinWords && weight >= CONFIG.ocrUsefulMinLetters,
                    reliable: !cropped && weight >= CONFIG.ocrReliableMinLetters && keptShare >= CONFIG.ocrReliableShare };

  const isHeader = label => /^(?:section-header|title)$/i.test(label);
  const isRunning = label => /^page-(?:header|footer)$/i.test(label);       // колонтитулы и номера страниц — не содержимое
  const assemble = (pick, marks) => {
    const out = []; let lastBlock = null;
    for (const it of items) {
      const t = !it.drop && it[pick] && it[pick].text;
      if (!t || isRunning(it.label)) continue;
      if (lastBlock !== null && it.block !== lastBlock) out.push('');
      lastBlock = it.block;
      out.push(marks && isHeader(it.label) ? '## ' + t : t);
    }
    return out.join('\n').replace(/\n{3,}/g, '\n\n').trim();
  };

  const headings = [];                                                 // настоящие заголовки по разметке страницы
  let cur = null;
  for (const it of items) {
    if (!it.drop && isHeader(it.label) && it.hi) {
      if (cur && cur.block === it.block) cur.text += ' ' + it.hi.text; else { cur = { block: it.block, text: it.hi.text }; headings.push(cur); }
    }
  }

  const wordLines = [];                                                // слова для невидимого текстового слоя PDF
  for (const it of items) {
    if (!it.lo || it.drop || isRunning(it.label)) continue;
    const toks = it.l.text.split(' '), [x0, y0, x1, y1] = it.l.box;
    const total = toks.reduce((n, t) => n + t.length + 1, 0) - 1 || 1;
    let off = 0; const row = [];
    for (const t of toks) {
      const a = x0 + (x1 - x0) * off / total, b = x0 + (x1 - x0) * (off + t.length) / total;
      off += t.length + 1;
      const c = cleanOcrToken(t, it.l.conf, CONFIG.ocrLineMinConf, cyrContext);
      if (c) row.push({ text: c, bbox: { x0: a, y0, x1: b, y1 } });
    }
    if (row.length) wordLines.push(row);
  }

  /* Макет страницы для DOCX: строки в порядке чтения с рамками, блоки Indra, расчерченные таблицы.
     Токены здесь чистятся мягче, чем в тексте для MD и имени: коды, латиница и короткие слова нужны
     для воссоздания структуры, а псевдослова отсекает построчная проверка. */
  const layoutToken = (t, conf) => {
    t = String(t == null ? '' : t).trim();
    if (!t) return '';
    let core = t.replace(EDGE_PUNCT, '');
    if (!/[\p{L}\d]/u.test(core)) return /[«»()№]|\d/.test(core) ? t : '';
    if (conf < CONFIG.ocrLineMinConf) return '';
    const st = scriptStats(core);
    if (st.cyr && st.lat && st.cyr >= st.lat) t = t.replace(core, core.replace(/[A-Za-z]/g, c => LAT_LIKE[c] || c));
    return t;
  };
  const litems = (res.lines || []).map((l, i) => {
    const conf = Number.isFinite(Number(l.conf)) ? Number(l.conf) : 100;
    let text = l.text ? normalizeSpacing(String(l.text)) : '';
    if (pageCyr || pageLatin) text = text.split(' ').filter(t => !foreignWord(t)).join(' ');
    const box = normalizeBox(l.box);
    return { i, box, conf, ang: Number(l.ang) || 0, ih: Number(l.ih) || 0, t: Number.isInteger(l.t) ? l.t : null, label: '', block: -1, pic: !!l.pic, rr: !!l.rr,
             text: box ? text.split(' ').map(t => layoutToken(t, conf)).filter(Boolean).join(' ') : '' };
  });
  for (const it of litems) it.drop = !it.text || (it.t == null && lineIsNoise(it));
  const inBox = (c, box) => c && c[0] >= box[0] && c[0] <= box[2] && c[1] >= box[1] && c[1] <= box[3];
  const centre = it => it.box ? [(it.box[0] + it.box[2]) / 2, (it.box[1] + it.box[3]) / 2] : null;
  const layoutBlocks = [];
  let cursor = 0, prevBlock = -1;
  for (const b of (res.blocks || [])) {
    const box = normalizeBox(b.bbox);
    if (!box) continue;
    const label = String(b.label || ''), idx = [];
    const adopt = it => { it.block = layoutBlocks.length; it.label = label; idx.push(it.i); };
    if (b.rr) { layoutBlocks.push({ label, box, items: idx, rr: true }); continue; }   // блок перечитанной мелкой печати: строки приходят с ним
    if (!/^picture$/i.test(label)) {
      // строка, разделённая надвое уже после разметки блоков (детектор слил две строки), лежит в рамке предыдущего блока
      while (prevBlock >= 0 && cursor < litems.length && !litems[cursor].rr && inBox(centre(litems[cursor]), layoutBlocks[prevBlock].box) && !inBox(centre(litems[cursor]), box)) {
        const extra = litems[cursor];
        extra.block = prevBlock; extra.label = layoutBlocks[prevBlock].label;
        if (layoutBlocks[prevBlock].items[layoutBlocks[prevBlock].items.length - 1] !== extra.i) layoutBlocks[prevBlock].items.push(extra.i);
        cursor++;
      }
      // блоки делят порядок чтения на идущие подряд строки: их столько же, сколько строк в тексте блока
      for (let k = Math.max(1, String(b.text || '').split('\n').length); k > 0 && cursor < litems.length; k--, cursor++) {
        while (cursor < litems.length && litems[cursor].rr) cursor++;   // строка повторного чтения (мелкая печать) — вне счёта: её блок идёт по рамке
        if (cursor >= litems.length) break;
        adopt(litems[cursor]);
      }
      prevBlock = layoutBlocks.length;
    }
    layoutBlocks.push({ label, box, items: idx });
  }
  for (const it of litems) if (it.block < 0 && it.box) {       // счёт строк разошёлся: строка относится к блоку, в рамку которого попадает её центр
    let owner = -1;                                                // (последнему из таких — блок перечитанной мелкой печати идёт после блоков движка)
    layoutBlocks.forEach((b, bi) => { if (inBox(centre(it), b.box) && (!it.rr || b.rr)) owner = bi; });   // перечитанная строка — только в свой блок (рамки прежних обрывков лежат там же)
    if (owner >= 0) { it.block = owner; it.label = layoutBlocks[owner].label; if (layoutBlocks[owner].items[layoutBlocks[owner].items.length - 1] !== it.i) layoutBlocks[owner].items.push(it.i); }
  }

  const layout = { width: Number(res.width) || 0, height: Number(res.height) || 0, items: litems, blocks: layoutBlocks,
                   pictures: layoutPictures(res.pictures), frame: normalizeBox(res.frame), tables: layoutTables(res.tables, litems), shades: layoutShades(res.shades) };

  return { text: assemble('lo', true), titleText: assemble('hi', false), headings: headings.map(h => h.text), wordLines, quality, layout };
}

/* Распознавание изображения: отправляем в Indra, получаем очищенный текст, заголовки, рамки; страница выпрямлена сервером */
async function ocrCanvas(sourceCanvas, onProgress) {
  throwIfStopped();
  const report = (p, m) => { if (onProgress) onProgress(p, m); };
  report(15, 'Отправка изображения в Indra...');
  const res = await indraRecognize(sourceCanvas);
  throwIfStopped();
  report(85, 'Анализ результата...');
  let display = sourceCanvas;
  if (res.aligned) display = await loadImageToCanvas(base64ToBlob(res.aligned, 'image/jpeg'));   // выпрямленная картинка: рамки лежат на ней
  try {
    const st = formatIndraResult(res);
    report(100, 'Готово');
    return { text: st.text, confidence: st.quality.avgConf, angle: res.rotation || 0,
             wordLines: st.wordLines, quality: st.quality, titleText: st.titleText, headings: st.headings,
             layout: st.layout, canvas: display, width: display.width, height: display.height };
  } catch (e) {
    if (display !== sourceCanvas) releaseCanvas(display);
    throw e;
  }
}



/* Страница PDF — цельная картинка (скан): её растр в родном разрешении, без пересчёта при рендере страницы —
   распознавание получается таким же, как у файла картинки. Не скан — null */
async function scanPageBitmap(page) {
  try {
    const ops = await page.getOperatorList(), O = pdfjsLib.OPS || {};
    const names = [];
    for (let i = 0; i < ops.fnArray.length; i++) {
      if (ops.fnArray[i] === O.paintImageXObject) names.push(ops.argsArray[i][0]);
      else if ([O.paintInlineImageXObject, O.paintImageMaskXObject, O.paintImageXObjectRepeat, O.paintInlineImageXObjectGroup].includes(ops.fnArray[i])) return null;
    }
    if (names.length !== 1) return null;
    const vp = page.getViewport({ scale: 1 }), aspect = vp.width / vp.height;
    let img = page.objs.get(names[0]);
    if (!img) img = await new Promise(res => page.objs.get(names[0], res));
    if (!img || !(img.width > 0 && img.height > 0) || Math.abs(img.width / img.height - aspect) > 0.06 * aspect) return null;   // картинка не на всю страницу
    if (Math.max(img.width, img.height) < 1200 || img.width * img.height > CONFIG.maxCanvasArea || Math.max(img.width, img.height) > CONFIG.maxCanvasSide) return null;
    const c = document.createElement('canvas');
    c.width = img.width; c.height = img.height;
    const ctx = c.getContext('2d', { willReadFrequently: true });
    if (img.bitmap) {
      ctx.drawImage(img.bitmap, 0, 0);
    } else {
      const n = img.width * img.height, rgba = new Uint8ClampedArray(n * 4), d = img.data, bpp = img.kind === 3 ? 4 : img.kind === 2 ? 3 : 1;
      for (let i = 0, j = 0; i < n; i++, j += bpp) {
        rgba[4 * i] = bpp === 1 ? (d[j] ? 255 : 0) : d[j];
        rgba[4 * i + 1] = bpp === 3 ? d[j + 1] : rgba[4 * i];
        rgba[4 * i + 2] = bpp === 3 ? d[j + 2] : rgba[4 * i];
        rgba[4 * i + 3] = 255;
      }
      ctx.putImageData(new ImageData(rgba, img.width, img.height), 0, 0);
    }
    return c;
  } catch (e) { return null; }
}

/* Сколько страниц PDF с текстовым слоем и сколько без него (скан, смесь). Локальный движок (pdf2docx) читает
   только текстовый слой: страницу-скан он вкладывает в DOCX картинкой, таблицы и текст теряются. */
async function pdfPageKinds(file) {
  const text = { text: 1, scan: 0 };                 // не удалось открыть — считаем текстовым: дальше решает конвертация
  if (typeof pdfjsLib === 'undefined') return text;
  const pdf = await openPdfQuiet(file);
  if (!pdf) return text;
  try {
    const kinds = { text: 0, scan: 0 };
    const n = pdf.numPages, step = n > 60 ? 10 : 1;     // в толстом файле — первая, последняя и каждая десятая
    for (let p = 1; p <= n; p++) {
      if (step > 1 && p > 3 && p < n && (p - 1) % step) continue;
      throwIfStopped();
      const page = await pdf.getPage(p);
      let t = '';
      try { t = await extractPageText(page); } catch (e) {}
      page.cleanup();
      kinds[t.replace(/\s/g, '').length >= CONFIG.minPageTextChars && isTextReadable(t) ? 'text' : 'scan']++;
    }
    return kinds;
  } catch (e) {
    if (stopRequested) throw e;
    return text;
  } finally { try { pdf.destroy(); } catch (e) {} }
}

async function openPdfSafe(file) {
  requireLib(typeof pdfjsLib !== 'undefined', 'pdf.js');
  file._passwordCancelled = false;
  const buffer = await file.arrayBuffer();
  const head = new Uint8Array(buffer, 0, Math.min(1024, buffer.byteLength));
  let sig = '';
  for (let i = 0; i < head.length; i++) sig += String.fromCharCode(head[i]);
  if (!sig.includes('%PDF-')) throw new Error('InvalidPDF: сигнатура %PDF не найдена');

  const task = pdfjsLib.getDocument({
    data: buffer,
    stopAtErrors: false,
    isEvalSupported: false,
    cMapUrl: `${PDFJS_BASE}/cmaps/`,
    cMapPacked: true,
    standardFontDataUrl: `${PDFJS_BASE}/standard_fonts/`,
    maxImageSize: 1024 * 1024 * 64
  });
  task.onPassword = (updatePassword, reason) => {
    const p = prompt(reason === 2 ? 'Неверный пароль:' : 'PDF защищён паролем:');
    if (p === null) {
      file._passwordCancelled = true;
      try { task.destroy(); } catch (e) {}
    } else updatePassword(p);
  };

  const pdf = await task.promise;
  const info = { pdf, pages: pdf.numPages, hasText: false, hasImages: false };
  try {
    const page = await pdf.getPage(1);
    try { info.hasText = (await extractPageText(page)).length > CONFIG.minPageTextChars; } catch (e) {}
    try {
      const ops = await page.getOperatorList();
      const O = pdfjsLib.OPS || {};
      const imageOps = [O.paintImageXObject, O.paintJpegXObject, O.paintInlineImageXObject,
                        O.paintImageXObjectRepeat, O.paintInlineImageXObjectGroup].filter(v => v !== undefined);
      info.hasImages = ops.fnArray.some(fn => imageOps.includes(fn));
    } catch (e) {}
    page.cleanup();
  } catch (e) { console.warn('Не удалось прочитать первую страницу:', e); }
  return info;
}

async function extractPageText(page) {
  const tc = await page.getTextContent();
  let out = '';
  for (const item of tc.items) {
    if (typeof item.str !== 'string') continue;
    out += item.str;
    out += item.hasEOL ? '\n' : ' ';
  }
  return out.replace(/[ \t]+\n/g, '\n').replace(/[ \t]{2,}/g, ' ').replace(/\n{3,}/g, '\n\n').trim();
}

async function renderPageAdaptive(pdf, pageNum, targetMaxSize = CONFIG.renderTargetPx) {
  const page = await pdf.getPage(pageNum);
  try { return await renderPageCanvas(page, targetMaxSize); } finally { page.cleanup(); }
}

async function renderPageCanvas(page, targetMaxSize = CONFIG.renderTargetPx, rotation) {
  const base = page.getViewport({ scale: 1, rotation });
  const maxSide = Math.max(base.width, base.height) || 1;
  let scale = clamp(targetMaxSize / maxSide, 0.4, 4);
  let viewport = page.getViewport({ scale, rotation });

  const limit = Math.min(
    CONFIG.maxCanvasSide / Math.max(viewport.width, viewport.height),
    Math.sqrt(CONFIG.maxCanvasArea / (viewport.width * viewport.height))
  );
  if (limit < 1) { scale *= limit; viewport = page.getViewport({ scale, rotation }); }

  const canvas = document.createElement('canvas');
  canvas.width = Math.max(1, Math.floor(viewport.width));
  canvas.height = Math.max(1, Math.floor(viewport.height));
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, canvas.width, canvas.height);
  try {
    await page.render({ canvasContext: ctx, viewport, background: '#ffffff' }).promise;
    return canvas;
  } catch (e) {                       // иначе полный бэкенг canvas ждёт GC (до ~50 МБ на страницу)
    releaseCanvas(canvas);
    throw e;
  }
}

async function processPdfPageRobust(pdf, pageNum, index, total, native = null) {
  const attempts = [];
  const targets = [CONFIG.renderTargetPx, 1500, 1000];
  if (native) {                                         // страница — цельная картинка скана: читается как есть, в родном разрешении
    const method = `OCR картинки скана (стр. ${pageNum})`;
    try {
      throwIfStopped();
      updateFileProgress(index, ((pageNum - 0.7) / total) * 100, `Стр. ${pageNum}/${total}: OCR...`);
      const ocr = await ocrCanvas(native);
      if (ocr.canvas !== native) releaseCanvas(native);
      attempts.push({ method, success: true, confidence: ocr.confidence });
      if (ocr.quality && (ocr.quality.useful || ocr.quality.detectedLines >= CONFIG.ocrPageMinLines)) {
        return { text: ocr.text, canvas: ocr.canvas, wordLines: ocr.wordLines, angle: ocr.angle, quality: ocr.quality, titleText: ocr.titleText, headings: ocr.headings, layout: ocr.layout, attempts };
      }
      releaseCanvas(ocr.canvas);                        // с картинки не снято ничего — страница читается с обычного рендера
    } catch (err) {
      releaseCanvas(native);
      if (stopRequested || (err && err.ocrUnavailable)) throw err;
      attempts.push({ method, success: false, error: err.message });
    }
  }

  for (let k = 0; k < targets.length; k++) {
    throwIfStopped();
    let canvas = null;
    const label = `Рендер ${targets[k]}px + OCR (стр. ${pageNum})`;
    try {
      updateFileProgress(index, ((pageNum - 1) / total) * 100, `Стр. ${pageNum}/${total}: рендер...`);
      canvas = await renderPageAdaptive(pdf, pageNum, targets[k]);
      updateFileProgress(index, ((pageNum - 0.7) / total) * 100, `Стр. ${pageNum}/${total}: OCR...`);
      const ocr = await ocrCanvas(canvas);
      attempts.push({ method: label, success: true, confidence: ocr.confidence });
      if (ocr.canvas !== canvas) releaseCanvas(canvas);
      return { text: ocr.text, canvas: ocr.canvas, wordLines: ocr.wordLines, angle: ocr.angle, quality: ocr.quality, titleText: ocr.titleText, headings: ocr.headings, layout: ocr.layout, attempts };
    } catch (err) {
      if (canvas) releaseCanvas(canvas);
      attempts.push({ method: label, success: false, error: err.message });
      console.warn(`Попытка ${k + 1} не удалась для стр. ${pageNum}:`, err);
      if (stopRequested || (err && err.ocrUnavailable)) throw err;     // нет движка распознавания — повторы с другим разрешением бессмысленны
    }
  }

  try {
    throwIfStopped();
    const canvas = await renderPageAdaptive(pdf, pageNum, 2000);
    attempts.push({ method: `Только рендер (стр. ${pageNum})`, success: true });
    return { text: '', canvas, wordLines: [], angle: 0, attempts };
  } catch (err) {
    attempts.push({ method: `Только рендер (стр. ${pageNum})`, success: false, error: err.message });
  }
  return { text: '', canvas: null, wordLines: [], angle: 0, attempts };
}

/* ============================================================
   DOCX (Word OOXML)
   ============================================================ */
const DOCX_MIME = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document';
const DOCX_SECT = '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" w:header="708" w:footer="708" w:gutter="0"/></w:sectPr>';

/* Абзацы текста для DOCX («## …» — заголовок). breakBefore — текст начинается с новой страницы (идёт после картинки страницы) */
function docxTextParagraphs(text, breakBefore) {
  const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n');
  const first = lines.findIndex(l => l.trim());
  return lines.map((line, i) => {
    if (!line.trim()) return '<w:p/>';
    const heading = /^(#{1,6})\s+(.*)$/.exec(line);
    const content = heading ? heading[2] : line;
    const size = heading ? Math.max(24, 40 - heading[1].length * 4) : 22;
    const bold = heading ? '<w:b/>' : '';
    const pb = breakBefore && i === first ? '<w:pageBreakBefore/>' : '';
    return `<w:p><w:pPr>${pb}<w:spacing w:after="80"/></w:pPr><w:r><w:rPr>${bold}<w:sz w:val="${size}"/></w:rPr>` +
           `<w:t xml:space="preserve">${xmlEscape(content)}</w:t></w:r></w:p>`;
  }).join('');
}

async function createSimpleDocx(text) {
  requireLib(typeof JSZip !== 'undefined', 'JSZip');
  const paragraphs = docxTextParagraphs(text, false);

  const docXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>` +
    `<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>${paragraphs}${DOCX_SECT}</w:body></w:document>`;

  // styles.xml не создаём — минимальный документ без стилей.
  // При добавлении /word/styles.xml в архив не забудьте прописать:
  //   <Override PartName="/word/styles.xml"
  //     ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
  const ctXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>` +
    `<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">` +
    `<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>` +
    `<Default Extension="xml" ContentType="application/xml"/>` +
    `<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>`;

  const relsXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>` +
    `<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">` +
    `<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>`;

  const docRelsXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>` +
    `<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>`;

  const zip = new JSZip();
  zip.file('[Content_Types].xml', ctXml);
  zip.file('_rels/.rels', relsXml);
  zip.folder('word').file('document.xml', docXml);
  zip.folder('word').folder('_rels').file('document.xml.rels', docRelsXml);
  return zip.generateAsync({ type: 'blob', mimeType: DOCX_MIME, compression: 'DEFLATE' });
}

/* DOCX из страниц-картинок (скан, фото документа). text — распознанный текст: он идёт отдельными
   страницами ПОСЛЕ картинки, чтобы документ всегда показывал оригинал, даже если распознавание ошиблось */
async function createDocxFromImages(images, baseName, text) {
  requireLib(typeof JSZip !== 'undefined', 'JSZip');
  const zip = new JSZip();
  const media = zip.folder('word').folder('media');
  const files = [];

  for (const img of images) {
    if (!img || !img.blob) continue;
    const name = `image${files.length + 1}.${img.blob.type === 'image/jpeg' ? 'jpeg' : 'png'}`;
    media.file(name, await img.blob.arrayBuffer());
    files.push({ name, width: img.width || 1654, height: img.height || 2339 });
  }
  if (!files.length) throw new Error('Нет изображений для создания DOCX');

  const maxWPt = (11906 - 2268) / 20;
  const maxHPt = (16838 - 2268) / 20;
  let body = '';

  files.forEach((img, i) => {
    const ratio = Math.min(maxWPt / img.width, maxHPt / img.height);
    const cx = Math.max(1, Math.round(img.width * ratio * 12700));
    const cy = Math.max(1, Math.round(img.height * ratio * 12700));
    const id = i + 1;
    const pb = i > 0 ? '<w:pageBreakBefore/>' : '';
    body +=
      `<w:p><w:pPr>${pb}<w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr><w:r><w:drawing>` +
      `<wp:inline distT="0" distB="0" distL="0" distR="0">` +
      `<wp:extent cx="${cx}" cy="${cy}"/><wp:effectExtent l="0" t="0" r="0" b="0"/>` +
      `<wp:docPr id="${id}" name="Page ${id}"/>` +
      `<wp:cNvGraphicFramePr><a:graphicFrameLocks xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" noChangeAspect="1"/></wp:cNvGraphicFramePr>` +
      `<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">` +
      `<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">` +
      `<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">` +
      `<pic:nvPicPr><pic:cNvPr id="${id}" name="${img.name}"/><pic:cNvPicPr/></pic:nvPicPr>` +
      `<pic:blipFill><a:blip r:embed="rIdImg${id}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>` +
      `<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="${cx}" cy="${cy}"/></a:xfrm>` +
      `<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>` +
      `</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>`;
  });
  if (text && String(text).trim()) body += docxTextParagraphs(text, files.length > 0);

  const documentXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>` +
    `<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" ` +
    `xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" ` +
    `xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">` +
    `<w:body>${body}${DOCX_SECT}</w:body></w:document>`;

  const imgRels = files.map((f, i) =>
    `<Relationship Id="rIdImg${i + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/${f.name}"/>`).join('');

  const wordRels = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>` +
    `<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">` +
    `<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>${imgRels}</Relationships>`;

  const rootRels = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>` +
    `<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">` +
    `<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>`;

  const contentTypes = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>` +
    `<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">` +
    `<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>` +
    `<Default Extension="xml" ContentType="application/xml"/>` +
    `<Default Extension="png" ContentType="image/png"/><Default Extension="jpeg" ContentType="image/jpeg"/>` +
    `<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>` +
    `<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>`;

  const stylesXml = `<?xml version="1.0" encoding="UTF-8" standalone="yes"?>` +
    `<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">` +
    `<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial"/><w:sz w:val="22"/></w:rPr></w:rPrDefault></w:docDefaults></w:styles>`;

  zip.file('[Content_Types].xml', contentTypes);
  zip.file('_rels/.rels', rootRels);
  zip.folder('word').file('document.xml', documentXml);
  zip.folder('word').file('styles.xml', stylesXml);
  zip.folder('word').folder('_rels').file('document.xml.rels', wordRels);
  return zip.generateAsync({ type: 'blob', mimeType: DOCX_MIME, compression: 'DEFLATE' });
}

/* ============================================================
   DOCX по макету распознанной страницы (фото документа, скан)

   Структура снимается с рамок строк и блоков Indra: абзацы — с выравниванием, отступами,
   кеглем и интервалами, заголовки — стилями, расчерченные таблицы — таблицами Word,
   колонтитулы — настоящими колонтитулами. Исходная картинка страницы не вставляется.
   ============================================================ */
const LAYOUT_RUNNING = /^page-(header|footer)$/i;
const LAYOUT_LIST_MARK = /^\s*(?:[•\-–▪◦*·→]|\(?\d{1,3}[.)]|\(?[a-zA-Zа-яёА-ЯЁ][.)])(\s|$)/;
const LAYOUT_NUMERIC = /^[\s=\-−±]*\d[\d\s.,]*(?:[€₽$%]|руб\.?|м²|кг|шт\.?)?[\s.]*$/i;
const DOCX_TEXT_W = 11906 - 2268;              // полоса набора A4 при полях 2 см, твипы

/* Строки одного абзаца → текст. Перенос по дефису: если слово без дефиса словарю знакомо («кото-» + «рый»),
   дефис снимается; сложное слово («пожарно-» + «технический») дефис сохраняет */
function joinLayoutLines(texts) {
  let out = '';
  for (const raw of texts) {
    const t = raw.trim();
    if (!t) continue;
    const tail = /(\S+)-$/.exec(out), head = /^\S+/.exec(t);
    if (out && tail && head && /^[a-zа-яё\d]/.test(head[0])) {
      out += isLexWord((tail[1].slice(0, -1) + head[0]).toLowerCase().replace(/[^a-zа-яё]/g, '')) ? '' : '-';
      out += t;
    } else out = out ? out + ' ' + t : t;
  }
  return out;
}

/* Строгое «слово знакомо словарю»: основа совпадает (хвост ≤ 3 букв) — для решения по дефису на конце строки */
function isLexWord(w) {
  if (!w) return false;
  if (/[а-я]/.test(w)) {
    const c = w.replace(/ё/g, 'е').replace(/(?:ся|сь|ть|ти|й)$/, '').replace(/[аеиоуыэюя]+$/, '');
    return (RU_LEX.get(c.slice(0, 3)) || []).some(s => c === s || (c.startsWith(s) && c.length - s.length <= 3 && c.length >= s.length - 1));
  }
  return EN_LEX.has(w);
}

/* Рисунки с сервера: [x0, y0, x1, y1, kind] → {box, kind} */
function layoutPictures(raw) {
  return (raw || []).map(p => { const box = normalizeBox(Array.isArray(p) ? p.slice(0, 4) : p); return box ? { box, kind: p[4] } : null; }).filter(Boolean);
}

/* Заливки с сервера: [x0, y0, x1, y1, тон] → {box, level}; тон — яркость заливки относительно бумаги (0.7–0.95) */
function layoutShades(raw) {
  return (raw || []).map(s => { const box = normalizeBox(Array.isArray(s) ? s.slice(0, 4) : s); return box ? { box, level: Number(s[4]) || 0 } : null; }).filter(Boolean);
}

/* Расчерчённые таблицы из ответа движка: клетки ссылаются на строки макета по их номеру */
function layoutTables(raw, items) {
  const get = typeof items.get === 'function' ? k => items.get(k) : k => items[k];
  return (raw || []).map(t => ({ bbox: normalizeBox(t.bbox), cols: t.cols || [], boxed: !!t.boxed,
    rows: (t.rows || []).map(r => ({ h: Number(r.h) || 0, thick: !!r.thick,
      cells: (r.cells || []).map(c => ({ c: c.c, span: c.span || 1, items: (c.lines || []).map(get).filter(x => x && x.box) })) })) })).filter(t => t.bbox);
}

/* Макет страницы → поток элементов: {header, footer, flow, landscape, ptPerPx, frame}
   flow: абзацы {kind:'p'}, таблицы {kind:'table'}, рисунки {kind:'img'} в порядке чтения.
   linesAsPics: тексту на странице верить нельзя (обрезок фото, рисунок с надписями) — строки не печатаются,
   а вырезаются из страницы вместе с остальным чернилом: так со страницы не пропадает ничего */
function buildPageFlow(layout, opts = {}) {
  const W = layout.width || 1, H = layout.height || 0;
  const exact = !!layout.exact;                      // текстовый слой PDF: геометрия точная, кегль и начертание известны
  // вертикальные надписи приходят последними в списке строк (номера остальных не сдвигаются): строками они не
  // бывают — уходят в поток отдельными элементами на своей высоте
  const verticals = (layout.items || []).filter(it => it && it.rot && it.box);
  const items = (layout.items || []).filter(it => it && !it.rot), tables = layout.tables || [];
  const asPic = !!opts.linesAsPics;
  const median = a => { const s = a.filter(v => v > 0).sort((x, y) => x - y); return s.length ? s[Math.floor(s.length / 2)] : 0; };
  const area = b => Math.max(0, b[2] - b[0]) * Math.max(0, b[3] - b[1]);
  const overlap = (a, b) => Math.max(0, Math.min(a[2], b[2]) - Math.max(a[0], b[0])) * Math.max(0, Math.min(a[3], b[3]) - Math.max(a[1], b[1]));
  const lh0 = median(items.filter(it => it.box).map(it => it.ih)) || median(items.filter(it => it.box).map(it => it.box[3] - it.box[1])) || 30;
  const textLine = it => it && it.box && !it.drop && !it.pic && it.text;
  const textLines = items.filter(textLine);
  // строки настоящих таблиц (не рамки-маркера в одну клетку с микропечатью): их текст не прячется и не поглощается
  // рисунками — соседи по клетке и соседним строкам (печать, подпись, неразобранное имя) для неё просто соседние строки
  const real = t => t.rows.length >= 2 || (t.rows[0] && t.rows[0].cells.length >= 2);
  const cellLines = new Set(tables.filter(real).reduce((a, t) => a.concat(...t.rows.map(r => r.cells.reduce((b, c) => b.concat((c.items || []).map(x => x.i)), []))), []));
  /* Страница-ведомость: таблица во всю ширину листа, а по бокам кадра — соседний лист разворота (его строки,
     фотографии). Всё, что лежит целиком за краями такой таблицы на её высоте, — не эта страница */
  for (const t of tables) {
    if (t.rows.length < 5 || !t.bbox || t.bbox[2] - t.bbox[0] < 0.5 * W) continue;
    // край таблицы на фото идёт наклонно: пол-строки захода за рамку таблицы ещё не значит «в таблице».
    // Высокая таблица (больше 40% листа) значит ведомость: рядом с ней на всей высоте листа — только соседний лист
    const tall = t.bbox[3] - t.bbox[1] >= 0.4 * H;
    const beside = b => (b[2] <= t.bbox[0] + 0.5 * lh0 || b[0] >= t.bbox[2] - 0.5 * lh0)
      && (b[1] >= t.bbox[1] - 2 * lh0 || (b[1] + b[3]) / 2 > 0.2 * H) && (b[3] <= t.bbox[3] + 2 * lh0 || tall);
    for (const it of items) if (it.box && it.t == null && beside(it.box)) it.box = null;
    for (let i = textLines.length - 1; i >= 0; i--) if (!textLines[i].box) textLines.splice(i, 1);
    layout.pictures = (layout.pictures || []).filter(p => !beside(p.box));
  }
  /* Надпись в рисунке (название фирмы в логотипе), прочитанная как текст невероятной ширины знака, — часть рисунка */
  const cwMain = median(textLines.filter(it => (it.text || '').length >= 14).map(it => (it.box[2] - it.box[0]) / it.text.length)) || 0;
  for (let i = textLines.length - 1; i >= 0; i--) {
    const it = textLines[i], t = (it.text || '').trim();
    if (cwMain && t.length <= 12 && !cellLines.has(it.i) && (it.box[2] - it.box[0]) / it.text.length >= 2.2 * cwMain
        && (layout.pictures || []).some(q => q.box[0] < it.box[2] + 0.5 * lh0 && q.box[2] > it.box[0] - 0.5 * lh0 && q.box[1] < it.box[3] + 0.5 * lh0 && q.box[3] > it.box[1] - 0.5 * lh0)) {
      it.pic = true;
      textLines.splice(i, 1);
    }
  }
  /* Рисунки: с сервера приходит всё, что не текст и не линейки таблиц (печать, подпись, фото, схема, шапка бланка).
     Строка, которой не место в тексте (почерк в псевдословах, обрывок), вырезается сама, если рисунок сервера её
     не накрыл. Соседние рамки сливаются — печать из двух дуг не выходит двумя картинками */
  const pics = (layout.pictures || []).map(p => ({ box: p.box.slice(), kind: p.kind }));
  for (const it of items) {
    if (!it.box || !it.text || !(asPic || it.drop || it.pic) || (!asPic && it.conf < CONFIG.ocrLineMinConf)) continue;
    if (!pics.some(p => overlap(p.box, it.box) >= 0.6 * area(it.box))) pics.push({ box: it.box.slice(), kind: 'line' });
  }
  /* клетки таблицы: по их прямоугольникам рисунок, лежащий в клетке (печать, подпись, фото), попадает в клетку */
  const cellRects = t => t.rects || (t.rects = (() => {
    const cum = [0]; for (const f of t.cols) cum.push(cum[cum.length - 1] + f);
    let y = t.bbox[1];
    return t.rows.map(r => {
      const row = (r.cells.length ? r.cells : [{ c: 0, span: t.cols.length }]).map(c => ({ c: c.c, span: c.span || 1, pics: [],
        rect: [t.bbox[0] + (t.bbox[2] - t.bbox[0]) * cum[c.c], y, t.bbox[0] + (t.bbox[2] - t.bbox[0]) * cum[c.c + (c.span || 1)], y + r.h] }));
      y += r.h;
      return row;
    });
  })());
  const rects = tables.filter(t => t.rows.length).map(cellRects);
  const cellOf = p => {
    const cx = (p[0] + p[2]) / 2, cy = (p[1] + p[3]) / 2;
    for (const t of rects) for (const row of t) for (const r of row) if (cx >= r.rect[0] && cx <= r.rect[2] && cy >= r.rect[1] && cy <= r.rect[3]) return r;
    return null;
  };
  // рисунок, под которым оказались почти все строки страницы, а строки занимают в его рамке не меньше 40%, — не рисунок,
  // а поле (тень, склейка): строки остаются текстом. Проверяется до слияния: иначе поле увлечёт за собой соседние фото
  const field = b => textLines.length >= 4 && textLines.filter(it => overlap(b, it.box) >= 0.7 * area(it.box)).length >= 0.6 * textLines.length
    && textLines.reduce((n, it) => n + overlap(b, it.box), 0) >= 0.4 * area(b);
  /* Строка, зажатая вплотную между рисунками сверху и снизу (мелкая печать бланка, которую движок не читает:
     соседние строки вышли рисунками), — часть того же рисунка: её прочитанный обрывок — не заголовок.
     Хоть один из рисунков должен быть полосой высотой в пару строк: между двумя фотографиями — подпись, текст */
  for (const it of items) {
    if (!it.box || !it.text || asPic || it.drop || it.pic || it.conf < CONFIG.ocrLineMinConf || cellLines.has(it.i)) continue;
    const wd = it.box[2] - it.box[0];
    const beside = (above, strip) => (layout.pictures || []).some(q => {
      const xov = Math.max(0, Math.min(q.box[2], it.box[2]) - Math.max(q.box[0], it.box[0])), qw = q.box[2] - q.box[0];
      return (!strip || q.box[3] - q.box[1] <= 3 * lh0) && xov >= 0.6 * wd && qw <= 1.6 * wd
        && (above ? q.box[3] >= it.box[1] - 2.2 * lh0 && q.box[3] <= it.box[1] + 0.5 * lh0
                  : q.box[1] >= it.box[3] - 0.5 * lh0 && q.box[1] <= it.box[3] + 2.2 * lh0);
    });
    if (beside(true) && beside(false) && (beside(true, true) || beside(false, true))) it.pic = true;
  }
  const kept = [];
  for (const g of pics) {
    const p = g.box;
    if (p[2] - p[0] < 2 || p[3] - p[1] < 2 || field(p)) continue;
    // тонкий штрих под строкой (подчёркивание, обрывок буквы): он уже напечатан текстом
    if (g.kind !== 'blob' && Math.min(p[2] - p[0], p[3] - p[1]) <= 0.35 * lh0 && textLines.reduce((n, it) => n + overlap(p, it.box), 0) >= 0.5 * area(p)) continue;
    const m = 0.5 * lh0, cell = cellOf(p);
    const near = cell ? null : kept.find(q => !cellOf(q.box) && p[0] < q.box[2] + m && p[2] > q.box[0] - m && p[1] < q.box[3] + m && p[3] > q.box[1] - m);
    // сливаются, только если между ними не окажется строка текста (подпись между двумя фото остаётся текстом)
    const swallows = near && (() => {
      const u = [Math.min(p[0], near.box[0]), Math.min(p[1], near.box[1]), Math.max(p[2], near.box[2]), Math.max(p[3], near.box[3])];
      return textLines.some(it => {
        const cx = (it.box[0] + it.box[2]) / 2, cy = (it.box[1] + it.box[3]) / 2;
        return cx >= u[0] && cx <= u[2] && cy >= u[1] && cy <= u[3] && [p, near.box].every(b => overlap(b, it.box) < 0.5 * area(it.box));
      });
    })();
    if (near && !swallows) { near.box = [Math.min(p[0], near.box[0]), Math.min(p[1], near.box[1]), Math.max(p[2], near.box[2]), Math.max(p[3], near.box[3])]; }
    else kept.push(g);
  }
  /* Линейки-пробелы бланка («На ________ от ________»): короткая горизонтальная черта в строке текста, над которой
     ничего нет, — подчёркивания в абзаце; черта под самым текстом — его подчёркивание, в рисунке не нуждается;
     просвет в таком подчёркивании между словами — тоже не рисунок */
  for (let i = kept.length - 1; i >= 0; i--) {
    const g = kept[i], p = g.box, w = p[2] - p[0], h = p[3] - p[1];
    if (g.kind === 'blob' || w > 16 * lh0 || h > 0.4 * lh0 || cellOf(p)) continue;
    // тонкая полоса внутри таблицы, но вне её клетки (пустая графа), — обрывок линейки или просвечивание, не подчёркивание
    if (tables.some(t => t.bbox && p[0] >= t.bbox[0] - lh0 && p[2] <= t.bbox[2] + lh0 && p[1] >= t.bbox[1] - lh0 && p[3] <= t.bbox[3] + lh0)) { kept.splice(i, 1); continue; }
    const cy = (p[1] + p[3]) / 2;
    const row = textLines.filter(it => Math.abs((it.box[1] + it.box[3]) / 2 - cy) <= 0.9 * lh0 && it.box[0] < p[2] + 1.2 * lh0 && it.box[2] > p[0] - 1.2 * lh0);
    if (!row.length) continue;
    if (row.some(it => overlap(it.box, p) >= 0.5 * Math.max(1, w * h) && it.box[3] >= p[1] - 0.3 * lh0)) { kept.splice(i, 1); continue; }
    if (w >= 1.5 * lh0) {
      const near = row.slice().sort((a, b) => Math.max(p[0] - a.box[2], a.box[0] - p[2], 0) - Math.max(p[0] - b.box[2], b.box[0] - p[2], 0))[0];   // ближайшая по горизонтали строка ряда: её блок и высота букв
      if (near.block >= 0 && layout.blocks[near.block]) {
        const it = { i: items.length, box: p.slice(), conf: 100, ih: near.ih, text: '_'.repeat(Math.max(2, Math.round(w / (0.7 * (near.ih || lh0))))), blank: true,
          t: null, label: near.label, block: near.block, drop: false, pic: false };
        items.push(it);
        layout.blocks[near.block].items.push(it.i);
        kept.splice(i, 1);
        continue;
      }
    } else if (row.some(it => it.box[2] <= p[0] && p[0] - it.box[2] <= 1.2 * lh0) && row.some(it => it.box[0] >= p[2] && it.box[0] - p[2] <= 1.2 * lh0)) { kept.splice(i, 1); continue; }
  }
  for (let i = kept.length - 1; i >= 0; i--) {         // щепка: короткий и тонкий штрих вне строки текста (просвечивание
    const p = kept[i].box;                             // оборота, обрывок линейки) — не рисунок
    if (!cellOf(p) && Math.min(p[2] - p[0], p[3] - p[1]) <= 0.25 * lh0 && Math.max(p[2] - p[0], p[3] - p[1]) <= 2 * lh0) kept.splice(i, 1);
  }
  /* Снимок ведомости: рисунок, которого не касается ни одна строка текста и который лежит у края кадра либо узкой
     полосой, — соседний лист, обложка, пальцы, край листа; рисунком остаются предметы в клетках и широкие
     (название ведомости, вышедшее рисунком) */
  if (tables.some(t => t.bbox && t.bbox[2] - t.bbox[0] >= 0.3 * W && t.bbox[3] - t.bbox[1] >= 0.5 * H && t.rows.length >= 8)) {
    for (let i = kept.length - 1; i >= 0; i--) {
      const p = kept[i].box, w = p[2] - p[0], h = p[3] - p[1];
      if (cellOf(p) || (w >= 0.3 * W && h < 0.25 * H)) continue;
      const touch = textLines.some(it => !it.drop && !it.pic && it.box[0] < p[2] - 0.3 * lh0 && it.box[2] > p[0] + 0.3 * lh0 && it.box[1] < p[3] - 0.3 * lh0 && it.box[3] > p[1] + 0.3 * lh0);
      const edge = p[0] <= 2 || p[1] <= 2 || p[2] >= W - 2 || p[3] >= H - 2;
      if (!touch && (edge || w < 0.3 * W)) kept.splice(i, 1);
    }
    /* Крупный рисунок, вышедший за край таблицы к краю кадра (полоса стола, плакат и пальцы слева; стопка листов
       сверху; угол соседнего листа снизу), — не рисунок документа, даже если его рамка задевает строки: внутри
       таблицы лежит меньше половины его площади. Предмет в клетке (подпись, печать) остаётся */
    const bg = [];
    for (let i = kept.length - 1; i >= 0; i--) {
      const p = kept[i].box, w = p[2] - p[0], h = p[3] - p[1];
      const edge = p[0] <= 2 || p[1] <= 2 || p[2] >= W - 2 || p[3] >= H - 2;
      if (!edge) continue;
      const inside = Math.max(0, ...tables.map(t => t.bbox ? overlap(p, t.bbox) : 0)) / Math.max(1, w * h);
      // фон за таблицей (темная стена, соседний лист), вышедший одной кляксой от края кадра поверх колонки: проходит
      // через три и больше строк таблицы — предмет в клетке (подпись, печать, фото графы) лежит в одной строке
      const spans = t => {
        let y = t.bbox[1], n = 0;
        for (const r of t.rows) { if (Math.min(p[3], y + r.h) - Math.max(p[1], y) > 0.5 * r.h) n++; y += r.h; }
        return n;
      };
      if (cellOf(p) && inside >= 0.5 && !tables.some(t => t.bbox && spans(t) >= 3)) continue;
      if (w >= 0.9 * W && h <= 0.1 * H || inside < 0.5 && (h >= 0.5 * H || w < 0.3 * W || h < 0.15 * H)
          || tables.some(t => t.bbox && spans(t) >= 3)) { kept.splice(i, 1); bg.push(p); }
    }
    const strips = [];
    for (const it of textLines) {
      // уверенно прочитанная строка внутри снятого фона — текст документа (рамка фона — объединение кусков, накрывает
      // и соседние строки); неуверенная — надпись фона (плакат, обложка), не текст
      if (cellLines.has(it.i) || it.conf >= 80 || !bg.some(b => overlap(b, it.box) >= 0.7 * area(it.box))) continue;
      it.bg = true;
      // кроме неуверенной строки вплотную к таблице (её верх либо низ): неровный край листа — детектор слил две строки
      // и прочитал мусором; строка уходит вырезкой, чтобы её содержимое не пропало
      if (!kept.some(g => overlap(g.box, it.box) >= 0.6 * area(it.box)) && tables.some(t => t.bbox && t.rows.length >= 8
          && it.box[0] >= t.bbox[0] - lh0 && it.box[2] <= t.bbox[2] + lh0
          && ((it.box[3] >= t.bbox[1] - 2 * lh0 && it.box[1] >= t.bbox[1] - 6 * lh0) || (it.box[1] <= t.bbox[3] + 2 * lh0 && it.box[3] <= t.bbox[3] + 6 * lh0)))) strips.push(it.box.slice());
    }
    for (let i = 0; i < strips.length; i++) {           // слипшиеся рамки строк — одна вырезка
      for (let j = i + 1; j < strips.length; j++) {
        const a = strips[i], b = strips[j];
        if (a && b && Math.min(a[3], b[3]) - Math.max(a[1], b[1]) > 0.3 * Math.min(a[3] - a[1], b[3] - b[1])) {
          strips[i] = [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[2], b[2]), Math.max(a[3], b[3])];
          strips[j] = null;
        }
      }
    }
    for (const b of strips) if (b) kept.push({ box: b, kind: 'line' });
  }
  // строка видна в рисунке: текстом не дублируется; строке зоны колонтитула, наполовину накрытой рисунком
  // (название фирмы в баннере), хватает и трети — это часть рисунка, а не колонтитул
  // строка клетки таблицы текстом не дублируется только рисунком своей клетки: фон снимка (тень, соседний лист),
  // вышедший рисунком поверх таблицы, текст ведомости не прячет
  for (const it of textLines) it.hidden = !cellLines.has(it.i) && (!!it.bg || kept.some(g => overlap(g.box, it.box) >= (LAYOUT_RUNNING.test(it.label) ? 0.3 : 0.7) * area(it.box)));
  for (const g of kept) { const r = cellOf(g.box); if (r) { r.pics.push(g); g.inCell = true; } }   // рисунок в клетке таблицы принадлежит клетке — до сборки таблиц
  const live = it => textLine(it) && !it.hidden;
  const body = items.filter(it => live(it) && (it.block < 0 || !LAYOUT_RUNNING.test(it.label)));
  const hasTable = tables.some(t => t.rows.some(r => r.cells.length));
  if (!body.length && !hasTable && !kept.length && !verticals.length) return null;
  const ihs = body.filter(it => it.t == null && !/^table$/i.test(it.label)).map(it => it.ih);
  const medIh = median(ihs) || median(body.map(it => it.ih)) || median(body.map(it => it.box[3] - it.box[1])) || 30;
  let cx0 = body.length ? Math.min(...body.map(it => it.box[0])) : Infinity;
  let cx1 = body.length ? Math.max(...body.map(it => it.box[2])) : -Infinity;
  for (const t of tables) if (t.rows.some(r => r.cells.length)) { cx0 = Math.min(cx0, t.bbox[0]); cx1 = Math.max(cx1, t.bbox[2]); }
  if (!Number.isFinite(cx0)) { cx0 = 0; cx1 = W; }
  const contentW = Math.max(1, cx1 - cx0);
  const ptPerPx = Math.min(CONFIG.ocrBodyPt / medIh, DOCX_TEXT_W / 20 / contentW);   // кегль текста ↔ медиальная высота чернила
  const tw = px => Math.round(px * ptPerPx * 20);
  const spread = a => a.length ? Math.max(...a) - Math.min(...a) : 0;
  const alignmentOf = its => {
    const n = its.length, tol = exact ? 0.012 * W : 0.02 * W;
    const centers = its.map(it => (it.box[0] + it.box[2]) / 2), rights = its.map(it => it.box[2]), lefts = its.map(it => it.box[0]);
    const width = spread(lefts.concat(rights));
    if (n >= (exact ? 2 : 3) && spread(rights.slice(0, -1)) <= tol && spread(lefts) <= tol && width >= 0.8 * contentW) return 'justify';
    if (n >= 2 && spread(centers) <= tol && width < 0.9 * contentW) return 'center';
    if (n === 1 && width < 0.6 * contentW && Math.abs(centers[0] - (cx0 + cx1) / 2) <= 0.04 * W) return 'center';
    if (n >= 2 && spread(rights) <= tol && spread(lefts) > 0.05 * W) return 'right';
    return 'left';
  };
  const textOf = its => its.map(it => it.text).join('');
  const capsOf = its => { const t = textOf(its); return !/[a-zа-яё]/.test(t) && (t.match(/[A-ZА-ЯЁ]/g) || []).length >= 4; };
  const pitchOf = its => { const tops = its.map(it => it.box[1]); return its.length >= 2 ? median(tops.slice(1).map((t, i) => t - tops[i])) : 0; };
  /* Ширина знака (пикселей на символ строки) — основная мера кегля: она одна у строк одного шрифта, тогда как
     высота чернила зависит от того, какие в строке буквы (одни строчные — вдвое ниже, чем с прописными и
     выносными), а шаг строк — от интервалов набора. Прописные шире строчных: строка в прописных приводится к ним */
  const capsK = its => capsOf(its) ? 1.22 : 1;
  const charW = its => {
    const n = its.reduce((a, it) => a + (it.text || '').length, 0);
    return n >= 14 ? its.reduce((a, it) => a + it.box[2] - it.box[0], 0) / n / capsK(its) : 0;
  };
  /* Основная строка — та, на которую приходится больше всего знаков: на странице с длинной шапкой мелким шрифтом
     медиана попадала между кеглями и основной текст выходил крупнее своего */
  const charRef = vals => {
    if (!vals.length) return 0;
    let best = vals[0], bestN = 0;
    for (const v of vals) {
      const n = vals.reduce((a, q) => a + (Math.abs(q.cw / v.cw - 1) <= 0.08 ? q.n : 0), 0);
      if (n > bestN) { bestN = n; best = v; }
    }
    const in_ = vals.filter(q => Math.abs(q.cw / best.cw - 1) <= 0.08);
    return in_.reduce((a, q) => a + q.cw * q.n, 0) / in_.reduce((a, q) => a + q.n, 0);
  };
  const refCw = charRef(body.filter(it => it.t == null && !/^table$/i.test(it.label)).map(it => ({ cw: charW([it]), n: (it.text || '').length })).filter(v => v.cw > 0));
  /* Кегль: по ширине знака относительно основной строки; короткой строке (меньше 14 знаков) — по высоте чернила,
     ограниченной шагом строк (рамка изогнутой строки выше её шрифта). У текстового слоя кегль известен точно */
  let refPx = 0;
  const sizeOf = (its, role) => {
    const em = exact ? median(its.map(it => it.em)) : 0;
    const ih = median(its.map(it => it.ih)) || median(its.map(it => it.box[3] - it.box[1])) || medIh;
    const pitch = pitchOf(its) || its.pitch || ih * 1.3;
    const px = em ? em * 0.8 : Math.min(ih * 1.1, pitch / 1.15);
    const cw = exact ? 0 : charW(its);
    let r = cw && refCw ? cw / refCw : px / (refPx || medIh);
    if (!exact) {                     // ширина знака шумит на ±10%: близкий к тексту кегль — это текст;
      if (r >= 0.86 && r <= 1.16) r = 1;
      if (its.length === 1 && role === 'body') r = Math.min(r, 1.35);
    }
    // заголовок не меньше текста — кроме измеренного по знакам мелкого (шапка бланка, набранная прописными)
    if ((role === 'h' || role === 'title') && !(cw && refCw && r < 0.8)) r = Math.max(r, 1);
    return Math.max(6, Math.min(36, Math.round(CONFIG.ocrBodyPt * Math.min(1.8, Math.max(0.7, r)) * (exact ? 1 : cw && refCw ? 1 : capsOf(its) ? 1.12 : 1) * 2) / 2));
  };
  const flagged = (its, f) => { let a = 0, n = 0; for (const it of its) { n += it.text.length; if (it[f]) a += it.text.length; } return n > 0 && a * 10 >= n * 9; };
  const paraSpec = (its, label) => {
    const pitch = pitchOf(its);
    const align = alignmentOf(its), left = Math.min(...its.map(it => it.box[0]));
    const role = /^section-header$/i.test(label) ? 'h' : /^title$/i.test(label) ? 'title' : /^caption$/i.test(label) ? 'caption' : /^footnote$/i.test(label) ? 'note' : 'body';
    const text = joinLayoutLines(its.map(it => it.text));
    return { kind: 'p', label, role, text, align, size: sizeOf(its), top: Math.min(...its.map(it => it.box[1])), bottom: Math.max(...its.map(it => it.box[3])), items: its,
             bold: role === 'h' || role === 'title' || (exact ? flagged(its, 'bold') : role === 'body' && its.length === 1 && text.length <= 80 && capsOf(its)),
             italic: role === 'caption' || role === 'note' || (exact && flagged(its, 'italic')),
             left: align === 'left' ? tw(left - cx0) : 0, first: align === 'left' ? tw(its[0].box[0] - left) : 0,
             line: pitch ? Math.round(pitch * ptPerPx * 20) : 0, before: 0, after: 0 };
  };
  const listParas = its => {
    const groups = [];
    for (const it of its) { if (!groups.length || LAYOUT_LIST_MARK.test(it.text)) groups.push([it]); else groups[groups.length - 1].push(it); }
    return groups.map(g => {
      const p = paraSpec(g, 'List-Group');
      p.role = 'list';
      if (g.length === 1) {                                 // одиночный пункт стоит на своём месте, а не по центру
        p.align = 'left'; p.left = tw(g[0].box[0] - cx0); p.first = 0;
      }
      if (g.length > 1) {                                  // висячий отступ: строки списка начинаются под текстом, а не под маркером
        const hang = median(g.slice(1).map(it => it.box[0])) || g[0].box[0];
        p.align = 'left'; p.left = tw(hang - cx0); p.first = tw(g[0].box[0] - hang);
      }
      return p;
    });
  };
  const shadeOf = r => {                                  // заливка клетки с сервера: её прямоугольник накрывает не меньше половины клетки
    let best = 0, level = 0;
    for (const s of layout.shades || []) { const ov = overlap(s.box, r); if (ov >= 0.5 * area(r) && ov > best) { best = ov; level = s.level; } }
    // серый тон — тройная шестнадцатеричная пара (одно число вышло бы синим)
    return level > 0.3 ? (v => (v << 16) | (v << 8) | v)(Math.round(255 * Math.min(0.96, level + 0.04))) : 0;
  };
  /* В таблице кегль один: высота рамок строк шумит (перспектива фотографии, заливка строки, кривизна листа).
     Крупным остаётся кегль немногих клеток (заголовок в теле таблицы), а не трети строк. В длинной таблице
     (ведомость) крупная клетка — заголовок, только если вся её строка крупная и строка выше обычных: одиночные
     высокие рамки в обычных строках — наклон и слияние строк на снимке, не кегль */
  const unifyTable = el => {
    const ests = el.table.rows.reduce((a, r) => a.concat(r.cells.filter(c => c.items.length).map(c => c.size)), []);
    const base = median(ests), big = ests.filter(s => s >= 1.5 * base).length;
    const rh = median(el.table.rows.map(r => r.h)) || 0, many = el.table.rows.length >= 8;
    const titleRow = r => !many || rh && r.h >= 1.4 * rh && r.cells.filter(c => c.items.length).every(c => c.size >= 1.3 * base);
    for (const r of el.table.rows) for (const c of r.cells) if (c.items.length) c.size = base && big <= 0.2 * ests.length && titleRow(r) ? c.size : base;
  };
  const tableEl = t => {
    const rows = t.rows.map((r, ri) => {
      const cells = r.cells.length ? r.cells : [{ c: 0, span: t.cols.length, items: [] }];
      return { h: r.h, thick: r.thick, cells: cells.map((c, ci) => {
        const its = c.items.filter(live);
        return { c: c.c, span: c.span || 1, items: its, text: its.length ? joinLayoutLines(its.map(it => it.text)) : '',
                 numeric: its.length > 0 && its.every(it => LAYOUT_NUMERIC.test(it.text)), size: its.length ? sizeOf(its) : CONFIG.ocrBodyPt,
                 bold: exact && its.length > 0 && its.every(it => it.bold), pics: cellRects(t)[ri][ci].pics, fill: shadeOf(cellRects(t)[ri][ci].rect) };
      }) };
    });
    // рамка без живого текста, рисунков и заливки (рамка печати, в которой весь текст скрыт её же рисунком) — не таблица
    if (!rows.some(r => r.cells.some(c => c.items.length || c.pics.length || c.fill))) return null;
    return { kind: 'table', bbox: t.bbox, top: t.bbox[1], bottom: t.bbox[3], left: tw(t.bbox[0] - cx0), width: tw(t.bbox[2] - t.bbox[0]), table: { cols: t.cols, boxed: t.boxed, rows } };
  };

  /* Строки блока, лежащие рядом по горизонтали (подпись | фамилия, адресат | дата), — разные колонки: полоса строк
     делится по самому широкому просвету. Полосы во всю ширину делят блок на части. Строки блока, поставленные
     по центру (наименование и адрес учреждения в шапке бланка, адресат), — не абзац: у соседних строк не совпадает
     ни левый, ни правый край, и каждая остаётся своей строкой */
  const splitSide = (its, centred) => {
    const parts = [];
    const width = (a, b) => Math.max(a.box[2] - a.box[0], b.box[2] - b.box[0]);
    const aligned = (a, b) => Math.abs(a.box[0] - b.box[0]) <= 0.012 * width(a, b) + 2 || Math.abs(a.box[2] - b.box[2]) <= 0.012 * width(a, b) + 2;   // общий левый либо правый край
    const sameRow = (a, b) => Math.min(a.box[3], b.box[3]) - Math.max(a.box[1], b.box[1]) >= 0.6 * Math.max(3, Math.min(a.box[3] - a.box[1], b.box[3] - b.box[1]));   // части одной строки («___ 17.03.2026 № ___»): рамки заходят друг на друга больше чем наполовину
    const widest = Math.max(...its.map(it => it.box[2] - it.box[0]));
    const seq = its.slice().sort((x, y) => x.box[1] - y.box[1] || x.box[0] - y.box[0]);
    const full = it => (it.box[2] - it.box[0]) >= 0.92 * widest;                 // строка, доведённая до края: абзац переносится по ней
    // две такие строки подряд — абзац по центру; строка после двух таких — его последняя строка; иначе строки блока,
    // поставленные по центру и не совпадающие краем, — не абзац (наименование и адрес учреждения, адресат)
    const stack = (a, b) => !(full(a) && (full(b) || seq.indexOf(a) > 0 && full(seq[seq.indexOf(a) - 1]))) && centred && !aligned(a, b) && !sameRow(a, b);
    let band = [];
    const close = () => {
      if (!band.length) return;
      const bs = band.slice().sort((a, b) => a.box[0] - b.box[0]);
      let cut = -1, gap = 0;
      for (let i = 1; i < bs.length; i++) {
        const g = bs[i].box[0] - bs[i - 1].box[2];
        if (g > gap) { gap = g; cut = (bs[i].box[0] + bs[i - 1].box[2]) / 2; }
      }
      const left = bs.filter(it => it.box[2] <= cut - 0.2 * lh0), right = bs.filter(it => it.box[0] >= cut + 0.2 * lh0);
      // просвет между колонками шире любого межсловного: в выключенной строке пробел растягивается до двух высот букв
      if (gap >= 3 * lh0 && left.length && right.length && left.length + right.length === bs.length) parts.push({ cols: [left, right] });
      // строки, поставленные одна под другой по центру, с наклоном листа заходят рамками друг на друга и попадают в одну полосу:
      // если каждая начинается заметно ниже предыдущей и не совпадает с ней краем — это отдельные строки
      else if (centred && bs.length > 1 && bs.every((it, i) => !i || stack(bs[i - 1], it) && it.box[1] > bs[i - 1].box[1] + 0.25 * (it.box[3] - it.box[1])))
        bs.forEach(it => parts.push({ lines: [it] }));
      else parts.push({ lines: bs.length > 1 ? bs : band });   // строки одной полосы — слева направо
      band = [];
    };
    for (const it of its.slice().sort((a, b) => a.box[1] - b.box[1] || a.box[0] - b.box[0])) {
      if (band.length && it.box[1] >= Math.max(...band.map(u => u.box[3])) - 0.3 * (it.box[3] - it.box[1])) close();
      band.push(it);
    }
    close();
    const out = [];
    for (const p of parts) {
      const last = out[out.length - 1];
      if (p.lines && last && last.lines && !stack(last.lines[last.lines.length - 1], p.lines[0])) last.lines = last.lines.concat(p.lines);   // соседние одиночные полосы — снова один абзац (строки по центру — не абзац)
      else out.push(p);
    }
    return out;
  };
  /* В блоке с просветом почти в строку — границы абзацев (шапка бланка: наименование, адрес, исходящий номер).
     Строки блока, поставленные по центру (наименование и адрес учреждения, адресат), — не абзац: у соседних строк
     не совпадает ни левый, ни правый край, и каждая остаётся своей строкой. */
  const splitGaps = its => {
    // порядок строк не меняется: полосы идут сверху вниз, строки одной полосы — слева направо («На ____ от ____»);
    // сортировка по высоте рамок меняла их местами из-за наклона строки
    const ls = its, pitch = pitchOf(ls) || 1.3 * medIh, out = [[]];
    const sameBand = (a, b) => Math.abs(a.box[1] - b.box[1]) <= 0.3 * (b.box[3] - b.box[1]) && b.box[0] - a.box[2] < 3 * lh0;
    for (let i = 0; i < ls.length; i++) {
      const a = ls[i - 1], c = ls[i];
      if (i && (!!c.rr !== !!a.rr || (c.rr ? !sameBand(a, c) : c.box[1] - a.box[3] > 0.8 * pitch))) out.push([]);   // перечитанная строка — целая строка; на одной полосе такие строки — одна строка
      out[out.length - 1].push(c);
    }
    return out;
  };
  const flow = [], header = [], footer = [], emitted = new Set();
  for (const b of (layout.blocks || [])) {
    let its = (b.items || []).map(k => items[k]).filter(live);
    // рисунки Indra уступают рисункам сервера (они полнее: печать, подпись, схема); без сервера остаются они
    if (/^picture$/i.test(b.label)) { if (!(layout.pictures || []).length) flow.push({ kind: 'img', box: b.box, top: b.box[1], bottom: b.box[3] }); continue; }
    if (!its.length) continue;
    if (LAYOUT_RUNNING.test(b.label)) { (/header$/i.test(b.label) ? header : footer).push(paraSpec(its, b.label)); continue; }
    const inTable = its.filter(it => it.t != null);
    if (inTable.length && inTable.length >= its.length * 0.5) {   // блок таблицы: таблица целиком, остаток строк — абзацем
      for (const ti of [...new Set(inTable.map(it => it.t))].sort((a, b) => a - b)) {
        if (emitted.has(ti) || !tables[ti]) continue;
        emitted.add(ti);
        const el = tableEl(tables[ti]);
        if (el) flow.push(el);
      }
      its = its.filter(it => it.t == null);
      if (!its.length) continue;
    }
    // блок из двух и больше строк с маркерами («1. …», «2. …») — список: каждый пункт своим абзацем
    if (/^list-group$/i.test(b.label) || its.filter(it => LAYOUT_LIST_MARK.test(it.text)).length >= 2) { flow.push(...listParas(its)); continue; }
    // центр строк блока — медиана; блок центрирован, когда большинство строк стоит по нему
    const cs = its.map(it => (it.box[0] + it.box[2]) / 2).sort((a, b) => a - b);
    const mid = cs.length ? (cs[(cs.length - 1) >> 1] + cs[cs.length >> 1]) / 2 : 0;
    const centres = its.length >= 2 && its.filter(it => Math.abs((it.box[0] + it.box[2]) / 2 - mid) <= 0.35 * lh0).length >= 0.6 * its.length;
    for (const part of splitSide(its, centres)) {
      if (part.cols) { for (const ls of part.cols) flow.push(paraSpec(ls, b.label)); continue; }   // соседние абзацы: колонки соберёт следующий проход
      for (const ls of splitGaps(part.lines)) flow.push(paraSpec(ls, b.label));
    }
  }
  // таблица из блока: элемент, лежащий над ней целиком (суммы строк, закрытых на снимке книгой), идёт в блоке
  // после таблицы — в потоке он раньше неё
  for (let i = flow.length - 1; i >= 0; i--) {
    const el = flow[i];
    if (el.kind !== 'table') continue;
    const above = [];
    for (let j = i + 1; j < flow.length && flow[j].kind !== 'table' && flow[j].bottom <= el.top + 0.5 * lh0; j++) above.push(flow[j]);
    if (above.length) { flow.splice(i + 1, above.length); flow.splice(i, 0, ...above); }
  }
  tables.forEach((t, ti) => {                          // таблица вне блоков — на своём месте по высоте
    if (emitted.has(ti) || !t.rows.some(r => r.cells.length)) return;
    const el = tableEl(t);
    if (!el) return;
    let at = flow.length;
    for (let i = 0; i < flow.length; i++) if (flow[i].top >= t.bbox[3] - 0.5 * lh0) { at = i; break; }
    flow.splice(at, 0, el);
  });
  for (const g of kept.slice().sort((a, b) => a.box[1] - b.box[1])) {   // рисунок — перед первым элементом ниже его центра
    if (g.inCell) continue;                           // рисунок в клетке таблицы вставляется в клетку
    const cy = (g.box[1] + g.box[3]) / 2;
    let at = flow.length;
    for (let i = 0; i < flow.length; i++) if (flow[i].top > cy) { at = i; break; }
    flow.splice(at, 0, { kind: 'img', box: g.box, top: g.box[1], bottom: g.box[3] });
  }
  for (const it of verticals.slice().sort((a, b) => a.box[1] - b.box[1])) {   // вертикальная надпись — перед первым элементом ниже её верха
    let at = flow.length;
    for (let i = 0; i < flow.length; i++) if (flow[i].top >= it.box[1]) { at = i; break; }
    const spec = paraSpec([it], '');
    flow.splice(at, 0, { kind: 'rot', box: it.box.slice(), top: it.box[1], bottom: it.box[3], text: it.text, items: [it],
                         size: spec.size, bold: spec.bold, italic: spec.italic, dir: it.rot > 0 ? 1 : -1, before: 0 });
  }
  /* Колонки: абзацы, лежащие рядом (шапка бланка в две колонки, адресат | дата, подпись | фамилия), уходят в таблицу
     без рамок — иначе правая колонка окажется ниже левой. В отрезке абзацев и рисунков между таблицами ищется пара
     соседних по высоте элементов с просветом (пару начинают абзацы и рисунки высотой в строку-две — строки, которые
     движок не прочитал); затем колонки принимают элементы сверху вниз, пока те не заходят на чужую колонку,
     не заголовок и не отстают от низа колонок больше чем на полторы строки */
  const xRange = p => p.xr || (p.xr = p.items ? [Math.min(...p.items.map(it => it.box[0])), Math.max(...p.items.map(it => it.box[2]))] : [p.box[0], p.box[2]]);
  const seed = e => e.kind === 'p' || e.box[3] - e.box[1] <= 2.5 * lh0;
  const colX = col => [Math.min(...col.map(p => xRange(p)[0])), Math.max(...col.map(p => xRange(p)[1]))];
  const byTop = (a, b) => a.top - b.top || xRange(a)[0] - xRange(b)[0];
  const colsEl = cols => {
    for (const c of cols) c.sort(byTop);
    const xs = cols.map(colX), x0 = Math.min(...xs.map(v => v[0])), x1 = Math.max(...xs.map(v => v[1])), pad = tw(2.2 * lh0);
    // pad — запас ширины каждой клетки: шрифт документа шире шрифта снимка, текст колонки не должен переноситься
    return { kind: 'cols', cols, x0, x1, left: tw(x0 - cx0), width: tw(x1 - x0), shares: [xs[1][0] - x0, x1 - xs[1][0]], pad,
      cellLeft: [0, tw(xs[1][0] - x0) + pad], top: Math.min(...cols.map(c => c[0].top)), bottom: Math.max(...cols.map(c => c[c.length - 1].bottom)) };
  };
  const inColumns = seg => {
    const groups = [];
    let buf = seg.slice();
    while (buf.length >= 2) {
      const ls = buf.slice().sort(byTop);
      let pair = null;
      for (let j = 1; j < ls.length && !pair; j++) for (let i = 0; i < j && !pair; i++) {
        const a = ls[i], b = ls[j];
        if (!seed(a) || !seed(b) || b.top > a.bottom - 0.3 * lh0 || a.top > b.bottom - 0.3 * lh0) continue;   // не рядом по высоте
        if (xRange(b)[0] >= xRange(a)[1] + 3 * lh0 || xRange(a)[0] >= xRange(b)[1] + 3 * lh0) {
          pair = xRange(a)[0] <= xRange(b)[0] ? [a, b] : [b, a];                          // просвет между ними шире любого пробела
        }
      }
      if (!pair) break;
      const cols = [[pair[0]], [pair[1]]];
      let bottom = Math.max(pair[0].bottom, pair[1].bottom);
      const top0 = Math.min(pair[0].top, pair[1].top) - 0.5 * lh0;
      const rest = ls.filter(e => e !== pair[0] && e !== pair[1] && e.top >= top0);   // колонки растут вниз: что выше пары, им не принадлежит
      let cut = 0;
      for (; cut < rest.length; cut++) {
        const el = rest[cut], [x0, x1] = xRange(el), [lx0, lx1] = colX(cols[0]), [rx0, rx1] = colX(cols[1]);
        const ci = x1 <= rx0 - 1.5 * lh0 ? 0 : x0 >= lx1 + 1.5 * lh0 ? 1 : -1;
        if (ci < 0 || el.role === 'h' || el.role === 'title' || el.top > bottom + 1.5 * lh0) break;
        cols[ci].push(el);
        bottom = Math.max(bottom, el.bottom);
      }
      const members = new Set(cols[0].concat(cols[1]));
      groups.push({ el: colsEl(cols), members });
      buf = ls.filter(e => !members.has(e));
    }
    // порядок потока сохраняется: колонки встают на место своего первого элемента (рисунок подписи не прыгает выше строки)
    const out = [];
    for (const e of seg) {
      const g = groups.find(q => q.members.has(e));
      if (g) { if (!g.done) { g.done = true; out.push(g.el); } } else out.push(e);
    }
    return out;
  };
  {
    const out = [], seg = [];
    const flush = () => { if (seg.length) { out.push(...(seg.length >= 2 ? inColumns(seg) : seg)); seg.length = 0; } };
    for (const el of flow) { if (el.kind === 'p' || el.kind === 'img') seg.push(el); else { flush(); out.push(el); } }
    flush();
    flow.length = 0;
    flow.push(...out);
  }

  const merged = exact ? flow.slice() : [];
  // абзац, разорванный на блоки (у перекошенных строк Indra не связывает строки в блок): строки одной ширины с
  // нормальным шагом, предыдущая доведена до края — это один абзац; заголовки и подписи сливаются по тесноте
  const g0 = median(flow.filter(e => e.kind === 'p' && e.items.length >= 2).map(e => median(e.items.slice(1).map((it, i) => it.box[1] - e.items[i].box[3])))) || 0.3 * medIh;
  if (!exact) {
    for (const el of flow) {
      if (el.kind === 'cols') { merged.push(el); continue; }   // колонки не сливаются ни с чем
      const prev = merged[merged.length - 1];
      let join = false;
      if (prev && prev.kind === 'p' && el.kind === 'p') {
        const gap = el.top - prev.bottom, last = prev.items[prev.items.length - 1], first = el.items[0];
        const sameColumn = Math.abs(first.box[0] - prev.items[0].box[0]) <= 0.04 * W || Math.abs(first.box[0] - last.box[0]) <= 0.04 * W;
        // через просвет почти в строку (граница абзацев внутри блока) абзацы не сливаются
        const near = gap <= 0.8 * (pitchOf(prev.items) || 1.3 * medIh);
        const newItem = LAYOUT_LIST_MARK.test(el.text) || first.rr || last.rr;                   // следующий пункт списка («2. …») — новый абзац
        if (prev.role === 'body' && el.role === 'body' && !newItem && prev.align === el.align && Math.abs(prev.size - el.size) <= 1 && gap <= 1.3 * (g0 + medIh) && sameColumn && near
            && (last.box[2] >= cx1 - 0.08 * contentW || /^[a-zа-яё,;)]/.test(el.text))) join = true;
        else if (prev.role === el.role && el.role !== 'body' && el.role !== 'list' && gap <= 0.9 * medIh && first.box[2] > last.box[0] && first.box[0] < last.box[2]) join = true;
      }
      if (join) merged[merged.length - 1] = paraSpec(prev.items.concat(el.items), el.label);
      else merged.push(el);
    }
    // короткая строка без точки в конце, похожая на название (Indra не всегда узнаёт в ней заголовок) — подзаголовок
    merged.forEach(el => {
      const t = (el.text || '').trim();
      if (el.kind === 'p' && el.role === 'body' && el.items.length === 1 && !LAYOUT_LIST_MARK.test(t) && t.length <= 70
          && !el.items[0].rr && el.items[0].box[2] - el.items[0].box[0] < 0.6 * contentW && !/[.!?;…:]$/.test(t) && isTitleLike(t)) {
        el.role = 'h'; el.bold = true;
      }
    });
  }
  // цифры номера страницы, стоящие столбиком (номер подписан вдоль края), — одна строка
  const joinStacked = paras => {
    const out = [];
    for (const p of paras) {
      const last = out[out.length - 1];
      if (last && [...last.text].length === 1 && [...p.text].length === 1 && Math.abs(last.left - p.left) <= 300 && p.top - last.bottom < 0.8 * medIh) { last.text += p.text; last.bottom = p.bottom; }
      else out.push(p);
    }
    return out;
  };
  // основной текст — по шагу строк многострочных абзацев; затем кегли и интервалы (просвет сверх обычного межстрочного)
  if (!exact) {
    // высота чернила основной строки — та же мера, что у коротких строк (высота, ограниченная шагом её абзаца):
    // шаг многострочных абзацев подводил, когда текст набран с большим интервалом или абзаца всего два
    const inkPx = [];
    for (const e of merged) {
      if (e.kind !== 'p' || e.role !== 'body' || LAYOUT_RUNNING.test(e.label)) continue;
      const p = pitchOf(e.items);
      for (const it of e.items) inkPx.push(Math.min((it.ih || medIh) * 1.1, (p || Infinity) / 1.15));
    }
    refPx = median(inkPx);
    const pitchRef = median(merged.filter(e => e.kind === 'p' && e.role === 'body' && e.items.length >= 2).map(e => pitchOf(e.items)));
    merged.forEach((el, i) => {               // одиночной строке шаг дают соседи: шрифт не выше расстояния до соседней строки
      if (el.kind !== 'p' || el.items.length !== 1) return;
      const prev = merged[i - 1], next = merged[i + 1];
      const far = 2.2 * (pitchRef || 2.5 * medIh);
      const d = [prev && prev.items && prev.items.length ? el.top - prev.items[prev.items.length - 1].box[1] : 0,
                 next && next.items && next.items.length ? next.items[0].box[1] - el.top : 0].filter(v => v > 0.6 * medIh && v <= far);
      if (d.length) el.items.pitch = Math.min(...d);
    });
    if (refPx) for (const el of merged) {
      if (el.kind === 'p') el.size = sizeOf(el.items, el.role);
      else if (el.kind === 'table') for (const r of el.table.rows) for (const c of r.cells) if (c.items.length) c.size = sizeOf(c.items, 'cell');
      else if (el.kind === 'cols') for (const c of el.cols) for (const p of c) if (p.items) p.size = sizeOf(p.items, p.role);
      if (el.kind === 'img') el.size = CONFIG.ocrBodyPt;
    }
    for (const el of merged) if (el.kind === 'table') unifyTable(el);
    if (refPx) for (const p of header.concat(footer)) p.size = sizeOf(p.items, 'cell');
  }
  const headerBottom = header.length ? Math.max(...header.map(p => p.bottom)) : 0;
  merged.forEach((el, i) => {
    const box0 = el.box || el.bbox || (el.items && el.items[0].box) || [el.x0, 0, el.x1, 0];
    el.leftPx = el.items ? Math.min(...el.items.map(it => it.box[0])) : box0[0];
    el.right = el.items ? Math.max(...el.items.map(it => it.box[2])) : box0[2];
    if (el.kind === 'img') { el.left = tw(el.box[0] - cx0); el.width = tw(el.box[2] - el.box[0]); }
    if (el.kind === 'rot') el.left = tw(el.box[0] - cx0);
    if (el.kind === 'cols') {                          // интервалы внутри колонки — от предыдущего абзаца этой же колонки
      for (const c of el.cols) c.forEach((p, j) => { p.inside = j ? tw(Math.max(0, p.top - c[j - 1].bottom - g0)) : 0; });
    }
    const prev = merged[i - 1];
    el.before = prev ? tw(Math.max(0, el.top - prev.bottom - g0))
                     : (headerBottom ? Math.min(4000, Math.max(0, tw(el.top - headerBottom) - 600)) : 0);
    if (el.kind === 'table') el.before = Math.max(el.before, 60);
  });
  // рамка вокруг текста — рамка бланка: в документе она станет границей страницы
  const fr = layout.frame;
  const frame = !!fr && body.length > 0 && body.every(it => it.box[0] >= fr[0] - lh0 && it.box[2] <= fr[2] + lh0 && it.box[1] >= fr[1] - lh0 && it.box[3] <= fr[3] + lh0);
  return { header: joinStacked(header), footer: joinStacked(footer), flow: merged, landscape: W > H, ptPerPx, width: W, height: H, frame };
}

/* Поток текстовых страниц PDF (текстовый слой) в тех же элементах: строка — абзац, «## …» — заголовок */
function textPageFlow(text) {
  const flow = String(text || '').split('\n').filter(l => l.trim()).map(line => {
    const h = /^#{1,6}\s+(.*)$/.exec(line);
    return { kind: 'p', role: h ? 'h' : 'body', text: h ? h[1] : line, align: 'left', size: h ? 12 : CONFIG.ocrBodyPt, bold: !!h, italic: false,
             left: 0, first: 0, line: 0, before: 0, after: h ? 120 : 60, top: 0, bottom: 0, items: [] };
  });
  return flow.length ? { header: [], footer: [], flow, landscape: false, ptPerPx: 0.4 } : null;
}

/* Рисунки вырезаем из страницы, пока её растр доступен (холст или ImageBitmap): страницы не нужно держать
   в памяти до сборки DOCX. Кроме рисунков потока вырезаем рисунки в клетках таблиц */
function cutPictures(flow, source) {
  if (!flow || !source) return flow;
  const cut = el => {
    if (!el.box || el.img || el.skip) return;
    const x = Math.round(el.box[0]), y = Math.round(el.box[1]);
    const c = document.createElement('canvas');
    c.width = Math.max(1, Math.min(source.width - x, Math.round(el.box[2]) - x));
    c.height = Math.max(1, Math.min(source.height - y, Math.round(el.box[3]) - y));
    if (x < 0 || y < 0 || c.width < 3 || c.height < 3) { el.skip = true; releaseCanvas(c); return; }
    c.getContext('2d').drawImage(source, x, y, c.width, c.height, 0, 0, c.width, c.height);
    el.img = c; el.w = c.width; el.h = c.height;
  };
  for (const el of flow.flow) {
    if (el.kind === 'img') cut(el);
    else if (el.kind === 'table') for (const r of el.table.rows) for (const c of r.cells) for (const p of c.pics || []) cut(p);
    else if (el.kind === 'cols') for (const c of el.cols) for (const p of c) if (p.kind === 'img') cut(p);
  }
  return flow;
}

/* Ключ строки для поиска общего колонтитула: номер страницы — любой (цифры скрыты), название с номером — без номера;
   суммы и даты («234,75», «1 174 800») — сами по себе: в графе ведомости на каждой странице свои */
function runningKey(text) {
  const t = String(text).toLowerCase().replace(/\s+/g, ' ').trim();
  return /\d[.,]\d|\d\s\u00a0?\d{3}(?!\d)/.test(t) ? t : t.replace(/\d+/g, '#');
}

/* Колонтитул повторяется от страницы к странице: строка у верхнего или нижнего края, одинаковая (цифры не в счёт)
   не менее чем на половине страниц, — колонтитул, даже если на этой странице его не узнали */
function unifyRunning(layouts) {
  const pages = layouts.filter(Boolean);
  if (pages.length < 2) return;
  const need = Math.max(2, Math.ceil(pages.length / 2)), seen = {};
  for (const L of pages) {
    const H = L.height || 1;
    for (const it of L.items || []) {
      if (!it.text || !it.box || it.pic || it.rot || Number.isInteger(it.t)) continue;   // строка таблицы и вертикальная надпись — не колонтитул
      const cy = (it.box[1] + it.box[3]) / 2;
      const zone = cy < 0.14 * H ? 'Page-Header' : cy > 0.86 * H ? 'Page-Footer' : null;
      if (zone) (seen[zone + '|' + runningKey(it.text)] = seen[zone + '|' + runningKey(it.text)] || []).push([L, it, zone]);
    }
  }
  for (const key of Object.keys(seen)) {
    const hits = seen[key];
    if (new Set(hits.map(h => h[0])).size < need) continue;
    for (const [L, it, zone] of hits) it.label = zone;
  }
  for (const L of pages) {                  // блок, где колонтитул смешался с текстом, делится: колонтитул — отдельным блоком
    const out = [];
    for (const b of L.blocks || []) {
      const run = (b.items || []).map(k => L.items[k]).filter(it => it && LAYOUT_RUNNING.test(it.label));
      if (!run.length || run.length === b.items.length) { if (run.length) b.label = run[0].label; out.push(b); continue; }
      const rest = b.items.filter(k => !run.includes(L.items[k]));
      if (rest.length) out.push({ label: b.label, box: b.box, items: rest });
      out.push({ label: run[0].label, box: b.box, items: run.map(it => it.i) });
    }
    L.blocks = out;
  }
}

/* Фрагменты текстового слоя страницы PDF: [x0, x1, базовая, кегль, флаги (1 — полужирный, 2 — курсив), текст]
   в пунктах. Текст, набранный вертикально (подпись у края чертежа, ярлык на фото), несёт ещё три элемента:
   направление чтения (1 — снизу вверх, −1 — сверху вниз) и рамку по длине текста [y0, y1].
   rotation — полный поворот страницы (её /Rotate плюс ориентация чтения, см. readingRotation):
   координаты — в ориентации растра, показанного с тем же поворотом */
async function pdfTextFrags(page, tc, rotation) {
  tc = tc || await page.getTextContent();
  const vp = page.getViewport({ scale: 1, rotation });
  const T = pdfjsLib.Util;
  const out = [];
  const fontOf = name => {
    try { const f = page.commonObjs && page.commonObjs.has(name) ? page.commonObjs.get(name) : null; return f ? ((f.bold || f.black ? 1 : 0) | (f.italic ? 2 : 0)) : 0; } catch (e) { return 0; }
  };
  const push = (str, m, width, em, fl) => {
    str = String(str == null ? '' : str).replace(/\s+/g, ' ');
    if (!str.trim()) return;
    const adv = Math.hypot(m[0], m[1]) || 1, up = Math.hypot(m[2], m[3]) || em || 10;
    const dx = m[0] / adv * width, dy = m[1] / adv * width, ux = m[2] / up * up, uy = m[3] / up * up;
    const xs = [m[4], m[4] + dx, m[4] + ux, m[4] + dx + ux], ys = [m[5], m[5] + dy, m[5] + uy, m[5] + dy + uy];
    const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
    if (Math.abs(m[1]) > 0.2 * adv) {                  // вертикальный текст идёт вверх (отрицательный наклон) или вниз
      out.push([x0, x1, y0, em || up, fl, str, m[1] < 0 ? 1 : -1, y0, y1]);
      return;
    }
    out.push([x0, x1, m[5], em || up, fl, str]);
  };
  for (const it of tc.items) {
    if (typeof it.str !== 'string') continue;
    const st = tc.styles && tc.styles[it.fontName];
    const fl = st && (st.fontWeight != null || st.fontStyle != null)
      ? (st.fontWeight === 'bold' || st.fontWeight === '900' ? 1 : 0) | (st.fontStyle === 'italic' ? 2 : 0) : fontOf(it.fontName);
    push(it.str, T.transform(vp.transform, it.transform), it.dir === 'rtl' ? -it.width : it.width, it.height, fl);
  }
  try {                                     // значения полей форм живут в аннотациях, не в потоке содержимого
    for (const a of await page.getAnnotations()) {
      if (a.subtype !== 'Widget' || typeof a.fieldValue !== 'string' || !a.fieldValue.trim()) continue;
      const r = vp.convertToViewportRectangle(a.rect), h = Math.abs(r[3] - r[1]);
      const em = a.fontSize > 0 ? a.fontSize : 0.7 * h;
      push(a.fieldValue, [1, 0, 0, 1, Math.min(r[0], r[2]) + 0.15 * em, Math.max(r[1], r[3]) - (h - em) / 2 - 0.22 * em], 0.55 * em * a.fieldValue.length, em, 0);
    }
  } catch (e) { /* аннотации необязательны */ }
  return out;
}

/* Строка без движка: фрагменты одной базовой линии с просветом не шире кегля — в порядке сверху вниз */
function layoutFromFrags(frags, k, canvas) {
  const fs = frags.map(f => [f[0] * k, f[1] * k, f[2] * k, f[3] * k, f[4], f[5]]).sort((a, b) => a[2] - b[2] || a[0] - b[0]);
  const lines = [];
  for (const f of fs) {
    const L = lines[lines.length - 1];
    if (L && Math.abs(L.yb - f[2]) <= 0.4 * Math.max(f[3], L.em) && f[0] - L.x1 <= 1.2 * f[3] && f[0] - L.x1 >= -0.3 * f[3]) {
      L.x1 = Math.max(L.x1, f[1]); L.parts.push(f);
    } else lines.push({ x0: f[0], x1: f[1], yb: f[2], em: f[3], parts: [f] });
  }
  const items = lines.map((L, i) => { const em = Math.max(...L.parts.map(p => p[3])); return { i, box: [L.x0, L.yb - 0.75 * em, L.x1, L.yb + 0.22 * em], conf: 100, ang: 0, ih: 0.8 * em, em,
    bold: L.parts.every(p => p[4] & 1), italic: L.parts.some(p => p[4] & 2), t: null, label: '', block: i, drop: false, text: L.parts.map(p => p[5].trim()).join(' ') }; });
  items.sort((a, b) => a.box[1] - b.box[1] || a.box[0] - b.box[0]);
  return { width: canvas.width, height: canvas.height, items, tables: [], pictures: [], exact: false,
           blocks: items.map((it, i) => ({ label: '', box: it.box.slice(), items: [it.i] })).sort((a, b) => a.box[1] - b.box[1] || a.box[0] - b.box[0]) };
}

function layoutFromTextLayer(res, canvas) {
  const byIndex = new Map();
  (res.lines || []).forEach((l, i) => { const box = normalizeBox(l.box); if (box) byIndex.set(i, { i, box, conf: 100, ang: 0, ih: 0.8 * (Number(l.em) || 0), em: Number(l.em) || 0,
    bold: !!l.bold, italic: !!l.italic, t: Number.isInteger(l.t) ? l.t : null, label: '', block: -1, pic: !!l.pic, rot: Number(l.rot) || 0, drop: !l.text, text: String(l.text || '') }); });
  const litems = [...byIndex.values()];
  const blocks = (res.blocks || []).map(b => { const box = normalizeBox(b.bbox); return box ? { label: String(b.label || ''), box, items: (b.lines || []).filter(k => byIndex.has(k)) } : null; }).filter(Boolean);
  blocks.forEach((b, bi) => b.items.forEach(k => { byIndex.get(k).block = bi; byIndex.get(k).label = b.label; }));
  return { width: canvas.width, height: canvas.height, items: litems, blocks, tables: layoutTables(res.tables, byIndex), pictures: layoutPictures(res.pictures), frame: normalizeBox(res.frame), shades: layoutShades(res.shades), exact: true };
}

async function engineLayout(canvas, frags, images, soft) {
  const res = await rejectOnStop(fetchAbortable(`${helperInfo.url}/layout`, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ image: canvas.toDataURL('image/jpeg', 0.88), frags, images, soft }) }, CONFIG.ocrPageTimeout, 'макет'));
  let j = null;
  try { j = await res.json(); } catch (e) { /* не JSON */ }
  if (!res.ok || !j || !j.ok) throw new Error((j && j.error) || `макет: HTTP ${res.status}`);
  return j;
}

/* О страницах PDF то, чего не даёт pdf.js (движок, /pdfinfo): по каждой странице — слова текстового слоя
   с мягким дефисом (pdf.js его выбрасывает, а на странице это напечатанный дефис: «мастер-эксперт» выходит
   «мастерэксперт») и рамки картинок в пунктах (светлые части фото не дают чернала — по растру рамку не найти).
   Движка нет либо он без /pdfinfo — null: макет строится без этого. Ответ читается один раз на файл */
async function pdfInfo(file) {
  if (file._pdfInfo) return file._pdfInfo;
  file._pdfInfo = (async () => {
    try {
      const res = await rejectOnStop(fetchAbortable(`${helperInfo.url}/pdfinfo`, { method: 'POST', headers: { 'Content-Type': 'application/octet-stream' }, body: file },
        3 * 60 * 1000, 'сведения о PDF'));
      const j = await res.json().catch(() => null);
      return res.ok && j && j.ok && Array.isArray(j.pages) ? j : null;
    } catch (e) {
      if (stopRequested) throw e;
      console.warn('Сведения о PDF недоступны:', e);
      return null;
    }
  })();
  try { return await file._pdfInfo; } catch (e) { file._pdfInfo = null; throw e; }   // «Остановить» не должно запоминаться на повтор
}

/* Текст страницы (Markdown) — с теми же возвращёнными дефисами: в слове внутри строки и на конце строки,
   на которой слово оборвалось (продолжение — на следующей). Для макета строк это делает движок */
function softHyphenText(text, words) {
  let lines = String(text).split('\n');
  const NW = '[^\\p{L}\\p{N}]';                      // «не буква»: \w в JavaScript знает только латиницу
  for (const raw of words || []) {
    const parts = String(raw).toLowerCase().split('\xad');
    parts[0] = parts[0].replace(new RegExp('^' + NW + '+', 'u'), '');
    parts[parts.length - 1] = parts[parts.length - 1].replace(new RegExp(NW + '+$', 'u'), '');
    if (parts.some(p => !p)) continue;
    const esc = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    if (lines.some(l => l.toLowerCase().includes(parts.join('')))) {
      const re = new RegExp('(?<![\\p{L}\\p{N}])(' + parts.map(esc).join(')(') + ')(?![\\p{L}\\p{N}])', 'giu');
      lines = lines.map(l => l.replace(re, (...m) => m.slice(1, parts.length + 1).join('-')));   // «000-00-00»
    } else {
      const end = new RegExp('(?<![\\p{L}\\p{N}])' + esc(parts[0]) + '\\s*$', 'iu');
      lines = lines.map(l => end.test(l) ? l.replace(/\s+$/, '') + '-' : l);
    }
  }
  return lines.join('\n');
}

/* Ориентация чтения страницы (дополнительный поворот по часовой стрелке, при котором основной текст
   горизонтален). pdf.js даёт текст в неповёрнутых координатах, а показывается страница со своим поворотом
   (/Rotate): страница, сохранённая без нужного поворота или с лишним, показывает текст вертикально либо
   вверх ногами — и строки макета перемешиваются. Ориентацию задаёт направление самого текста */
function readingRotation(page, tc) {
  const T = pdfjsLib.Util, vp = page.getViewport({ scale: 1 });
  const weight = [0, 0, 0, 0];                        // вправо | вниз | влево (вверх ногами) | вверх
  for (const it of tc.items) {
    if (typeof it.str !== 'string' || !it.str.trim()) continue;
    const m = T.transform(vp.transform, it.transform);
    weight[((Math.round(Math.atan2(m[1], m[0]) / (Math.PI / 2)) % 4) + 4) % 4] += it.str.length;
  }
  const best = weight.indexOf(Math.max(...weight));
  return best && weight[best] >= 0.7 * weight.reduce((a, b) => a + b, 0) ? (4 - best) * 90 % 360 : 0;
}

/* Рамка из показанных координат — в координатах страницы, повёрнутой на turn градусов по часовой стрелке */
function turnedRect(r, turn, W, H) {
  const map = ([x, y]) => turn === 90 ? [H - y, x] : turn === 180 ? [W - x, H - y] : turn === 270 ? [y, W - x] : [x, y];
  const q = [map([r[0], r[1]]), map([r[2], r[3]])];
  return [Math.min(q[0][0], q[1][0]), Math.min(q[0][1], q[1][1]), Math.max(q[0][0], q[1][0]), Math.max(q[0][1], q[1][1])];
}

/* Страница текстового PDF → {layout, canvas}: строки собирает движок (он же находит на растре линейки
   таблиц и рисунки), абзацы, заголовки и списки — по геометрии строк. Без движка — строки построчно.
   facts — страница из pdfInfo: мягкие дефисы слов и рамки картинок */
async function pdfPageLayout(page, facts) {
  const tc = await page.getTextContent();
  const turn = readingRotation(page, tc);             // растр, текстовый слой и рамки картинок — в одной ориентации
  const rotation = (page.rotate + turn) % 360;
  const frags = await pdfTextFrags(page, tc, rotation);
  if (!frags.length) return null;
  const canvas = await renderPageCanvas(page, CONFIG.textPageRenderPx, rotation);
  try {
    const vp = page.getViewport({ scale: 1, rotation }), k = canvas.width / vp.width;
    // рамки картинок — в пиксели растра; страница по pdf.js и по движку должна быть того же размера
    const pf = facts && Number.isFinite(facts.w) && Number.isFinite(facts.h) ? facts : null;
    const shown = pf ? (turn % 180 ? [pf.h, pf.w] : [pf.w, pf.h]) : [];
    const same = pf && Math.abs(shown[0] * k - canvas.width) <= 0.02 * canvas.width && Math.abs(shown[1] * k - canvas.height) <= 0.02 * canvas.height;
    const images = same ? (pf.images || []).map(r => turnedRect(r, turn, pf.w, pf.h).map(v => v * k)) : [];
    let layout = null;
    if (typeof helperInfo !== 'undefined' && helperInfo && helperInfo.url) {
      const px = fr => [fr[0] * k, fr[1] * k, fr[2] * k, fr[3] * k, fr[4], fr[5]].concat(fr.length > 6 ? [fr[6], fr[7] * k, fr[8] * k] : []);
      try { layout = layoutFromTextLayer(await engineLayout(canvas, frags.map(px), images, (pf && pf.soft) || []), canvas); }
      catch (e) { if (stopRequested) throw e; console.warn('Макет по растру недоступен, страницы — построчно:', e); }
    }
    return { layout: layout || layoutFromFrags(frags, k, canvas), canvas };
  } catch (e) { releaseCanvas(canvas); throw e; }
}

/* Страница PDF с текстовым слоем → заготовка для DOCX: макет (строки собирает движок, таблицы и рисунки —
   по растру страницы) и сжатый растр, из которого потом вырезаются рисунки. Макет не построился — страница картинкой */
async function textPageSpec(pdf, pageNum, index, total, facts) {
  updateFileProgress(index, ((pageNum - 0.5) / total) * 100, `Стр. ${pageNum}/${total}: макет...`);
  const spec = { layout: null, linesAsPics: false };
  try {
    const pl = await pdfPageLayout(await pdf.getPage(pageNum), facts);
    try { spec.blob = await canvasToBlob(pl.canvas, 'image/jpeg', CONFIG.jpegQuality); spec.width = pl.canvas.width; spec.height = pl.canvas.height; }
    finally { releaseCanvas(pl.canvas); }
    spec.layout = pl.layout;
  } catch (e) {
    if (stopRequested) throw e;
    console.warn(`Макет стр. ${pageNum} не построен, страница — картинкой:`, e.message);
    const c = await renderPageAdaptive(pdf, pageNum, 2500);
    try { spec.blob = await canvasToBlob(c, 'image/jpeg', CONFIG.jpegQuality); spec.width = c.width; spec.height = c.height; }
    finally { releaseCanvas(c); }
  }
  return spec;
}

/* Растр страницы для вырезки рисунков: декодированный образ (холст — только если браузер его не декодирует) */
async function pageSource(blob) {
  try { return await createImageBitmap(blob); } catch (e) { return loadImageToCanvas(blob); }
}

/* Заготовки страниц → страницы для createLayoutDocx: общие колонтитулы, поток каждой страницы
   и вырезанные из её растра рисунки (растр после этого освобождается). Страница без потока остаётся картинкой */
async function layoutPages(specs) {
  unifyRunning(specs.map(s => s.layout));
  const pages = [];
  for (const spec of specs) {
    throwIfStopped();
    const flow = spec.blob && spec.layout ? buildPageFlow(spec.layout, { linesAsPics: !!spec.linesAsPics }) : null;
    if (!flow) { if (spec.blob) pages.push({ blob: spec.blob, width: spec.width, height: spec.height }); continue; }
    const src = await pageSource(spec.blob);
    try { pages.push({ flow: cutPictures(flow, src) }); } finally { if (src.close) src.close(); else releaseCanvas(src); }
  }
  return pages;
}

/* DOCX из потоков страниц: страницы идут с разрывом, страницы с разными колонтитулами — разделами.
   Страница без потока (nothing recognized) выходит картинкой во всю полосу */
async function createLayoutDocx(pages, opts = {}) {
  requireLib(typeof JSZip !== 'undefined', 'JSZip');
  pages = pages.filter(Boolean);
  if (!pages.length) throw new Error('Нет страниц для создания DOCX');
  for (const pg of pages) cutPictures(pg.flow, pg.canvas || pg.bitmap);   // вырезано заранее — не повторяется
  const zip = new JSZip();
  const media = zip.folder('word').folder('media');
  const REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships/';
  const rels = [`<Relationship Id="rIdStyles" Type="${REL}styles" Target="styles.xml"/>`];
  const overrides = ['<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'];
  let n = 0, mediaN = 0;
  const newId = () => `rId${++n}`;
  const PAGE_BREAK = '<w:r><w:br w:type="page"/></w:r>';
  const rPr = o => `<w:rPr>${o.bold ? '<w:b/>' : ''}${o.italic ? '<w:i/>' : ''}<w:sz w:val="${Math.round(o.size * 2)}"/></w:rPr>`;
  const runXml = (text, o) => `<w:r>${rPr(o)}<w:t xml:space="preserve">${xmlEscape(text)}</w:t></w:r>`;
  const pPrXml = p => {
    const style = p.role === 'h' ? '<w:pStyle w:val="Heading2"/>' : p.role === 'title' ? '<w:pStyle w:val="Heading1"/>' : p.role === 'list' ? '<w:pStyle w:val="ListParagraph"/>' : '';
    const jc = p.align && p.align !== 'left' ? `<w:jc w:val="${p.align}"/>` : '';
    const ind = (p.left || p.first) ? `<w:ind w:left="${Math.max(0, p.left)}"${p.first < 0 ? ` w:hanging="${-p.first}"` : p.first > 0 ? ` w:firstLine="${p.first}"` : ''}/>` : '';
    const sp = `<w:spacing w:before="${p.before || 0}" w:after="${p.after || 0}"${p.line ? ` w:line="${p.line}" w:lineRule="atLeast"` : ''}/>`;
    return `<w:pPr>${style}${p.role === 'h' || p.role === 'title' ? '<w:keepNext/>' : ''}${jc}${ind}${sp}</w:pPr>`;
  };
  const paraXml = p => `<w:p>${pPrXml(p)}${p.text ? runXml(p.text, p) : ''}</w:p>`;
  // абзац из прогонов: {text} — текст, {field: true, text} — поле PAGE с показанным значением
  const runsXml = (p, runs) => `<w:p>${pPrXml(p)}${runs.map(r => !r.text ? '' : r.field
    ? `<w:fldSimple w:instr=" PAGE "><w:r>${rPr(p)}<w:t>${xmlEscape(r.text)}</w:t></w:r></w:fldSimple>` : runXml(r.text, p)).join('')}</w:p>`;
  const drawing = (id, name, cx, cy) => `<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="${cx}" cy="${cy}"/><wp:effectExtent l="0" t="0" r="0" b="0"/><wp:docPr id="${id}" name="${name}"/>` +
    `<wp:cNvGraphicFramePr><a:graphicFrameLocks xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" noChangeAspect="1"/></wp:cNvGraphicFramePr>` +
    `<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">` +
    `<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:nvPicPr><pic:cNvPr id="${id}" name="${name}"/><pic:cNvPicPr/></pic:nvPicPr>` +
    `<pic:blipFill><a:blip r:embed="${id}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="${cx}" cy="${cy}"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>`;
  const addMedia = async (canvas, type) => {
    const big = canvas.width * canvas.height > 250000;
    const blob = await canvasToBlob(canvas, big ? 'image/jpeg' : type, 0.9);
    const name = `image${++mediaN}.${big ? 'jpeg' : 'png'}`, id = newId();
    media.file(name, await blob.arrayBuffer());
    rels.push(`<Relationship Id="${id}" Type="${REL}image" Target="media/${name}"/>`);
    return { id, name };
  };
  const ctx = { fit: 1, gap: 1 };                      // вписывание страницы в лист: множитель кегля и рисунков, доля интервалов
  const half = v => Math.round(v * 2) / 2;
  const scaled = p => ctx.fit === 1 ? p : Object.assign({}, p, { size: Math.max(6, half(p.size * ctx.fit)), line: p.line * ctx.fit });
  const beforeOf = el => Math.round((el.before || 0) * ctx.gap);
  const colWidths = el => el.table.cols.map(f => Math.max(280, Math.round(Math.min(el.width, DOCX_TEXT_W) * f)));
  // рисунок в клетке (печать, подпись, фото) — в масштабе страницы и не шире клетки
  const cellPicK = (p, cw, pt) => Math.min(pt * 12700, (cw - 120) * 635 / Math.max(1, p.w), 2.2 * DOCX_TEXT_W * 635 / Math.max(1, p.h)) * ctx.fit;
  const tableXml = (el, pt) => {
    const t = el.table, widths = colWidths(el);
    const total = widths.reduce((a, b) => a + b, 0), colsN = widths.length;
    const b_ = (tag, on, sz) => `<w:${tag} w:val="${on ? 'single' : 'none'}" w:sz="${sz || 4}" w:space="0" w:color="auto"/>`;
    let xml = `<w:tbl><w:tblPr><w:tblW w:w="${total}" w:type="dxa"/><w:tblInd w:w="${Math.max(0, el.left)}" w:type="dxa"/>` +
      `<w:tblBorders>${b_('top', true)}${b_('left', t.boxed)}${b_('bottom', true)}${b_('right', t.boxed)}${b_('insideH', true)}${b_('insideV', t.boxed)}</w:tblBorders>` +
      `<w:tblLayout w:type="fixed"/><w:tblCellMar><w:left w:w="57" w:type="dxa"/><w:right w:w="57" w:type="dxa"/></w:tblCellMar></w:tblPr>` +
      `<w:tblGrid>${widths.map(w => `<w:gridCol w:w="${w}"/>`).join('')}</w:tblGrid>`;
    t.rows.forEach(r => {
      const cells = [];
      let expect = 0;
      for (const c of r.cells) {                           // пустые колонки между клетками — тоже клетки
        if (c.c > expect) cells.push({ c: expect, span: c.c - expect, text: '' });
        cells.push(c);
        expect = c.c + c.span;
      }
      if (expect < colsN) cells.push({ c: expect, span: colsN - expect, text: '' });
      xml += `<w:tr><w:trPr><w:trHeight w:val="${Math.round((r.h || 0) * pt * 20 * ctx.fit)}" w:hRule="atLeast"/></w:trPr>`;
      for (const c of cells) {
        const cw = widths.slice(c.c, c.c + c.span).reduce((a, b) => a + b, 0);
        const bottom = r.thick ? '<w:tcBorders><w:bottom w:val="single" w:sz="18" w:space="0" w:color="auto"/></w:tcBorders>' : '';
        const shd = c.fill ? `<w:shd w:val="clear" w:color="auto" w:fill="${c.fill.toString(16).padStart(6, '0')}"/>` : '';   // заливка клетки (шапка, полоса таблицы)
        const imgs = (c.pics || []).filter(p => p.media).map(p => {
          const k = cellPicK(p, cw, pt);
          return `<w:p><w:pPr><w:spacing w:before="0" w:after="0"/></w:pPr>${drawing(p.media.id, p.media.name, Math.round(p.w * k), Math.round(p.h * k))}</w:p>`;
        }).join('');
        xml += `<w:tc><w:tcPr><w:tcW w:w="${cw}" w:type="dxa"/>${c.span > 1 ? `<w:gridSpan w:val="${c.span}"/>` : ''}${bottom}${shd}<w:vAlign w:val="center"/></w:tcPr>` +
               paraXml(scaled({ text: c.text || '', size: c.size || CONFIG.ocrBodyPt, align: c.numeric ? 'right' : 'left', before: 0, after: 0, bold: !!c.bold })) + imgs + `</w:tc>`;
      }
      xml += '</w:tr>';
    });
    return xml + '</w:tbl>';
  };
  /* Колонки (шапка бланка, подпись | фамилия) — строка таблицы без рамок; ширины — по взаимному расположению
     колонок плюс запас на поля клетки. Отступ абзаца считается от края своей клетки */
  const colCells = el => {
    const sum = el.shares.reduce((a, b) => a + b, 0) || 1;
    return el.shares.map(v => Math.max(280, Math.round(el.width * v / sum) + (el.pad || 0)));
  };
  // отступ абзаца в клетке оставляет тексту не меньше 60% ширины клетки: обрывки строк, начавшиеся далеко
  // справа, иначе переносились бы по букве
  const inCell = (p, el, i) => Math.min(Math.max(0, p.left - el.left - (el.cellLeft || [0, 0])[i] - 57), 0.4 * Math.max(0, colCells(el)[i] - 114));
  const colPicK = (p, cw, pt) => Math.min(pt * 12700, (cw - 114) * 635 / Math.max(1, p.w)) * ctx.fit;
  const colsXml = (el, pt) => {
    const widths = colCells(el);
    const none = ['top', 'left', 'bottom', 'right', 'insideH', 'insideV'].map(t => `<w:${t} w:val="none" w:sz="0" w:space="0" w:color="auto"/>`).join('');
    let xml = `<w:tbl><w:tblPr><w:tblW w:w="${widths.reduce((a, b) => a + b, 0)}" w:type="dxa"/><w:tblInd w:w="${Math.max(0, el.left)}" w:type="dxa"/>` +
      `<w:tblBorders>${none}</w:tblBorders><w:tblLayout w:type="fixed"/><w:tblCellMar><w:left w:w="57" w:type="dxa"/><w:right w:w="57" w:type="dxa"/></w:tblCellMar></w:tblPr>` +
      `<w:tblGrid>${widths.map(w => `<w:gridCol w:w="${w}"/>`).join('')}</w:tblGrid><w:tr><w:trPr><w:cantSplit/></w:trPr>`;
    el.cols.forEach((c, i) => {
      xml += `<w:tc><w:tcPr><w:tcW w:w="${widths[i]}" w:type="dxa"/><w:vAlign w:val="top"/></w:tcPr>`;
      xml += c.map(p => p.kind === 'img' && p.media
        ? `<w:p><w:pPr><w:spacing w:before="${Math.round((p.inside || 0) * ctx.gap)}" w:after="0"/></w:pPr>` +
          `${drawing(p.media.id, p.media.name, Math.round(p.w * colPicK(p, widths[i], pt)), Math.round(p.h * colPicK(p, widths[i], pt)))}</w:p>`
        : p.kind === 'img' ? ''
        : paraXml(Object.assign(scaled(p), { left: inCell(p, el, i), before: Math.round((p.inside || 0) * ctx.gap) }))).join('');
      xml += '</w:tc>';
    });
    return xml + '</w:tr></w:tbl>';
  };
  /* Повёрнутая надпись (текст набран вертикально: подпись у края чертежа, ярлык на фото, наименование учреждения
     вдоль края бланка) — строка таблицы без рамок: пустая клетка-отступ до места надписи и клетка с вертикальным
     направлением текста (снизу вверх или сверху вниз). Текст идёт вдоль высоты клетки: ширина клетки — строка текста
     (кегль), высота — длина надписи в шрифте документа (он шире исходного, переноситься она не должна); длиннее
     листа — несколькими строками по порядку чтения. maxLen — высота полосы набора листа в пунктах */
  const rotXml = (el, pt, maxLen) => {
    const none = `<w:tblBorders>${['top', 'left', 'bottom', 'right', 'insideH', 'insideV'].map(t => `<w:${t} w:val="none" w:sz="0" w:space="0" w:color="auto"/>`).join('')}</w:tblBorders>`;
    const bold = !!el.bold, o = scaled(el), size = o.size;
    const w = Math.max(Math.round((el.box[2] - el.box[0]) * pt * 20 * ctx.fit), lineTw(size)) + 60;   // толщина надписи — не меньше строки
    const left = Math.min(Math.max(0, el.left || 0), Math.max(0, DOCX_TEXT_W - w));
    const rest = Math.max(0, DOCX_TEXT_W - left - w);
    const blank = '<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="20" w:lineRule="exact"/></w:pPr></w:p>';
    const empty = cw => cw ? `<w:tc><w:tcPr><w:tcW w:w="${cw}" w:type="dxa"/></w:tcPr>${blank}</w:tc>` : '';
    const parts = measureText(el.text, size, bold, LAYOUT_FAMILY) > maxLen ? wrapText(el.text, size, maxLen, bold, LAYOUT_FAMILY) : [el.text];
    if (el.dir > 0) parts.reverse();                      // снизу вверх: продолжение — в строке над началом
    const rows = parts.map(text => {
      const h = Math.round(measureText(text, size, bold, LAYOUT_FAMILY) * 20 * 1.05) + 120;
      return `<w:tr><w:trPr><w:trHeight w:val="${h}" w:hRule="atLeast"/><w:cantSplit/></w:trPr>${empty(left)}` +
        `<w:tc><w:tcPr><w:tcW w:w="${w}" w:type="dxa"/><w:textDirection w:val="${el.dir > 0 ? 'btLr' : 'tbRl'}"/><w:vAlign w:val="center"/></w:tcPr>` +
        `<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="240" w:lineRule="auto"/></w:pPr>${runXml(text, o)}</w:p></w:tc>${empty(rest)}</w:tr>`;
    }).join('');
    return `<w:tbl><w:tblPr><w:tblW w:w="${DOCX_TEXT_W}" w:type="dxa"/>${none}<w:tblLayout w:type="fixed"/>` +
      `<w:tblCellMar><w:left w:w="0" w:type="dxa"/><w:right w:w="0" w:type="dxa"/></w:tblCellMar></w:tblPr>` +
      `<w:tblGrid>${[left, w, rest].filter(cw => cw > 0).map(cw => `<w:gridCol w:w="${cw}"/>`).join('')}</w:tblGrid>${rows}</w:tbl>`;
  };
  /* Высота страницы в твипах — оценка по переносам (шрифт документа меряется на холсте): чтобы решить,
     вписывается ли исходная страница в лист или её нужно уменьшить */
  const lineTw = size => size * 1.15 * 20;
  const wrapN = (text, size, bold, widthTw) => !text ? 1 : wrapText(text, size, Math.max(200, widthTw) / 20 / 1.06, bold, LAYOUT_FAMILY).length;
  const estFlow = pg => {
    const pt = pg.flow.ptPerPx, sc = v => Math.max(6, half(v * ctx.fit));
    const paraH = (p, widthTw) => wrapN(p.text, sc(p.size), p.bold, (widthTw == null ? DOCX_TEXT_W - (p.left || 0) : widthTw) + (p.first < 0 ? -p.first : 0))
      * Math.max((p.line || 0) * ctx.fit, lineTw(sc(p.size)));
    const gaps = { v: 0 };
    let total = 0;
    for (const part of ['header', 'footer']) for (const p of pg.flow[part]) total += lineTw(sc(p.size)) + 120;
    const cellH = (c, cw) => wrapN(c.text, sc(c.size || CONFIG.ocrBodyPt), !!c.bold, cw - 114) * lineTw(sc(c.size || CONFIG.ocrBodyPt))
      + (c.pics || []).reduce((a, p) => a + (p.w ? p.h * cellPicK(p, cw, pt) / 635 : 0), 0);
    for (const el of pg.flow.flow) {
      gaps.v += el.before || 0;
      let h = 0;
      if (el.kind === 'p') h = paraH(el);
      else if (el.kind === 'rot') h = (el.bottom - el.top) * pt * 20 * ctx.fit + 120;
      else if (el.kind === 'img') h = el.img ? Math.max(lineTw(11), el.img.height * Math.min(pt * 12700, DOCX_TEXT_W / 20 * 12700 / Math.max(1, el.img.width)) * ctx.fit / 635) : 0;
      else if (el.kind === 'table') {
        const widths = colWidths(el);
        for (const r of el.table.rows) {
          const cells = [];                              // как в tableXml: пустые колонки между клетками — тоже клетки
          let expect = 0, content = 0;
          for (const c of r.cells) {
            if (c.c > expect) cells.push({ c: expect, span: c.c - expect, text: '' });
            cells.push(c);
            expect = c.c + c.span;
          }
          if (expect < widths.length) cells.push({ c: expect, span: widths.length - expect, text: '' });
          for (const c of cells) content = Math.max(content, cellH(c, widths.slice(c.c, c.c + c.span).reduce((a, b) => a + b, 0)));
          h += Math.max((r.h || 0) * pt * 20 * ctx.fit, content);
        }
      } else if (el.kind === 'cols') {
        const widths = colCells(el);                     // перенос внутри колонки — по ширине её клетки
        h = Math.max(0, ...el.cols.map((c, i) => c.reduce((a, p) => {
          gaps.v += p.inside || 0;
          return a + (p.inside || 0) * ctx.gap + (p.items ? paraH(p, widths[i] - 114 - inCell(p, el, i))
            : p.img ? Math.max(lineTw(11), p.h * colPicK(p, widths[i], pt) / 635) : 0);
        }, 0)));
      }
      total += (el.before || 0) * ctx.gap + h;
    }
    return { total, gaps: gaps.v };
  };
  /* Страница источника — одна страница документа: не влезая, сначала сжимаются интервалы, затем пропорционально
     кегль и рисунки (не ниже 55%). Очень длинная таблица может перейти на следующий лист — это её естественный вид */
  const fitPage = pg => {
    const flow = pg.flow, avail = (flow.landscape ? 9638 : 14570) * 0.97;
    let e = estFlow(pg);
    if (e.total <= avail) return;
    flow.gapScale = Math.max(0.25, Math.min(1, (avail - (e.total - e.gaps)) / Math.max(1, e.gaps)));
    ctx.gap = flow.gapScale;
    e = estFlow(pg);
    ctx.gap = 1;
    if (e.total <= avail) return;
    flow.fit = Math.max(0.6, Math.min(1, (avail - e.gaps) / Math.max(1, e.total - e.gaps)));   // мельче 60% — лучше перейти на следующий лист
  };
  const imagePage = async pg => {                  // страница, с которой не снято ничего, кроме самой картинки
    try {
      const name = `page${++mediaN}.${pg.blob.type === 'image/jpeg' ? 'jpeg' : 'png'}`, id = newId();
      media.file(name, await pg.blob.arrayBuffer());
      rels.push(`<Relationship Id="${id}" Type="${REL}image" Target="media/${name}"/>`);
      const k = Math.min(DOCX_TEXT_W / 20, (16838 - 2268) / 20) * 12700 / Math.max(pg.width, pg.height * DOCX_TEXT_W / (16838 - 2268));
      return { kind: 'p', xml: `<w:p><w:pPr><w:spacing w:before="0" w:after="0"/></w:pPr>${drawing(id, name, Math.round(pg.width * k), Math.round(pg.height * k))}</w:p>` };
    } catch (e) { console.warn('Страница-картинка не вставлена', e); return null; }
  };
  const pageXml = async pg => {
    if (!pg.flow) { const one = await imagePage(pg); return one ? [one] : []; }
    ctx.fit = pg.flow.fit || 1;
    ctx.gap = pg.flow.gapScale || 1;
    const out = [];
    for (const el of pg.flow.flow) if (el.kind === 'table' || el.kind === 'cols') {   // рисунки клеток и колонок уходят в медиатеку до сборки таблицы
      const pics = el.kind === 'table' ? el.table.rows.reduce((a, r) => a.concat(...r.cells.map(c => c.pics || [])), []) : el.cols.reduce((a, c) => a.concat(c.filter(p => p.kind === 'img')), []);
      for (const p of pics) {
        if (!p.img) continue;
        try { p.media = await addMedia(p.img, 'image/png'); } catch (e) { console.warn('Рисунок в клетке не вставлен', e); } finally { releaseCanvas(p.img); }
      }
    }
    const sep = { kind: 'p', xml: '<w:p><w:pPr><w:spacing w:before="0" w:after="0" w:line="20" w:lineRule="exact"/></w:pPr></w:p>' };   // между таблицами
    for (const el of pg.flow.flow) {
      if (el.skip) continue;
      // две таблицы подряд сливаются в одну: их разделяет пустой абзац высотой в пункт
      if (el.kind === 'table' && out.length && out[out.length - 1].kind === 'table') out.push(sep);
      if (el.kind === 'table') { out.push({ kind: 'table', xml: tableXml(el, pg.flow.ptPerPx) }); continue; }
      if (el.kind === 'cols') { out.push({ kind: 'table', xml: colsXml(el, pg.flow.ptPerPx) }); continue; }
      // вертикальная надпись: перед таблицей — пустой абзац с интервалом до неё (у таблицы интервала нет)
      if (el.kind === 'rot') {
        const maxLen = ((pg.flow.landscape ? 11906 : 16838) - 2268) / 20 - 30;   // полоса набора листа без полей
        out.push({ kind: 'p', xml: `<w:p><w:pPr><w:spacing w:before="${beforeOf(el)}" w:after="0" w:line="20" w:lineRule="exact"/></w:pPr></w:p>` },
                 { kind: 'table', xml: rotXml(el, pg.flow.ptPerPx, maxLen) });
        continue;
      }
      if (el.kind === 'img') {
        if (!el.img) continue;
        try {
          const { id, name } = await addMedia(el.img, 'image/png');
          const k = Math.min(pg.flow.ptPerPx * 12700, DOCX_TEXT_W / 20 * 12700 / Math.max(1, el.img.width)) * ctx.fit;
          out.push({ kind: 'p', xml: `<w:p><w:pPr><w:spacing w:before="${beforeOf(el)}" w:after="0"/><w:ind w:left="${Math.max(0, el.left || 0)}"/></w:pPr>${drawing(id, name, Math.round(el.img.width * k), Math.round(el.img.height * k))}</w:p>` });
        } catch (e) { console.warn('Рисунок не вставлен', e); } finally { releaseCanvas(el.img); }
        continue;
      }
      out.push({ kind: 'p', xml: paraXml(Object.assign(scaled(el), { before: beforeOf(el) })) });
    }
    return out;
  };

  const norm = s => String(s || '').replace(/\d+/g, '#');
  const sections = [];
  for (const pg of pages) {
    const key = pg.flow ? norm(pg.flow.header.map(p => p.text).join('|')) + '\n' + norm(pg.flow.footer.map(p => p.text).join('|')) + (pg.flow.landscape ? 'L' : 'P') + (pg.flow.frame ? 'F' : '') : 'image';
    const last = sections[sections.length - 1];
    if (last && last.key === key) last.pages.push(pg); else sections.push({ key, pages: [pg] });
  }
  /* Колонтитул раздела на всех страницах одинаков, кроме номера страницы: цифры, меняющиеся от страницы
     к странице, выходят полем PAGE, номер на первой странице раздела — начальным номером раздела */
  const pageFields = sec => {
    const res = { header: null, footer: null, start: null };
    if (sec.pages.length < 2) return res;
    const rowsOf = part => sec.pages.map(pg => (pg.flow[part] || []).map(p => p.text));
    for (const part of ['header', 'footer']) {
      const rows = rowsOf(part);
      if (!rows[0].length || rows.some(r => r.length !== rows[0].length)) continue;
      const splitAll = t => t.trim().split(/(\d+)/);
      if (rows[0].some((_, j) => rows.some(r => { const a = splitAll(rows[0][j]), b = splitAll(r[j]); return a.length !== b.length || a.some((v, k) => k % 2 === 0 && v !== b[k]); }))) continue;
      let start = null, varies = false;
      const built = rows[0].map((_, j) => splitAll(rows[0][j]).map((seg, k) => {
        if (k % 2 === 0 || rows.every(r => splitAll(r[j])[k] === seg)) return { text: seg };
        varies = true;
        if (start === null) start = parseInt(seg, 10);
        return { field: true, text: seg };
      }));
      if (varies) { res[part] = built; if (res.start === null) res.start = start; }
    }
    return res;
  };
  /* Отступ абзаца колонтитула не переносится: он оставлял номеру страницы меньше знакоместа, и «137» выходило
     столбиком. Выравнивание и кегль остаются */
  const hdrXml = (tag, paras) => `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:${tag} xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">` +
    paras.map(p => p.runs ? runsXml(Object.assign({}, p, { before: 0, after: 0, line: 0, left: 0, first: 0 }), p.runs) : paraXml(Object.assign({}, p, { before: 0, after: 0, line: 0, left: 0, first: 0 }))).join('') + `</w:${tag}>`;
  let body = '', finalSect = '';
  for (let si = 0; si < sections.length; si++) {
    const sec = sections[si], first = sec.pages[0].flow, final = si === sections.length - 1;
    const hdrId = first && first.header.length ? newId() : null, ftrId = first && first.footer.length ? newId() : null;
    let pageStart = 1;
    for (let k = 0; k < si; k++) pageStart += sections[k].pages.length;
    let pageNumStart = null;                      // нумерация раздела начинается не с единицы (первый лист скана — «5»)
    if (hdrId || ftrId) {
      const fields = pageFields(sec);
      if (fields.start != null && fields.start !== pageStart) pageNumStart = fields.start;
      const part = name => {
        const paras = fields[name] ? first[name].map((p, j) => Object.assign({}, p, { runs: fields[name][j] })) : first[name];
        zip.folder('word').file(`${name}${si + 1}.xml`, hdrXml(name === 'header' ? 'hdr' : 'ftr', paras));
        overrides.push(`<Override PartName="/word/${name}${si + 1}.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.${name}+xml"/>`);
      };
      if (hdrId) { part('header'); rels.push(`<Relationship Id="${hdrId}" Type="${REL}header" Target="header${si + 1}.xml"/>`); }
      if (ftrId) { part('footer'); rels.push(`<Relationship Id="${ftrId}" Type="${REL}footer" Target="footer${si + 1}.xml"/>`); }
    }
    const land = first ? first.landscape : false;
    const side = '<w:top w:val="single" w:sz="6" w:space="24" w:color="auto"/><w:left w:val="single" w:sz="6" w:space="24" w:color="auto"/><w:bottom w:val="single" w:sz="6" w:space="24" w:color="auto"/><w:right w:val="single" w:sz="6" w:space="24" w:color="auto"/>';
    const sect = `<w:sectPr>${hdrId ? `<w:headerReference w:type="default" r:id="${hdrId}"/>` : ''}${ftrId ? `<w:footerReference w:type="default" r:id="${ftrId}"/>` : ''}` +
      `<w:pgSz w:w="${land ? 16838 : 11906}" w:h="${land ? 11906 : 16838}"${land ? ' w:orient="landscape"' : ''}/><w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" w:header="567" w:footer="567" w:gutter="0"/>` +
      `${first && first.frame ? `<w:pgBorders w:offsetFrom="text">${side}</w:pgBorders>` : ''}` +
      `${pageNumStart != null ? `<w:pgNumType w:start="${pageNumStart}"/>` : ''}</w:sectPr>`;
    if (final) finalSect = sect;                            // свойства последнего раздела — в конце документа
    for (let pi = 0; pi < sec.pages.length; pi++) {
      const pg = sec.pages[pi], lastPage = pi === sec.pages.length - 1;
      if (pg.flow) fitPage(pg);                          // до сборки: рисунки клеток ещё на месте
      const out = await pageXml(pg);
      if (!out.length) continue;
      const last = out[out.length - 1];
      if (!lastPage) {                                      // конец страницы: разрыв в последнем абзаце (после таблицы — отдельным)
        if (last.kind === 'p') last.xml = last.xml.replace(/<\/w:p>$/, PAGE_BREAK + '</w:p>');
        else out.push({ kind: 'p', xml: `<w:p>${PAGE_BREAK}</w:p>` });
      } else if (!final) {                                  // конец раздела: его свойства в последнем абзаце, следующий раздел — с новой страницы
        if (last.kind === 'p') last.xml = last.xml.replace('</w:pPr>', sect + '</w:pPr>');
        else out.push({ kind: 'p', xml: `<w:p><w:pPr>${sect}</w:pPr></w:p>` });
      }
      body += out.map(o => o.xml).join('');
    }
  }
  body += finalSect;

  const NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"';
  zip.file('[Content_Types].xml', `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/><Default Extension="jpeg" ContentType="image/jpeg"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>${overrides.join('')}</Types>`);
  zip.file('_rels/.rels', `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="${REL}officeDocument" Target="word/document.xml"/></Relationships>`);
  zip.folder('word').file('document.xml', `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document ${NS}><w:body>${body}</w:body></w:document>`);
  zip.folder('word').file('styles.xml', `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles ${NS}><w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Times New Roman" w:hAnsi="Times New Roman" w:cs="Times New Roman"/><w:sz w:val="22"/><w:lang w:val="en-US"/></w:rPr></w:rPrDefault><w:pPrDefault><w:pPr><w:spacing w:after="80"/></w:pPr></w:pPrDefault></w:docDefaults>` +
    `<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>` +
    `<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:pPr><w:keepNext/><w:outlineLvl w:val="0"/></w:pPr><w:rPr><w:b/><w:sz w:val="32"/></w:rPr></w:style>` +
    `<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:pPr><w:keepNext/><w:outlineLvl w:val="1"/></w:pPr><w:rPr><w:b/><w:sz w:val="26"/></w:rPr></w:style>` +
    `<w:style w:type="paragraph" w:styleId="ListParagraph"><w:name w:val="List Paragraph"/><w:basedOn w:val="Normal"/></w:style></w:styles>`);
  zip.folder('word').folder('_rels').file('document.xml.rels', `<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">${rels.join('')}</Relationships>`);
  return zip.generateAsync({ type: 'blob', mimeType: DOCX_MIME, compression: 'DEFLATE' });
}

function newJsPdf(opts) {
  requireLib(window.jspdf && window.jspdf.jsPDF, 'jsPDF');
  return new window.jspdf.jsPDF(Object.assign({ unit: 'pt', format: 'a4', compress: true }, opts || {}));
}

/* ============================================================
   Юникод-шрифт для PDF (безопасные чанки)
   ============================================================ */
const FONT_SOURCES = [
  'https://cdn.jsdelivr.net/npm/dejavu-fonts-ttf@2.37.3/ttf/DejaVuSans.ttf',
  'https://cdn.jsdelivr.net/gh/googlefonts/roboto-2@main/src/hinted/Roboto-Regular.ttf',
  'https://cdn.jsdelivr.net/npm/pdfmake@0.2.10/build/fonts/Roboto/Roboto-Regular.ttf'
];
let unicodeFontPromise = null;
const DEFAULT_MEASURE_FAMILY = 'Arial, Helvetica, sans-serif';
/* макет распознанной страницы набирается этим шрифтом (документы набраны им же: он уже Arial, и в узких клетках
   ведомости текст не переносится) — им же измеряются переносы строк */
const LAYOUT_FAMILY = '"Times New Roman", "Liberation Serif", "Nimbus Roman", serif';
let measureFamily = DEFAULT_MEASURE_FAMILY;

function getUnicodeFont() {
  if (unicodeFontPromise) return unicodeFontPromise;
  unicodeFontPromise = (async () => {
    const emb = getEmbeddedFontBase64();                // встроенный шрифт первый: без сети, метрики всегда одни и те же
    if (emb) {
      try {
        const ff = new FontFace('UniverterMeasure', getEmbeddedFontBytes().slice().buffer);
        await ff.load();
        document.fonts.add(ff);
        measureFamily = "'UniverterMeasure', " + DEFAULT_MEASURE_FAMILY;
      } catch (e) { console.warn('Встроенный шрифт для измерений не подключён:', e); }
      return { name: 'UniverterUnicode', file: 'univerter-unicode.ttf', base64: emb };
    }
    // Встроенного шрифта нет (такое не должно случаться — аварийный путь по сети)
    for (const url of FONT_SOURCES) {
      try {
        const res = await withTimeout(fetch(url, { mode: 'cors' }), 8000, 'шрифт');
        if (!res.ok) continue;
        const bytes = new Uint8Array(await withTimeout(res.arrayBuffer(), 15000, 'шрифт'));
        if (bytes.length < 20000) continue;
        let bin = '';
        const CHUNK = 0x2000; // 8192 — безопасно для стека
        for (let i = 0; i < bytes.length; i += CHUNK) {
          bin += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));
        }
        // Тот же шрифт подключаем к странице, чтобы измерять текст так же, как он будет в PDF
        try {
          const ff = new FontFace('UniverterMeasure', bytes.slice().buffer);
          await ff.load();
          document.fonts.add(ff);
          measureFamily = "'UniverterMeasure', " + DEFAULT_MEASURE_FAMILY;
        } catch (e) { console.warn('Шрифт для измерений не подключён:', e); }
        return { name: 'UniverterUnicode', file: 'univerter-unicode.ttf', base64: btoa(bin) };
      } catch (e) { console.warn('Шрифт не загружен:', url); }
    }
    console.warn('Юникод-шрифт недоступен — PDF с кириллицей будет отрисован растром.');
    unicodeFontPromise = null; // повторим попытку при следующем вызове
    return null;
  })();
  return unicodeFontPromise;
}

async function attachUnicodeFont(doc) {
  const font = await getUnicodeFont();
  if (!font) return null;
  try {
    doc.addFileToVFS(font.file, font.base64);
    doc.addFont(font.file, font.name, 'normal');
    doc.setFont(font.name, 'normal');
    return font.name;
  } catch (e) { console.warn('Не удалось подключить шрифт:', e); return null; }
}

/* ============================================================
   PDF со страницей-картинкой и НЕВИДИМЫМ текстовым слоем (поиск, выделение, копирование).
   Свой минимальный писатель: не зависит от jsPDF и от сети — шрифт (урезанный DejaVu Sans:
   латиница + кириллица) встроен в Univerter.html.
   ============================================================ */
/* PDF-WRITER:BEGIN */
function parseTtf(bytes) {
  const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const numTables = dv.getUint16(4);
  const tables = {};
  for (let i = 0; i < numTables; i++) {
    const o = 12 + i * 16;
    tables[String.fromCharCode(bytes[o], bytes[o + 1], bytes[o + 2], bytes[o + 3])] = { offset: dv.getUint32(o + 8), length: dv.getUint32(o + 12) };
  }
  const need = t => { if (!tables[t]) throw new Error('В шрифте нет таблицы ' + t); return tables[t]; };
  const head = need('head'), hhea = need('hhea'), maxp = need('maxp'), hmtx = need('hmtx'), cmap = need('cmap');
  const unitsPerEm = dv.getUint16(head.offset + 18);
  const bbox = [dv.getInt16(head.offset + 36), dv.getInt16(head.offset + 38), dv.getInt16(head.offset + 40), dv.getInt16(head.offset + 42)];
  const ascent = dv.getInt16(hhea.offset + 4), descent = dv.getInt16(hhea.offset + 6);
  const numHM = dv.getUint16(hhea.offset + 34);
  const numGlyphs = dv.getUint16(maxp.offset + 4);
  const advance = gid => dv.getUint16(hmtx.offset + Math.min(gid, numHM - 1) * 4);

  let sub = null;                                  // cmap формата 4 (BMP)
  const nSub = dv.getUint16(cmap.offset + 2);
  for (let i = 0; i < nSub; i++) {
    const rec = cmap.offset + 4 + i * 8;
    const plat = dv.getUint16(rec), enc = dv.getUint16(rec + 2), off = cmap.offset + dv.getUint32(rec + 4);
    if (dv.getUint16(off) === 4 && ((plat === 3 && enc === 1) || plat === 0)) { sub = off; break; }
  }
  if (sub === null) throw new Error('В шрифте нет cmap формата 4');
  const segX2 = dv.getUint16(sub + 6), segCount = segX2 / 2;
  const endO = sub + 14, startO = endO + segX2 + 2, deltaO = startO + segX2, rangeO = deltaO + segX2;
  const map = new Map();
  for (let s = 0; s < segCount; s++) {
    const end = dv.getUint16(endO + s * 2), start = dv.getUint16(startO + s * 2);
    const delta = dv.getInt16(deltaO + s * 2), ro = dv.getUint16(rangeO + s * 2);
    for (let c = start; c <= end && c !== 0xFFFF; c++) {
      let gid;
      if (ro === 0) gid = (c + delta) & 0xFFFF;
      else { const g = dv.getUint16(rangeO + s * 2 + ro + (c - start) * 2); gid = g === 0 ? 0 : (g + delta) & 0xFFFF; }
      if (gid) map.set(c, gid);
    }
  }
  return { unitsPerEm, ascent, descent, bbox, numGlyphs, advance, gidOf: cp => map.get(cp) || 0 };
}

async function deflateBytes(u8) {
  if (typeof CompressionStream === 'undefined') return null;
  try {
    const cs = new CompressionStream('deflate');
    const w = cs.writable.getWriter();
    w.write(u8); w.close();
    return new Uint8Array(await new Response(cs.readable).arrayBuffer());
  } catch (e) { return null; }
}

/* o: { jpeg:Uint8Array, imgW, imgH, pageW, pageH, box:{x,y,w,h} (pt, от верхнего левого угла),
        scale (pt на пиксель), lines:[{ y0, y1, words:[{ text, x0, x1 }] }] (px), fontBytes:Uint8Array }
   → { bytes:Uint8Array, layerWords, layerChars } */
async function buildSearchablePdf(o) {
  const enc = new TextEncoder();
  const num = v => String(+Number(v).toFixed(2));
  const hex4 = n => n.toString(16).padStart(4, '0');

  // ---- текстовый слой: каждое слово — отдельный невидимый фрагмент в своей позиции ----
  const font = o.fontBytes ? parseTtf(o.fontBytes) : null;
  const used = new Map();                               // gid -> unicode
  const ops = [];
  let layerWords = 0, layerChars = 0;
  if (font) {
    for (const ln of o.lines || []) {
      const hPt = (ln.y1 - ln.y0) * o.scale;
      if (hPt < 1) continue;
      const size = Math.max(1, Math.min(hPt * 0.9, 120));
      const baseline = o.pageH - (o.box.y + (ln.y1 - (ln.y1 - ln.y0) * 0.18) * o.scale);
      ln.words.forEach((wd, wi) => {
        const gids = []; let units = 0;
        for (const ch of String(wd.text).normalize('NFC')) {
          const cp = ch.codePointAt(0);
          if (cp > 0xFFFF) continue;
          const gid = font.gidOf(cp);
          if (!gid) continue;                           // символа нет в шрифте — пропускаем
          gids.push(gid); units += font.advance(gid);
          if (!used.has(gid)) used.set(gid, cp);
        }
        const targetPt = (wd.x1 - wd.x0) * o.scale;
        if (!gids.length || units <= 0 || targetPt < 0.5) return;
        const natural = units / font.unitsPerEm * size;
        const tz = Math.max(10, Math.min(targetPt / natural * 100, 800));   // растягиваем слово по его рамке
        if (wi < ln.words.length - 1) {                 // явный пробел после слова: фразы ищутся и копируются целиком
          const sp = font.gidOf(32);
          if (sp) { gids.push(sp); if (!used.has(sp)) used.set(sp, 32); }
        }
        const x = o.box.x + wd.x0 * o.scale;
        ops.push(`BT /F1 ${num(size)} Tf ${num(tz)} Tz 3 Tr 1 0 0 1 ${num(x)} ${num(baseline)} Tm <${gids.map(hex4).join('')}> Tj ET`);
        layerWords++; layerChars += gids.length;
      });
    }
  }
  const hasText = layerWords > 0;

  // ---- объекты ----
  const N = { catalog: 1, pages: 2, page: 3, img: 4, content: 5, type0: 6, cid: 7, desc: 8, tou: 9, ff: 10 };
  const total = hasText ? 10 : 5;
  const content = enc.encode(`q ${num(o.box.w)} 0 0 ${num(o.box.h)} ${num(o.box.x)} ${num(o.pageH - o.box.y - o.box.h)} cm /Im0 Do Q\n` + ops.join('\n') + '\n');

  const chunks = [], offsets = [];
  let pos = 0;
  const push = u8 => { chunks.push(u8); pos += u8.length; };
  const text = s => push(enc.encode(s));
  const obj = (n, dict) => { offsets[n] = pos; text(`${n} 0 obj\n${dict}\nendobj\n`); };
  const streamObj = (n, dict, data) => {
    offsets[n] = pos;
    text(`${n} 0 obj\n<< ${dict} /Length ${data.length} >>\nstream\n`);
    push(data); text('\nendstream\nendobj\n');
  };

  push(new Uint8Array([0x25, 0x50, 0x44, 0x46, 0x2D, 0x31, 0x2E, 0x34, 0x0A, 0x25, 0xE2, 0xE3, 0xCF, 0xD3, 0x0A]));   // %PDF-1.4 + бинарный маркер
  obj(N.catalog, `<< /Type /Catalog /Pages ${N.pages} 0 R >>`);
  obj(N.pages, `<< /Type /Pages /Kids [${N.page} 0 R] /Count 1 >>`);
  obj(N.page, `<< /Type /Page /Parent ${N.pages} 0 R /MediaBox [0 0 ${num(o.pageW)} ${num(o.pageH)}] /Resources << /XObject << /Im0 ${N.img} 0 R >>${hasText ? ` /Font << /F1 ${N.type0} 0 R >>` : ''} >> /Contents ${N.content} 0 R >>`);
  streamObj(N.img, `/Type /XObject /Subtype /Image /Width ${o.imgW} /Height ${o.imgH} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode`, o.jpeg);
  streamObj(N.content, '', content);

  if (hasText) {
    const entries = [...used.entries()].sort((a, b) => a[0] - b[0]);
    const k = 1000 / font.unitsPerEm;
    const bb = font.bbox.map(v => Math.round(v * k));
    obj(N.type0, `<< /Type /Font /Subtype /Type0 /BaseFont /UniverterSans /Encoding /Identity-H /DescendantFonts [${N.cid} 0 R] /ToUnicode ${N.tou} 0 R >>`);
    obj(N.cid, `<< /Type /Font /Subtype /CIDFontType2 /BaseFont /UniverterSans /CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> /FontDescriptor ${N.desc} 0 R /CIDToGIDMap /Identity /DW 600 /W [${entries.map(([g]) => `${g} [${Math.round(font.advance(g) * k)}]`).join(' ')}] >>`);
    obj(N.desc, `<< /Type /FontDescriptor /FontName /UniverterSans /Flags 4 /FontBBox [${bb.join(' ')}] /ItalicAngle 0 /Ascent ${Math.round(font.ascent * k)} /Descent ${Math.round(font.descent * k)} /CapHeight ${Math.round(font.ascent * k * 0.75)} /StemV 80 /FontFile2 ${N.ff} 0 R >>`);

    let cm = '/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n';
    for (let i = 0; i < entries.length; i += 100) {
      const part = entries.slice(i, i + 100);
      cm += `${part.length} beginbfchar\n${part.map(([g, u]) => `<${hex4(g)}> <${hex4(u)}>`).join('\n')}\nendbfchar\n`;
    }
    cm += 'endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n';
    streamObj(N.tou, '', enc.encode(cm));

    const packed = await deflateBytes(o.fontBytes);
    if (packed && packed.length < o.fontBytes.length) streamObj(N.ff, `/Length1 ${o.fontBytes.length} /Filter /FlateDecode`, packed);
    else streamObj(N.ff, `/Length1 ${o.fontBytes.length}`, o.fontBytes);
  }

  const xrefPos = pos;
  let xref = `xref\n0 ${total + 1}\n0000000000 65535 f \n`;
  for (let n = 1; n <= total; n++) xref += `${String(offsets[n]).padStart(10, '0')} 00000 n \n`;
  text(xref + `trailer\n<< /Size ${total + 1} /Root ${N.catalog} 0 R >>\nstartxref\n${xrefPos}\n%%EOF\n`);

  const out = new Uint8Array(pos);
  let p = 0;
  for (const c of chunks) { out.set(c, p); p += c.length; }
  return { bytes: out, layerWords, layerChars };
}
/* PDF-WRITER:END */

/* ---- встроенный шрифт (Univerter.html, <script id="univerterFont">) ---- */
let embeddedFontBytes = null;
function getEmbeddedFontBase64() {
  const el = document.getElementById('univerterFont');
  return el ? (el.textContent || '').replace(/\s+/g, '') : '';
}
function getEmbeddedFontBytes() {
  if (embeddedFontBytes) return embeddedFontBytes;
  const b64 = getEmbeddedFontBase64();
  if (!b64) return null;
  const bin = atob(b64), out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return (embeddedFontBytes = out);
}
async function getFontBytesForPdf() {
  const emb = getEmbeddedFontBytes();
  if (emb) return emb;
  const f = await getUnicodeFont();                          // запасной путь: шрифт с CDN
  if (f && f.base64) { const bin = atob(f.base64), out = new Uint8Array(bin.length); for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i); return out; }
  return null;
}

async function createSearchablePdf(canvas, ocrResult, baseName) {
  const w = canvas.width, h = canvas.height;
  if (!w || !h) throw new Error('Пустое изображение для PDF');
  const jpegBlob = await canvasToBlob(canvas, 'image/jpeg', CONFIG.jpegQuality);
  const jpeg = new Uint8Array(await jpegBlob.arrayBuffer());

  const landscape = w > h;
  const pageW = landscape ? 841.89 : 595.28, pageH = landscape ? 595.28 : 841.89;
  const margin = 34;                                          // ≈ 12 мм
  const scale = Math.min((pageW - margin * 2) / w, (pageH - margin * 2) / h);
  const box = { w: w * scale, h: h * scale };
  box.x = (pageW - box.w) / 2; box.y = (pageH - box.h) / 2;

  const lines = [];
  for (const line of (ocrResult && ocrResult.wordLines) || []) {
    const words = (Array.isArray(line) ? line : [line]).filter(x => x && x.bbox && x.text && String(x.text).trim());
    if (!words.length) continue;
    words.sort((a, b) => a.bbox.x0 - b.bbox.x0);
    lines.push({
      y0: Math.min(...words.map(x => x.bbox.y0)), y1: Math.max(...words.map(x => x.bbox.y1)),
      words: words.map(x => ({ text: String(x.text).trim(), x0: x.bbox.x0, x1: x.bbox.x1 }))
    });
  }
  const fontBytes = lines.length ? await getFontBytesForPdf() : null;
  if (lines.length && !fontBytes) throw new Error('Нет шрифта для текстового слоя');

  const res = await buildSearchablePdf({ jpeg, imgW: w, imgH: h, pageW, pageH, box, scale, lines, fontBytes });
  return { name: baseName + '.pdf', blob: new Blob([res.bytes], { type: 'application/pdf' }), textLayerLines: res.layerWords, textLayerChars: res.layerChars };
}

/* Проверка: действительно ли в готовом PDF есть извлекаемый текст (через pdf.js, если загружен) */
async function pdfTextChars(blob) {
  try {
    const pdf = await openPdfQuiet(new File([blob], 'check.pdf'));
    if (!pdf) return -1;
    try {
      const page = await pdf.getPage(1);
      const t = await extractPageText(page);
      page.cleanup();
      return t.replace(/\s/g, '').length;
    } finally { try { pdf.destroy(); } catch (e) {} }
  } catch (e) { return -1; }
}

async function createPdfWithTextLayer(source, ocrResult, baseName) {
  const canvas = (ocrResult && ocrResult.canvas) ? ocrResult.canvas : await loadImageToCanvas(source);
  const hasWords = !!(ocrResult && ocrResult.wordLines && ocrResult.wordLines.length);
  let firstError = '';
  try {
    const res = await createSearchablePdf(canvas, ocrResult, baseName);
    if (!hasWords || res.textLayerLines > 0) {
      const chars = res.textLayerLines > 0 ? await pdfTextChars(res.blob) : -1;      // -1: проверить нечем / не нужно
      if (chars !== 0) return res;
      firstError = 'текст в готовом PDF не извлекается';
      console.warn('Текстовый слой не извлекается — пробую запасной способ (jsPDF)');
    }
  } catch (e) {
    firstError = (e && e.message) || String(e);
    console.warn('Свой PDF-писатель не сработал, запасной способ (jsPDF):', firstError);
  }
  try {
    return await createPdfWithTextLayerJsPdf(source, ocrResult, baseName);
  } catch (e2) {
    throw new Error(`Не удалось создать PDF с текстовым слоем (${firstError || 'нет данных'}; запасной способ: ${(e2 && e2.message) || e2})`);
  }
}

/* Запасной способ (jsPDF): используется, только если свой писатель не сработал */
async function createPdfWithTextLayerJsPdf(source, ocrResult, baseName) {
  const canvas = (ocrResult && ocrResult.canvas) ? ocrResult.canvas : await loadImageToCanvas(source);
  const w = canvas.width, h = canvas.height;
  if (!w || !h) throw new Error('Пустое изображение для PDF');

  const landscape = w > h;
  const doc = newJsPdf({ orientation: landscape ? 'landscape' : 'portrait' });
  const pw = doc.internal.pageSize.getWidth();
  const ph = doc.internal.pageSize.getHeight();
  const margin = 12;
  const scale = Math.min((pw - margin * 2) / w, (ph - margin * 2) / h);
  const dw = w * scale, dh = h * scale;
  const ox = (pw - dw) / 2, oy = (ph - dh) / 2;

  doc.addImage(canvas.toDataURL('image/jpeg', CONFIG.jpegQuality), 'JPEG', ox, oy, dw, dh, undefined, 'FAST');

  const lines = (ocrResult && ocrResult.wordLines) || [];
  let added = 0;
  if (lines.length) {
    const fontName = await attachUnicodeFont(doc);
    for (const line of lines) {
      const words = (Array.isArray(line) ? line : [line]).filter(x => x && x.bbox && x.text);
      if (!words.length) continue;
      const text = words.map(x => x.text).join(' ').trim();
      if (!text) continue;
      if (!fontName && /[^\x20-\x7E]/.test(text)) continue;

      const x0 = Math.min(...words.map(x => x.bbox.x0));
      const x1 = Math.max(...words.map(x => x.bbox.x1));
      const y0 = Math.min(...words.map(x => x.bbox.y0));
      const y1 = Math.max(...words.map(x => x.bbox.y1));
      const fontSize = clamp((y1 - y0) * scale * 0.95, 1, 96);
      if (fontSize <= 1) continue;

      doc.setFontSize(fontSize);
      const options = { renderingMode: 'invisible', baseline: 'alphabetic' };
      try {
        const measured = doc.getTextWidth(text);
        const target = (x1 - x0) * scale;
        if (measured > 0 && text.length > 1)
          options.charSpace = clamp((target - measured) / (text.length - 1), -2, 2);
        doc.text(text, ox + x0 * scale, oy + y1 * scale, options);
        added++;
      } catch (e) {}
    }
  }
  return { name: baseName + '.pdf', blob: doc.output('blob'), textLayerLines: added };
}

/* ============================================================
   Рендер текста/таблиц в PDF
   ============================================================ */
function measureText(text, size, bold, family) {
  const c = measureText._c || (measureText._c = document.createElement('canvas'));
  const ctx = c.getContext('2d');
  // с кастомным шрифтом жирный рисуется имитацией (двойной проход), ширина почти не меняется
  const useBold = bold && (family || measureFamily === DEFAULT_MEASURE_FAMILY);
  ctx.font = `${useBold ? 'bold ' : ''}${size}px ${family || measureFamily}`;
  return ctx.measureText(String(text)).width;
}

function wrapText(text, size, maxWidth, bold, family) {
  const words = String(text).split(/\s+/).filter(Boolean);
  if (!words.length) return [''];
  const lines = [];
  let line = '';
  for (const word of words) {
    const test = line ? line + ' ' + word : word;
    if (measureText(test, size, bold, family) <= maxWidth) { line = test; continue; }
    if (line) { lines.push(line); line = ''; }
    if (measureText(word, size, bold, family) <= maxWidth) { line = word; continue; }
    // Слово шире строки: режем бинарным поиском по длине префикса. Посимвольное
    // накопление давало O(n²) вызовов measureText и вешало вкладку на длинных
    // токенах без пробелов (base64, URL).
    let rest = word;
    while (rest) {
      if (measureText(rest, size, bold, family) <= maxWidth) { line = rest; break; }
      let lo = 1, hi = rest.length;                    // наибольший влезающий префикс
      while (lo < hi) {
        const mid = (lo + hi + 1) >> 1;
        if (measureText(rest.slice(0, mid), size, bold, family) <= maxWidth) lo = mid; else hi = mid - 1;
      }
      const take = Math.max(1, lo);
      lines.push(rest.slice(0, take));
      rest = rest.slice(take);
    }
  }
  if (line) lines.push(line);
  return lines.length ? lines : [''];
}

function layoutTextPages(text, { landscape = false, fontSize = 11, margin = 40, title = '' } = {}) {
  const pw = landscape ? 841.89 : 595.28;
  const ph = landscape ? 595.28 : 841.89;
  const maxW = pw - margin * 2;
  const lineH = fontSize * 1.35;
  const pages = [];
  let ops = [], y = margin + fontSize;

  const pushPage = () => { pages.push(ops); ops = []; y = margin + fontSize; };
  const addLine = (str, size, bold) => {
    if (y > ph - margin) pushPage();
    ops.push({ type: 'text', text: str, x: margin, y, size, bold });
    y += size * 1.35;
  };

  if (title) { addLine(title, fontSize + 4, true); y += 6; }
  for (const paragraph of String(text || '').replace(/\r\n?/g, '\n').split('\n')) {
    if (!paragraph.trim()) { y += lineH * 0.6; continue; }
    for (const l of wrapText(paragraph, fontSize, maxW, false)) addLine(l, fontSize, false);
  }
  if (ops.length || !pages.length) pages.push(ops);
  return pages;
}

/* Шапка таблицы повторяется на новых страницах */
function layoutTablePages(sheets, { landscape = true, margin = 28, fontSize = 8 } = {}) {
  const pw = landscape ? 841.89 : 595.28;
  const ph = landscape ? 595.28 : 841.89;
  const maxW = pw - margin * 2;
  const pad = 3, lineH = fontSize * 1.25;
  const pages = [];

  for (const sheet of sheets) {
    const rows = sheet.rows || [];
    const cols = rows.reduce((m, r) => Math.max(m, r.length), 0);

    let ops = [], y = margin;
    let headerOps = [], headerHeight = 0;

    const pushPage = (withHeader) => {
      pages.push(ops);
      ops = [];
      y = margin;
      if (withHeader && headerOps.length) {
        for (const op of headerOps) ops.push({ ...op });
        y = margin + headerHeight;
      }
    };

    ops.push({ type: 'text', text: sheet.name, x: margin, y: y + 13, size: 13, bold: true });
    y += 22;
    if (!cols) { pushPage(false); continue; }

    // Ширины — по выборке строк: на таблице в десятки тысяч строк полный проход
    // (rows × cols вызовов measureText) подвешивал вкладку на минуты.
    const SAMPLE_LIMIT = 400;
    const step = Math.max(1, Math.ceil(rows.length / SAMPLE_LIMIT));
    const sampleRows = rows.length > SAMPLE_LIMIT ? rows.filter((_, i) => i === 0 || i % step === 0) : rows;
    const widths = [];
    for (let c = 0; c < cols; c++) {
      let w = 30;
      for (const row of sampleRows)
        w = Math.max(w, Math.min(measureText(String(row[c] ?? ''), fontSize, false) + pad * 2, 260));
      widths.push(w);
    }
    const totalW = widths.reduce((a, b) => a + b, 0);
    const k = totalW > maxW ? maxW / totalW : 1;
    let colW = widths.map(w => Math.max(24, w * k));
    const sumColW = colW.reduce((a, b) => a + b, 0);
    if (sumColW > maxW) colW = colW.map(w => w * (maxW / sumColW));   // пол 24 pt не должен выносить таблицу за поля

    if (rows.length) {
      const cellLines = [];
      let rowH = lineH + pad * 2;
      for (let c = 0; c < cols; c++) {
        const lines = wrapText(String(rows[0][c] ?? ''), fontSize, colW[c] - pad * 2, true);
        cellLines.push(lines);
        rowH = Math.max(rowH, lines.length * lineH + pad * 2);
      }
      let hx = margin, hy = margin;
      for (let c = 0; c < cols; c++) {
        headerOps.push({ type: 'rect', x: hx, y: hy, w: colW[c], h: rowH });
        cellLines[c].forEach((ln, i) => {
          headerOps.push({ type: 'text', text: ln, x: hx + pad, y: hy + pad + fontSize + i * lineH,
                           size: fontSize, bold: true });
        });
        hx += colW[c];
      }
      headerHeight = rowH;
    }

    for (let r = 0; r < rows.length; r++) {
      const cellLines = [];
      let rowH = lineH + pad * 2;
      for (let c = 0; c < cols; c++) {
        const lines = wrapText(String(rows[r][c] ?? ''), fontSize, colW[c] - pad * 2, r === 0);
        cellLines.push(lines);
        rowH = Math.max(rowH, lines.length * lineH + pad * 2);
      }
      if (y + rowH > ph - margin) {
        pushPage(r > 0);
      }
      let x = margin;
      for (let c = 0; c < cols; c++) {
        ops.push({ type: 'rect', x, y, w: colW[c], h: rowH });
        cellLines[c].forEach((ln, i) => {
          ops.push({ type: 'text', text: ln, x: x + pad, y: y + pad + fontSize + i * lineH,
                     size: fontSize, bold: r === 0 });
        });
        x += colW[c];
      }
      y += rowH;
    }
    pushPage(false);
  }
  return pages.length ? pages : [[]];
}

async function createPdfFromOps(pages, { landscape = false } = {}) {
  const doc = newJsPdf({ orientation: landscape ? 'landscape' : 'portrait' });
  const fontName = await attachUnicodeFont(doc);
  const pw = doc.internal.pageSize.getWidth();
  const ph = doc.internal.pageSize.getHeight();
  const list = pages.length ? pages : [[]];

  if (fontName) {
    list.forEach((ops, i) => {
      if (i) doc.addPage();
      for (const op of ops) {
        if (op.type === 'text') {
          doc.setFontSize(op.size); doc.text(op.text, op.x, op.y);
          if (op.bold) doc.text(op.text, op.x + 0.35, op.y); // имитация жирного
        }
        else if (op.type === 'rect') { doc.setDrawColor(170); doc.rect(op.x, op.y, op.w, op.h); }
      }
    });
  } else {
    const s = 2;
    list.forEach((ops, i) => {
      if (i) doc.addPage();
      const c = document.createElement('canvas');
      c.width = Math.round(pw * s); c.height = Math.round(ph * s);
      const ctx = c.getContext('2d');
      ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, c.width, c.height);
      ctx.scale(s, s);
      ctx.strokeStyle = '#aaaaaa'; ctx.fillStyle = '#000000'; ctx.textBaseline = 'alphabetic';
      for (const op of ops) {
        if (op.type === 'text') { ctx.font = `${op.bold ? 'bold ' : ''}${op.size}px Arial, sans-serif`; ctx.fillText(op.text, op.x, op.y); }
        else if (op.type === 'rect') ctx.strokeRect(op.x, op.y, op.w, op.h);
      }
      doc.addImage(c.toDataURL('image/jpeg', 0.9), 'JPEG', 0, 0, pw, ph, undefined, 'FAST');
      releaseCanvas(c);
    });
  }
  return doc.output('blob');
}

/* ============================================================
   Превью содержимого выбранной папки (#folderPreview).
   Панель опциональна: без элемента в HTML всё работает как раньше.
   ============================================================ */
const FP_ROW_LIMIT = 200;                     // длинные списки не заваливаем: хвост — строкой «…и ещё N»

function folderPreviewPaths(f) {
  const rel = f.webkitRelativePath || f.__relPath || '';
  const i = rel.lastIndexOf('/');
  return { rel, dir: i >= 0 ? rel.slice(0, i) : '', root: rel.split('/')[0] || '' };
}

function hideFolderPreview() {
  const el = document.getElementById('folderPreview');
  if (el) { el.hidden = true; el.textContent = ''; }
}

function showFolderPreview(files) {
  const el = document.getElementById('folderPreview');
  if (!el) return;
  const items = (files || []).map(f => ({ f, ...folderPreviewPaths(f) })).filter(it => it.rel);
  if (!items.length) { hideFolderPreview(); return; }

  // Сводка по правилам текущего режима — только по расширению, без «сниффинга» содержимого:
  // точный вердикт по каждому файлу всё равно показывает очередь ниже.
  const rules = getCurrentRules();
  const buckets = { convert: 0, copy: 0, keep: 0, ignored: 0, unknown: 0 };
  let totalSize = 0;
  for (const it of items) {
    totalSize += it.f.size || 0;
    const ext = detectFileType(it.f);
    if (!ext) buckets.unknown++;
    else if (rules.convert.includes(ext)) buckets.convert++;
    else if (rules.copy.includes(ext)) buckets.copy++;
    else if (rules.keepAsIs && rules.keepAsIs.includes(ext)) buckets.keep++;
    else buckets.ignored++;
  }

  const groups = new Map();
  for (const it of items) {
    if (!groups.has(it.dir)) groups.set(it.dir, []);
    groups.get(it.dir).push(it);
  }

  el.textContent = '';                          // только DOM-API: имена файлов — недоверенные данные
  const roots = [...new Set(items.map(it => it.root))];
  const h = document.createElement('h4');
  h.textContent = (roots.length === 1 ? `Содержимое папки «${roots[0]}»` : `Содержимое папок (${roots.length})`) +
    ` — файлов: ${items.length}, ${formatBytes(totalSize)}`;
  el.appendChild(h);

  const summary = [`в конвертацию: ${buckets.convert}`, `копирование: ${buckets.copy}`];
  if (buckets.keep) summary.push(`без изменений: ${buckets.keep}`);
  if (buckets.ignored) summary.push(`не подходит: ${buckets.ignored}`);
  if (buckets.unknown) summary.push(`расширение проверится по содержимому: ${buckets.unknown}`);
  const s = document.createElement('div');
  s.className = 'fp-summary';
  s.textContent = summary.join(' · ');
  el.appendChild(s);

  let shown = 0, extra = 0;
  for (const dir of [...groups.keys()].sort()) {
    const g = document.createElement('div');
    const gt = document.createElement('div');
    gt.className = 'fp-group-title';
    gt.textContent = dir || 'в корне папки';
    g.appendChild(gt);
    for (const it of groups.get(dir)) {
      if (shown >= FP_ROW_LIMIT) { extra++; continue; }
      const row = document.createElement('div');
      row.className = 'fp-file';
      const name = document.createElement('span');
      name.textContent = it.rel;
      const size = document.createElement('span');
      size.className = 'fp-size';
      size.textContent = formatBytes(it.f.size || 0);
      row.append(name, size);
      g.appendChild(row);
      shown++;
    }
    el.appendChild(g);
  }
  if (extra) {
    const more = document.createElement('div');
    more.className = 'fp-more';
    more.textContent = `… и ещё ${extra} — полный список в очереди ниже`;
    el.appendChild(more);
  }
  el.hidden = false;
}

/* ============================================================
   Чтение папок / URL
   ============================================================ */
function readEntry(entry, files) {
  return new Promise((resolve) => {
    if (!entry) return resolve();
    if (entry.isFile) {
      entry.file(f => {
        // Брошенные мышью файлы теряют webkitRelativePath — сохраняем путь из entry.fullPath
        const p = (entry.fullPath || '').replace(/^\//, '');
        if (p.includes('/')) f.__relPath = p;
        files.push(f); resolve();
      }, err => { console.warn('Не удалось прочитать файл', entry.fullPath, err); resolve(); });
      return;
    }
    if (!entry.isDirectory) return resolve();
    const reader = entry.createReader();
    const collected = [];
    const readBatch = () => {
      reader.readEntries(async (batch) => {
        if (!batch.length) {
          for (const child of collected) await readEntry(child, files);
          return resolve();
        }
        collected.push(...batch);
        readBatch();
      }, err => { console.warn('Ошибка чтения папки', entry.fullPath, err); resolve(); });
    };
    readBatch();
  });
}

async function promptUrl() {
  if (isProcessing) { alert('Идёт обработка — дождитесь окончания'); return; }
  const url = prompt('URL файла (сервер должен разрешать CORS):');
  if (!url) return;
  try {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const blob = await res.blob();
    const cd = res.headers.get('content-disposition') || '';
    const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
    let name = m ? decodeURIComponent(m[1]) : '';
    if (!name) {
      try { name = decodeURIComponent(new URL(url, location.href).pathname.split('/').pop() || ''); } catch (e) { name = ''; }
    }
    if (!name) name = 'download';
    if (!getExtension(name)) {
      const ext = getExtensionFromMime(res.headers.get('content-type') || blob.type);
      if (ext) name += '.' + ext;
    }
    const file = new File([blob], sanitizeFileName(name), { type: blob.type });
    await handleFiles(allFiles.concat([file]));
  } catch (err) {
    alert('Не удалось загрузить файл: ' + err.message + '\nВозможно, сервер запрещает CORS.');
  }
}

function clearAll() {
  if (isProcessing) { alert('Сначала остановите обработку'); return; }
  for (const item of filesToProcess) {
    try { item.pdfInfo?.pdf?.destroy(); } catch (e) {}
    item.pdfInfo = null; item.result = null; item.originalBlob = null;
  }
  allFiles = []; filesToProcess = []; convertedFiles = [];
  fileList.innerHTML = '';
  hideFolderPreview();
  selectedRows.clear(); selectionAnchor = null;
  fileInput.value = ''; folderInput.value = '';
  overallProgress.classList.remove('active');
  progressBarFill.style.width = '0%';
  refreshQueueButtons();
  convertBtn.disabled = true;
}

/* ============================================================
   Инициализация UI
   ============================================================ */
function selectMode(radio) {
  modeOptions.forEach(o => o.classList.toggle('active', o.querySelector('input').checked));
  const label = (formatRules[radio.value] && formatRules[radio.value].label) || radio.value;
  currentModeEl.innerHTML = `Выбран режим: <strong>${escapeHtml(label)}</strong>`;
  currentModeEl.classList.remove('flash'); void currentModeEl.offsetWidth; currentModeEl.classList.add('flash'); // мгновенная подсветка смены
  if (allFiles.length) rebuildFileList();
  const fp = document.getElementById('folderPreview');
  if (fp && !fp.hidden) showFolderPreview(allFiles);         // сводка превью обязана считать по новому режиму
}

/* change — для клавиатуры; click — для мыши */
let prevModeRadio = document.querySelector('input[name="targetFormat"]:checked');
document.querySelectorAll('input[name="targetFormat"]').forEach(radio => {
  radio.addEventListener('change', () => {
    if (isProcessing) { if (prevModeRadio) prevModeRadio.checked = true; return; }
    if (convertedFiles.length && !confirm('Смена режима сбросит готовые результаты. Продолжить?')) {
      if (prevModeRadio) prevModeRadio.checked = true;
      return;
    }
    prevModeRadio = radio;
    selectMode(radio);
  });
});

/* Имена пересчитываются сразу при смене галочки «Умное переименование» или шаблона */
function refreshNames() {
  if (!allFiles.length || isProcessing) return true;
  if (convertedFiles.length && !confirm('Изменение имён сбросит готовые результаты. Продолжить?')) return false;
  rebuildFileList();
  return true;
}
renameFilesCheckbox.addEventListener('change', () => {
  if (!refreshNames()) renameFilesCheckbox.checked = !renameFilesCheckbox.checked;
});
templateInput.addEventListener('change', () => { refreshNames(); });

$('pickFileBtn').addEventListener('click', () => { if (isProcessing) { alert('Идёт обработка — дождитесь окончания'); return; } fileInput.click(); });
$('pickFolderBtn').addEventListener('click', async () => {
  if (isProcessing) { alert('Идёт обработка — дождитесь окончания'); return; }
  if (window.univerterFolder) {          // Electron: нативный диалог через main — webkitdirectory там ненадёжен
    const picked = await window.univerterFolder.pick();
    if (!picked) {
      showNotice('Не удалось открыть диалог выбора папки. Подробности — в %APPDATA%\\Univerter\\engine.log', 'warn');
      return;
    }
    if (picked.canceled) {
      showNotice('Диалог выбора папки закрылся без выбора. Если окно диалога не появлялось — оно могло ' +
        'скрыться за полноэкранной игрой или другим приложением: переключитесь в окно Univerter (Alt+Tab), ' +
        'сверните мешающее окно и попробуйте ещё раз.', 'warn');
      return;
    }
    if (!picked.files.length) return;
    const files = [], failed = [];
    for (let i = 0; i < picked.files.length; i++) {
      const bytes = await window.univerterFolder.read(i);
      if (!bytes) { failed.push(picked.files[i].name); continue; }   // ошибки чтения не глотаем молча
      const meta = picked.files[i];
      const f = new File([bytes], meta.name, { lastModified: meta.mtimeMs || 0 });
      f.__relPath = meta.relPath;
      files.push(f);
    }
    if (files.length) await handleFiles(allFiles.concat(files), 'folder');
    const notes = [];
    if (failed.length) notes.push(`не удалось прочитать (пропущены): ${failed.length}`);
    if (picked.skippedBig) notes.push(`файлов больше 300 МБ пропущено: ${picked.skippedBig}`);
    if (picked.truncated) notes.push(`добавлены первые ${picked.files.length} — папка слишком велика`);
    if (notes.length) alert(`Добавлено файлов: ${files.length}. ${notes.join('; ')}.`);
    return;
  }
  folderInput.click();                   // браузер: webkitdirectory работает как обычно
});
$('urlBtn').addEventListener('click', promptUrl);
$('clearBtn').addEventListener('click', clearAll);
skipSelectedBtn.addEventListener('click', () => setSkippedSelected(true));
restoreSelectedBtn.addEventListener('click', () => setSkippedSelected(false));
$('zipBtn').addEventListener('click', () => downloadZip());
$('separateBtn').addEventListener('click', () => downloadAllSeparate());
$('saveBtn').addEventListener('click', () => saveAll());
convertBtn.addEventListener('click', () => startConversion());
stopBtn.addEventListener('click', () => stopConversion());

/* Файловые input'ы добавляют, а не заменяют список */
fileInput.addEventListener('change', async (e) => {
  const list = Array.from(e.target.files || []);
  e.target.value = '';
  if (!list.length) return;
  await handleFiles(allFiles.concat(list));
});
folderInput.addEventListener('change', async (e) => {
  const list = Array.from(e.target.files || []);
  e.target.value = '';
  if (!list.length) return;
  await handleFiles(allFiles.concat(list), 'folder');
});

dropZone.addEventListener('dragover', (e) => { e.preventDefault(); dropZone.classList.add('dragover'); });
dropZone.addEventListener('dragleave', () => dropZone.classList.remove('dragover'));
dropZone.addEventListener('drop', async (e) => {
  e.preventDefault();
  dropZone.classList.remove('dragover');
  if (isProcessing) { alert('Идёт обработка'); return; }
  const files = [];
  const items = e.dataTransfer.items;
  let folderDrop = false;
  if (items && items.length && items[0].webkitGetAsEntry) {
    const entries = [];
    for (const item of items) { const entry = item.webkitGetAsEntry(); if (entry) entries.push(entry); }
    folderDrop = entries.some(en => en.isDirectory);
    for (const entry of entries) await readEntry(entry, files);
  } else {
    for (const f of e.dataTransfer.files) files.push(f);
  }
  if (files.length) {
    await handleFiles(allFiles.concat(files), folderDrop ? 'folder' : undefined);
  } else if (items && items.length) {
    alert('Не удалось прочитать перетащенные файлы.\n' +
          'В Firefox папки не поддерживаются — используйте кнопку «Добавить папку».');
  }
});

window.addEventListener('beforeunload', (e) => {
  if (isProcessing) { e.preventDefault(); e.returnValue = ''; }
});

/* ============================================================
   Индикатор загрузки CDN-библиотек.
   Безопасно работает, если #libStatus в HTML отсутствует.
   ============================================================ */
(function watchLibs() {
  const el = document.getElementById('libStatus');
  if (!el) return;

  const required = {
    pdfjsLib: 'pdf.js',
    JSZip: 'JSZip',
    jspdf: 'jsPDF',
    mammoth: 'mammoth',
    TurndownService: 'Turndown',
    XLSX: 'SheetJS'
  };
  const started = Date.now();

  function tick() {
    const missing = Object.keys(required).filter(k => !window[k]);
    if (!missing.length) {
      el.style.color = 'var(--ok)';
      el.textContent = '✓ Все библиотеки загружены';
      return;
    }
    el.style.color = 'var(--warn)';
    el.textContent =
      `⏳ Загрузка библиотек (${missing.length}): ` +
      missing.map(k => required[k]).join(', ');
    if (Date.now() - started > 60000) {
      el.style.color = 'var(--err)';
      el.textContent = '❌ Часть библиотек не загрузилась. Проверьте интернет / VPN / блокировщик и перезагрузите страницу.';
      return;
    }
    setTimeout(tick, 300);
  }
  tick();
})();