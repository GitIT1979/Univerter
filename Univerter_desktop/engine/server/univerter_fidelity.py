#!/usr/bin/env python3
"""
univerter_fidelity.py — DOCX <-> PDF с максимальным сохранением оформления.

  DOCX -> PDF : LibreOffice (headless) — настоящий движок вёрстки: шрифты,
                цвета, таблицы, колонтитулы, размеры, разрывы страниц.
  PDF  -> DOCX: pdf2docx — восстанавливает абзацы, таблицы, картинки, цвета и
                шрифты по координатам из PDF.

Установка:
  1) LibreOffice  (https://www.libreoffice.org) — команда soffice должна быть в PATH
                  (Windows: C:\\Program Files\\LibreOffice\\program\\soffice.exe — путь можно
                  передать через --soffice)
  2) pip install pdf2docx

Примеры:
  python univerter_fidelity.py report.docx              # -> report.pdf рядом
  python univerter_fidelity.py scans_folder/ --out out/ # все .docx/.pdf из папки
  python univerter_fidelity.py a.pdf b.docx --out out/

Важно для точности DOCX -> PDF: на машине должны быть те же шрифты, что в документе
(или метрически совместимые: Carlito = Calibri, Liberation = Arial/Times New Roman).
Скрипт проверяет шрифты и предупреждает о подменах — именно они ломают раскладку.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

# Метрически совместимые замены: раскладка сохраняется, если установлены они
COMPATIBLE = {
    'calibri': 'Carlito', 'cambria': 'Caladea',
    'arial': 'Liberation Sans', 'times new roman': 'Liberation Serif',
    'courier new': 'Liberation Mono', 'helvetica': 'Liberation Sans',
}


def find_soffice(custom=None):
    if custom:
        return custom
    for name in ('soffice', 'libreoffice'):
        p = shutil.which(name)
        if p:
            return p
    for p in (r'C:\Program Files\LibreOffice\program\soffice.exe',
              r'C:\Program Files (x86)\LibreOffice\program\soffice.exe',
              '/Applications/LibreOffice.app/Contents/MacOS/soffice'):
        if os.path.exists(p):
            return p
    return None


# ---------------------------------------------------------------- шрифты
def docx_fonts(path):
    """Шрифты, реально используемые в DOCX (rFonts в стилях и тексте + шрифты темы)."""
    names, theme_used = set(), False
    try:
        with zipfile.ZipFile(path) as z:
            theme_fonts = set()
            for part in z.namelist():
                if not part.endswith('.xml'):
                    continue
                if part.startswith('word/theme/'):
                    xml = z.read(part).decode('utf-8', 'ignore')
                    for m in re.finditer(r'<a:(?:major|minor)Font>\s*<a:latin typeface="([^"]*)"', xml):
                        theme_fonts.add(m.group(1))
                elif part.startswith('word/') and 'fontTable' not in part:
                    xml = z.read(part).decode('utf-8', 'ignore')
                    for tag in re.findall(r'<w:rFonts\b[^>]*>', xml):
                        names.update(re.findall(r'w:(?:ascii|hAnsi|cs|eastAsia)="([^"]+)"', tag))
                        if re.search(r'w:(?:ascii|hAnsi|cs|eastAsia)Theme=', tag):
                            theme_used = True
            if theme_used:
                names |= theme_fonts
    except Exception as e:
        print(f'   ! не удалось прочитать шрифты: {e}')
    skip = {'symbol', 'wingdings', 'wingdings 2', 'wingdings 3', 'webdings'}
    return {n for n in names if n and n.lower() not in skip and not n.startswith('+')}


def installed_fonts():
    """Возвращает множество установленных семейств шрифтов (нижний регистр) или None, если проверить нельзя."""
    # 1) Linux / macOS: fc-list
    fc = shutil.which('fc-list')
    if fc:
        try:
            out = subprocess.run([fc, ':', 'family'], capture_output=True, text=True, timeout=30).stdout
            fams = set()
            for line in out.splitlines():
                for f in line.split(','):
                    name = f.strip().lower()
                    if name:
                        fams.add(name)
            if fams:
                return fams
        except Exception:
            pass

    # 2) Windows: PowerShell + реестр
    if os.name == 'nt':
        try:
            ps = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "      # иначе 5.1 отдаёт OEM-кодировку и кириллические имена шрифтов искажаются
                "Get-ItemProperty 'HKLM:\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Fonts' | "
                "Select-Object -ExpandProperty PSObject.Properties | "
                "Where-Object { $_.Name -notmatch '^(PS|Length|Count)' } | "
                "ForEach-Object { $_.Name -replace '\\s*\\(TrueType\\)$','' -replace '\\s*\\(OpenType\\)$','' }"
            )
            out = subprocess.run(
                ['powershell', '-NoProfile', '-NonInteractive', '-Command', ps],
                capture_output=True, text=True, timeout=30, encoding='utf-8', errors='replace'
            )
            fams = set()
            for line in out.stdout.splitlines():
                name = line.strip().lower()
                if name and not name.startswith('ps'):
                    fams.add(name)
            if fams:
                return fams
        except Exception:
            pass

    return None


def check_fonts(path, log=print):
    used = docx_fonts(path)
    have = installed_fonts()
    if have is None:
        if os.name == 'nt':
            log('   (проверка шрифтов пропущена: не удалось получить список через PowerShell)')
        else:
            log('   (проверка шрифтов пропущена: нет fc-list)')
        return
    missing = sorted(f for f in used if f.lower() not in have)
    if not missing:
        log(f'   шрифты: все {len(used)} установлены')
        return
    compat = [f for f in missing if COMPATIBLE.get(f.lower(), '').lower() in have]
    lost = [f for f in missing if f not in compat]
    if compat:
        log('   шрифты: подменяются метрически совместимыми (раскладка сохраняется, глифы чуть другие): '
              + ', '.join(f'{f}→{COMPATIBLE[f.lower()]}' for f in compat))
    if lost:
        log('   ⚠ нет шрифтов, раскладка может измениться:')
        for f in lost:
            sub = COMPATIBLE.get(f.lower())
            log(f'       - {f}' + (f' (установите {sub})' if sub else ' (установите этот шрифт)'))


# ---------------------------------------------------------------- DOCX -> PDF
def docx_to_pdf(src, out_dir, soffice, timeout, log=print, quality='high'):
    """quality: 'high' (без сжатия картинок) или 'fast' (меньший размер, быстрее)."""
    check_fonts(src, log)
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='univerter_lo_') as profile:
        base = [soffice, f'-env:UserInstallation={Path(profile).as_uri()}',
                '--headless', '--norestore']
        if quality == 'fast':
            # Быстрее и меньше: умеренное сжатие картинок
            opts = ('pdf:writer_pdf_Export:{"ReduceImageResolution":{"type":"boolean","value":"true"},'
                    '"MaxImageResolution":{"type":"long","value":"150"},'
                    '"UseLosslessCompression":{"type":"boolean","value":"false"},'
                    '"Quality":{"type":"long","value":"80"},'
                    '"UseTaggedPDF":{"type":"boolean","value":"false"}}')
            log('   режим: fast (сжатие изображений, меньше размер)')
        else:
            opts = ('pdf:writer_pdf_Export:{"ReduceImageResolution":{"type":"boolean","value":"false"},'
                    '"UseLosslessCompression":{"type":"boolean","value":"true"},'
                    '"UseTaggedPDF":{"type":"boolean","value":"true"}}')
        last = None
        for fmt in (opts, 'pdf'):
            cmd = base + ['--convert-to', fmt, '--outdir', str(out_dir), str(src)]
            try:
                last = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                                      encoding='utf-8', errors='replace')   # иначе декод вывода soffice в cp1251 может уронить успешную конвертацию
            except subprocess.TimeoutExpired:
                raise RuntimeError(
                    f'LibreOffice не ответил за {timeout} с. '
                    f'Возможные причины: файл слишком большой, LibreOffice завис, '
                    f'не хватает памяти или путь к soffice неверный ({soffice}).'
                )
            result = out_dir / (src.stem + '.pdf')
            if result.exists() and result.stat().st_size > 0:
                return result
        err = (last.stderr or last.stdout or '').strip()[:400] if last else ''
        raise RuntimeError(
            'LibreOffice не создал PDF. '
            + (err if err else 'Пустой вывод.')
            + f' Проверьте, что LibreOffice установлен и доступен по пути: {soffice}. '
            'На Windows можно указать путь явно: --soffice "C:\\Program Files\\LibreOffice\\program\\soffice.exe"'
        )


# ---------------------------------------------------------------- PDF -> DOCX
def pdf_has_text(path):
    """True, если в PDF есть текстовый слой (иначе это скан)."""
    try:
        import fitz  # PyMuPDF ставится вместе с pdf2docx
        with fitz.open(path) as doc:
            sample = min(len(doc), 5)
            chars = sum(len(doc[i].get_text().strip()) for i in range(sample))
            return chars > 30
    except Exception:
        return True  # не смогли проверить — не блокируем


def pdf_to_docx(src, out_dir, log=print, fast=False):
    """fast=True — меньше анализа таблиц и картинок, быстрее на больших PDF."""
    try:
        from pdf2docx import Converter
    except ImportError:
        raise RuntimeError('не установлен pdf2docx: pip install pdf2docx')
    if not pdf_has_text(src):
        log('   ⚠ в PDF нет текстового слоя (скан). pdf2docx вставит страницы как картинки;')
        log('     для редактируемого текста сначала распознайте PDF.')
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / (src.stem + '.docx')
    cv = Converter(str(src))
    kwargs = {}
    if fast:
        # Ускорение: отключаем тяжёлый разбор сложных таблиц (pdf2docx сам предупреждает,
        # что при этом может пострадать раскладка). Многопроцессный режим и ключ
        # image_quality здесь не годятся: в pdf2docx 0.5.x нет такого параметра, а
        # multi_processing поднимает cpu_count() процессов и пишет pages-*.json
        # в текущий каталог — для локального сервиса это лишние риски.
        kwargs.update({'parse_stream_table': False})
        log('   режим: fast (упрощённый разбор таблиц)')
    try:
        cv.convert(str(dst), start=0, end=None, **kwargs)
    finally:
        cv.close()
    if not dst.exists() or dst.stat().st_size == 0:
        raise RuntimeError('pdf2docx не создал DOCX')
    return dst


# ---------------------------------------------------------------- выбор лучшего варианта PDF -> DOCX
# Движок (pdf2docx) и браузерный макет дают два DOCX одного файла. Побеждает тот, что прошёл обязательные
# проверки «содержание на месте», — сравнением с самим PDF. Вариант, проваливший хоть одну, проигрывает;
# провалили оба — сохраняются оба с перечнем недостатков.
PICK_MIN_TOKENS = 20           # слов текстового слоя меньше — проверять текст не по чему
PICK_TEXT_COVERAGE = 0.98      # доля слов PDF, которые должны найтись в DOCX (повторяющийся колонтитул — один раз)
PICK_TABLE_CELLS = 0.95        # доля непустых клеток расчерченных таблиц PDF, лежащих каждая в одной клетке DOCX
PICK_WORD_ORDER = 0.60         # доля соседних слов строки PDF, оставшихся соседями в DOCX (ниже — строки перепутаны)
PICK_MIN_PAIRS = 20            # пар соседних слов меньше — порядок не проверяется
PICK_MIN_IMAGE = 0.005         # рисунки меньше этой доли страницы не проверяются
PICK_IMAGE_SCALE = 0.5         # рисунок в DOCX может быть меньше оригинала (колонка уже фото), но не более чем вдвое
PICK_IMAGE_SHAPE = 1.12        # во столько раз может отличаться соотношение сторон: срезанное до полосы фото — другое
PICK_PARAGRAPH_BREAKS = 0.10   # допустимая доля абзацев, оборванных на середине предложения («строка = абзац»)
PICK_TABLE_SECONDS = 8.0       # времени на поиск расчерченных таблиц: в толстом файле они остаются непроверенными
PICK_DEFAULT = 0               # оба варианта прошли проверку: побеждает первый (движок сохраняет оформление)

_PICK_TOKEN = re.compile(r'\w+(?:-\w+)*')
_PICK_W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
_PICK_MARK = re.compile(r'^\s*(?:\(?\d{1,3}[).]|[-–—•])\s*')   # маркер списка: следующая строка — не продолжение абзаца


def _pick_tokens(text):
    """Слова текста: строчными, «ё» → «е», мягкий перенос — как дефис."""
    return _PICK_TOKEN.findall(str(text or '').lower().replace('ё', 'е').replace('\xad', '-'))


def pdf_facts(data):
    """Что должно остаться в документе: слова текстового слоя (повторяющийся колонтитул — один раз), пары соседних
    слов (по ним узнаётся склейка), клетки расчерченных таблиц, размеры рисунков (в долях страницы; скан всей
    страницей — страница, а не рисунок), страницы-сканы. Рамки даны на показанной странице (с её поворотом);
    side — номера рисунков со страниц, набранных вертикально к показанному листу (лист читают повёрнутым)."""
    import time
    from collections import Counter
    import fitz  # PyMuPDF ставится вместе с pdf2docx
    counts, cells, images, pairs, side = Counter(), [], [], set(), set()
    page_area, scans, started = 0.0, 0, time.time()
    running = {}
    with fitz.open(stream=data, filetype='pdf') as doc:
        for pno, page in enumerate(doc):
            pw, ph = page.rect.width, page.rect.height          # страница как её показывают (с её поворотом)
            shown = fitz.Rect(0, 0, pw, ph)
            page_area = pw * ph
            words = page.get_text('words')
            if sum(len(w[4].strip()) for w in words) < 30:
                scans += 1
            blocks = {}
            for w in words:
                ts = _pick_tokens(w[4])
                counts.update(ts)
                blocks.setdefault((pno, w[5], w[6]), []).extend(ts)     # строка текстового слоя
            for ts in blocks.values():                      # соседние слова одной строки: по ним узнаются
                pairs.update(zip(ts, ts[1:]))                # и склейка, и перепутанный порядок строк
            if time.time() - started < PICK_TABLE_SECONDS:
                try:
                    for t in page.find_tables().tables:
                        cells.extend(ts for ts in (_pick_tokens(c) for r in t.extract() for c in r if c) if ts)
                except Exception:
                    pass
            ways = Counter()                                 # как лёг текст на показанном листе: строками или стоймя
            for block in page.get_text('dict')['blocks']:
                for line in block.get('lines', []):
                    text = ''.join(span['text'] for span in line['spans']).strip()
                    if text:
                        # направление строки дано до поворота страницы: повернутый на 90° лист меняет его на поперечное
                        ways['v' if (abs(line['dir'][1]) > abs(line['dir'][0])) != (page.rotation in (90, 270)) else 'h'] += len(text)
                        r = fitz.Rect(line['bbox']) * page.rotation_matrix
                        top, bottom = min(r.y0, r.y1), max(r.y0, r.y1)
                        if top < 0.15 * ph or bottom > 0.85 * ph:
                            key = ' '.join(_pick_tokens(text))
                            if key:
                                running.setdefault(key, [set(), _pick_tokens(text)])[0].add(pno)
            first = len(images)
            for info in page.get_image_info():               # рамки картинок даны до поворота страницы
                r = fitz.Rect(info['bbox']) * page.rotation_matrix
                box = fitz.Rect(min(r.x0, r.x1), min(r.y0, r.y1), max(r.x0, r.x1), max(r.y0, r.y1)) & shown
                if PICK_MIN_IMAGE * page_area <= box.width * box.height < 0.5 * page_area:
                    images.append((box.width, box.height, pw, ph))    # рисунок и его страница, в пунктах
            if ways['v'] > ways['h']:
                side.update(range(first, len(images)))
    for pages, ts in running.values():                  # колонтитул напечатан на каждой странице, в DOCX записан один раз
        if len(pages) > 1:
            counts.subtract(ts * (len(pages) - 1))
    return {'tokens': +counts, 'pairs': pairs, 'adjacent': {a + b for a, b in pairs}, 'cells': cells, 'images': images,
            'scans': scans, 'side': side}


def _docx_facts(data):
    """Абзацы DOCX (вне таблиц; текст в рамках — тоже абзацы), клетки таблиц, колонтитулы, размеры рисунков
    и страницы (в пунктах)."""
    import io
    import xml.etree.ElementTree as ET
    paras, cells, running = [], [], []
    z = zipfile.ZipFile(io.BytesIO(data))

    def text_of(p):
        out = ''
        for el in p:
            tag = el.tag.rsplit('}', 1)[-1]
            if tag == 'r':
                out += ''.join(t.text or '' for t in el.findall(_PICK_W + 't'))
            elif tag in ('hyperlink', 'ins', 'smartTag', 'sdt', 'sdtContent'):
                out += text_of(el)
        return out

    def walk(node, in_cell):
        for el in node:
            tag = el.tag.rsplit('}', 1)[-1]
            if tag == 'tbl':
                for tr in el.findall(_PICK_W + 'tr'):
                    for tc in tr.findall(_PICK_W + 'tc'):
                        cells.append(_pick_tokens(' '.join(text_of(p) for p in tc.findall(_PICK_W + 'p'))))
                        walk(tc, True)
            elif tag == 'p':
                if in_cell:
                    continue
                t = text_of(el).strip()
                if t:
                    paras.append(t)
                for box in el.iter(_PICK_W + 'txbxContent'):    # текст в рамке внутри абзаца — свои абзацы
                    walk(box, False)
            elif tag == 'AlternateContent':
                for choice in el:                               # запасная VML-запись той же рамки не считается дважды
                    if choice.tag.rsplit('}', 1)[-1] == 'Choice':
                        walk(choice, in_cell)
            elif tag in ('sdt', 'sdtContent', 'txbxContent'):
                walk(el, in_cell)

    walk(ET.fromstring(z.read('word/document.xml')).find(_PICK_W + 'body'), False)
    for name in z.namelist():
        if re.fullmatch(r'word/(header|footer)\d*\.xml', name):
            running.extend(text_of(p) for p in ET.fromstring(z.read(name)).iter(_PICK_W + 'p'))
    xml = z.read('word/document.xml').decode('utf-8', 'replace')
    pics = [(int(a) / 12700.0, int(b) / 12700.0) for a, b in re.findall(r'<wp:extent cx="(\d+)" cy="(\d+)"', xml)]
    size = re.search(r'<w:pgSz[^>]*\bw:w="(\d+)"[^>]*\bw:h="(\d+)"', xml) or re.search(r'<w:pgSz[^>]*\bw:h="(\d+)"[^>]*\bw:w="(\d+)"', xml)
    page_w, page_h = (int(size.group(1)) / 20.0, int(size.group(2)) / 20.0) if size else (595.3, 841.9)   # без pgSz — A4
    return paras, cells, running, pics, page_w, page_h


def _splitable(tok, vocab):
    """Слово выхода, которого нет в PDF, составлено из двух его слов вплотную («поступилиматериалы»)."""
    return any(tok[:i] in vocab and tok[i:] in vocab and len(tok[:i]) >= 3 and len(tok[i:]) >= 3 for i in range(3, len(tok) - 2))


def check_docx(data, facts, reads_scans=True):
    """Обязательные проверки «содержание на месте»: перечень неудач (пустой — вариант годится).
    Вариант, который не читает сканы (reads_scans=False), оставил страницы без текстового слоя картинками."""
    from collections import Counter
    from math import log
    paras, cells, running, pics, page_w, page_h = _docx_facts(data)
    out = Counter()
    for t in paras + running:
        out.update(_pick_tokens(t))
    for c in cells:
        out.update(c)
    failed = []
    src = facts['tokens']
    total = sum(src.values())
    if total >= PICK_MIN_TOKENS:
        vocab = set(src)
        found = sum(min(n, out.get(k, 0)) for k, n in src.items())
        if found < PICK_TEXT_COVERAGE * total:
            failed.append(f'потеряно {round(100 * (total - found) / total)} % слов')
        glued = sum(1 for tok in out if tok not in vocab and len(tok) >= 5 and (tok in facts['adjacent'] or _splitable(tok, vocab)))
        lost = sum(1 for tok in out if tok not in vocab and '-' not in tok and len(tok) >= 4
                   and any(tok == s.replace('-', '') for s in vocab if '-' in s))
        if glued:
            failed.append(f'склеены слова: {glued}')
        if lost:
            failed.append(f'слов без дефиса: {lost}')
    # порядок слов: соседние слова одной строки PDF должны остаться соседями (в абзаце или в клетке);
    # повёрнутая страница, перепутанные колонки дают все слова, но не по порядку
    ref = facts['pairs']
    if len(ref) >= PICK_MIN_PAIRS:
        near = set()
        for t in paras + running:
            ts = _pick_tokens(t)
            near.update(zip(ts, ts[1:]))
        for c in cells:
            near.update(zip(c, c[1:]))
        share = len(ref & near) / len(ref)
        if share < PICK_WORD_ORDER:
            failed.append(f'перепутан порядок слов: {int(100 * share)} % соседних слов на месте')
    if len(facts['cells']) >= 3:
        ref = facts['cells']
        placed = sum(1 for c in ref if any(c == o or (len(o) > len(c) and all(t in o for t in c)) for o in cells if o))
        if placed < PICK_TABLE_CELLS * len(ref):
            failed.append(f'клетки таблицы не на месте: {len(ref) - placed} из {len(ref)}')
    # каждый рисунок PDF — своей картинкой в DOCX: то же соотношение сторон (срезанное до полосы фото — другое)
    # и не меньше половины исходного размера относительно страницы (в узкой колонке картинка уменьшается).
    # Страница документа бывает другой ориентации (повёрнутый лист): масштаб задаёт та сторона, где он меньше.
    # Страница, набранная стоймя к показанному листу, читается повёрнутой — рисунок в документе стоит либо так,
    # либо как на листе
    free = list(pics)
    missing = 0
    for n, (iw, ih, pw, ph) in enumerate(facts['images']):
        ways = [(iw, ih, pw, ph)] + ([(ih, iw, ph, pw)] if n in facts.get('side', ()) else [])

        def placed(w, h):
            for a, b, c, d in ways:                         # рисунок и его страница — в одной из ориентаций
                least = PICK_IMAGE_SCALE * min(page_w / c, page_h / d)
                if w and h and abs(log((w / h) / (a / b))) <= log(PICK_IMAGE_SHAPE) and w / a >= least and h / b >= least:
                    return True
            return False
        k = next((i for i, (w, h) in enumerate(free) if placed(w, h)), None)
        if k is None:
            missing += 1
        else:
            free.pop(k)
    if missing:
        failed.append(f'рисунки не на месте: {missing} из {len(facts["images"])}')
    if facts['scans'] and not reads_scans:
        failed.append(f'страницы-сканы остались картинками: {facts["scans"]}')

    def continues(a, b):                               # абзац оборван, а следующий его продолжает
        a, b = a.rstrip(), b.lstrip()
        return not _PICK_MARK.match(b) and (
            bool(re.search(r'[а-яёa-z]$', a) and re.match(r'[«"„(]?[а-яёa-z]', b))
            or bool(re.search(r'[—,;]$', a) and re.match(r'[«"„(]?\w', b)))
    breaks = sum(1 for a, b in zip(paras, paras[1:]) if continues(a, b))
    if len(paras) >= 8 and breaks >= 2 and breaks > PICK_PARAGRAPH_BREAKS * len(paras):
        failed.append(f'абзацы разбиты по строкам: {breaks}')
    return failed


def pick_docx(pdf_data, variants):
    """Какой из вариантов DOCX сохраняет содержание PDF. variants: [{'label', 'data', 'readsScans'}].
    Возвращает {'ok': True, 'winner': номер варианта | -1 (не прошёл ни один), 'variants': [{'label', 'failed': [...]}]}."""
    facts = pdf_facts(pdf_data)
    reports = [{'label': str(v.get('label') or 'вариант'),
                'failed': check_docx(v['data'], facts, bool(v.get('readsScans', True)))} for v in variants]
    good = [i for i, r in enumerate(reports) if not r['failed']]
    winner = good[0] if len(good) == 1 else (PICK_DEFAULT if PICK_DEFAULT in good else good[0] if good else -1)
    return {'ok': True, 'winner': winner, 'scans': facts['scans'], 'variants': reports}


# ---------------------------------------------------------------- CLI
def collect(paths):
    files = []
    for p in map(Path, paths):
        if p.is_dir():
            files += sorted(x for x in p.rglob('*') if x.suffix.lower() in ('.docx', '.pdf'))
        elif p.suffix.lower() in ('.docx', '.pdf'):
            files.append(p)
        else:
            print(f'пропуск (не docx/pdf): {p}')
    return files


def main():
    ap = argparse.ArgumentParser(description='DOCX <-> PDF с максимальным сохранением оформления')
    ap.add_argument('inputs', nargs='+', help='файлы или папки (.docx -> .pdf, .pdf -> .docx)')
    ap.add_argument('--out', help='папка результата (по умолчанию — рядом с исходным файлом)')
    ap.add_argument('--soffice', help='путь к soffice, если его нет в PATH')
    ap.add_argument('--timeout', type=int, default=180, help='таймаут LibreOffice на файл, с')
    a = ap.parse_args()

    files = collect(a.inputs)
    if not files:
        sys.exit('Нет файлов .docx/.pdf')
    soffice = None
    if any(f.suffix.lower() == '.docx' for f in files):
        soffice = find_soffice(a.soffice)
        if not soffice:
            sys.exit('LibreOffice не найден. Установите его или укажите путь через --soffice')

    ok = bad = 0
    for f in files:
        out_dir = Path(a.out) if a.out else f.parent
        print(f'→ {f}')
        try:
            if f.suffix.lower() == '.docx':
                res = docx_to_pdf(f, out_dir, soffice, a.timeout)
            else:
                res = pdf_to_docx(f, out_dir)
            print(f'   ✓ {res}')
            ok += 1
        except Exception as e:
            print(f'   ✗ {e}')
            bad += 1
    print(f'\nГотово: {ok}, ошибок: {bad}')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
