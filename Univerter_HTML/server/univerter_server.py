#!/usr/bin/env python3
"""
univerter_server.py — локальный движок для Univerter.

Запускается на вашем компьютере и даёт веб-интерфейсу Univerter доступ к
LibreOffice (DOCX -> PDF) и pdf2docx (PDF -> DOCX): максимальное сохранение
шрифтов, цветов, таблиц и расположения. Univerter сам находит сервис и
использует его автоматически; если сервис не запущен — работает браузерный режим.

Запуск (в папке с Univerter.html):
    python univerter_server.py --open

Требуется: LibreOffice и `pip install pdf2docx` (только нужные вам направления).
Безопасность: слушает только 127.0.0.1, принимает запросы только со страниц с
localhost/127.0.0.1 или из локального файла (file://); пути к файлам не принимаются,
каждый запрос обрабатывается во временной папке, которая сразу удаляется.
"""
import argparse
import base64
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:      # встроенный Python не всегда кладёт каталог скрипта в sys.path
    sys.path.insert(0, str(HERE))

try:
    import univerter_fidelity as fid
except ImportError:
    raise SystemExit('Не найден univerter_fidelity.py — он должен лежать в одной папке с univerter_server.py')

WEB = HERE.parent / 'web'          # статика лежит в ../web
STATIC = {  # отдаём только эти файлы — обход каталогов невозможен
    '/': 'Univerter.html', '/Univerter.html': 'Univerter.html',
    '/Univerter-config.js': 'Univerter-config.js',
    '/Univerter-core.js': 'Univerter-core.js', '/Univerter-convert.js': 'Univerter-convert.js',
}
MIME = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8'}
MAX_BYTES = 300 * 1024 * 1024
LOCK = threading.Lock()          # LibreOffice обрабатывает файлы по одному
CFG = {'soffice': None, 'extra_origins': [], 'timeout': 180, 'verbose': False}
VERSION = 4                     # 4: потоковая загрузка + структурная проверка DOCX/PDF
INDRA = {'conv': None, 'state': 'idle', 'error': '', 'lock': threading.Lock()}   # idle → loading → ready | error
OCR_LOCK = threading.Lock()                                                     # распознаём по одной странице
# Автоустановка недостающих pip-пакетов при старте: present → installing → installed | failed.
# UNIVERTER_NO_AUTOINSTALL=1 отключает её (тесты, офлайн-машин с предустановленными пакетами).
AUTOINSTALL_PINS = {'pdf2docx': 'pdf2docx>=0.5.13,<0.6', 'indra_ocr': 'indra-ocr>=0.1.0'}
PIP_TIMEOUT = 600
INSTALL = {'lock': threading.Lock(), 'error': '',
           **{m: ('present' if importlib.util.find_spec(m) is not None else 'missing') for m in AUTOINSTALL_PINS}}


LOCAL_HOSTS = {'127.0.0.1', 'localhost', '::1'}


def _host_allowed(host):
    return (host or '').strip('[]').lower() in LOCAL_HOSTS


def origin_ok(origin, headers=None):
    """Разрешён ли запрос со страницы с таким Origin.

    Проверяется хост целиком, а не префикс строки: иначе «http://127.0.0.1.evil.com»
    проходил проверку как локальный и получал доступ к движку с любого сайта.
    Origin: null приходит и от страницы, открытой как файл, и от песочного iframe —
    второй отсекается по Sec-Fetch-Site: cross-site, который ставит сам браузер.
    """
    if origin in CFG['extra_origins']:
        return True
    if not origin:                              # curl, скрипты, same-origin без заголовка
        return True
    if origin == 'null':
        fetch_site = ((headers.get('Sec-Fetch-Site') if headers else None) or '').lower()
        return fetch_site in ('', 'none')
    try:
        parts = urllib.parse.urlsplit(origin)
    except ValueError:
        return False
    return parts.scheme in ('http', 'https') and _host_allowed(parts.hostname)


def capabilities():
    return {
        'ok': True, 'version': VERSION,
        'soffice': bool(CFG['soffice']),                                   # DOCX -> PDF
        'pdf2docx': importlib.util.find_spec('pdf2docx') is not None,      # PDF -> DOCX
        'indra': importlib.util.find_spec('indra_ocr') is not None,        # OCR (Indra)
        'indra_state': INDRA['state'] if importlib.util.find_spec('indra_ocr') is not None else 'missing',
        'indra_error': INDRA['error'],
        'install': {m: INSTALL[m] for m in AUTOINSTALL_PINS},              # статусы автоустановки
        'install_error': INSTALL['error'],
    }


def _pip_install(spec):
    """Ставит пакет pip'ом того же интерпретатора. None — успех, иначе текст ошибки."""
    try:
        r = subprocess.run([sys.executable, '-m', 'pip', 'install', '--no-input', spec],
                           capture_output=True, text=True, timeout=PIP_TIMEOUT,
                           encoding='utf-8', errors='replace')
    except FileNotFoundError:
        return 'pip не найден в этом Python'
    except subprocess.TimeoutExpired:
        return f'pip не ответил за {PIP_TIMEOUT} с'
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or '').strip().splitlines()[-3:]
        return '; '.join(tail) or f'pip завершился с кодом {r.returncode}'
    return None


def ensure_packages():
    """Ставит недостающие пакеты, затем прогревает Indra (веса ~76 МБ качаются при первой загрузке).

    Выполняется в фоновом потоке: сервер обязан начать отвечать на /health сразу,
    не дожидаясь конца установки. Провал не роняет сервис — работает деградация
    (/convert → 500, /ocr → 503 с подсказкой), как и при отсутствии пакетов раньше.
    """
    if os.environ.get('UNIVERTER_NO_AUTOINSTALL') == '1':
        return
    with INSTALL['lock']:
        for mod, spec in AUTOINSTALL_PINS.items():
            if importlib.util.find_spec(mod) is not None:
                INSTALL[mod] = 'present'
                continue
            INSTALL[mod] = 'installing'
            print(f'[deps] Ставлю {spec} (это может занять пару минут)…', flush=True)
            err = _pip_install(spec)
            importlib.invalidate_caches()                  # pip дописал в site-packages уже после старта
            if err or importlib.util.find_spec(mod) is None:
                INSTALL[mod] = 'failed'
                msg = f'{mod}: {err or "пакет не найден даже после установки"}'
                INSTALL['error'] = f'{INSTALL["error"]}; {msg}' if INSTALL['error'] else msg   # копим все провалы, а не только последний
                print(f'[deps] ✗ {msg}', flush=True)
            else:
                INSTALL[mod] = 'installed'
                print(f'[deps] ✓ {mod} установлен', flush=True)
    if importlib.util.find_spec('indra_ocr') is not None:
        try:
            load_indra()
        except Exception as e:
            print(f'⚠ Indra не загрузилась: {e}', flush=True)


def _validate_docx(path):
    """Структурная проверка: zip + word/document.xml.

    Одного префикса «PK» мало: LibreOffice молча делает из любого мусора
    пустой PDF, и пользователь получает «✓ Готово» с пустым файлом.
    """
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
    except (zipfile.BadZipFile, OSError) as e:
        raise BadInput(f'Файл повреждён или это не DOCX ({e})')
    if 'word/document.xml' not in names:
        raise BadInput('Это не DOCX: внутри архива нет word/document.xml')


def _validate_pdf(path):
    with open(path, 'rb') as f:
        head = f.read(1024)
    if b'%PDF-' not in head:
        raise BadInput('Файл не похож на PDF')


def convert(to, src, quality='high'):
    """to='pdf' (вход DOCX) или to='docx' (вход PDF). src — путь к загруженному файлу.

    Временная папка принадлежит вызывающему: так тело запроса пишется на диск
    потоком и не держится в памяти целиком.
    """
    if to == 'pdf':
        if not CFG['soffice']:
            raise RuntimeError(
                'LibreOffice не найден на этой машине. '
                'Установите его с https://www.libreoffice.org или укажите путь: '
                'py univerter_server.py --soffice "C:\\Program Files\\LibreOffice\\program\\soffice.exe"'
            )
        _validate_docx(src)
    elif to == 'docx':
        _validate_pdf(src)
    else:
        raise RuntimeError('Неизвестное направление')

    log = []
    out = src.parent / 'out'
    with LOCK:
        if to == 'pdf':
            res = fid.docx_to_pdf(src, out, CFG['soffice'], CFG['timeout'],
                                  log=log.append, quality=quality)
        else:
            res = fid.pdf_to_docx(src, out, log=log.append, fast=(quality == 'fast'))
    return res.read_bytes(), [l.strip() for l in log if l.strip()]


# ------------------------------------------------------------------ OCR (Indra)
def load_indra():
    """Загружает модель (при первом запуске Indra скачивает ~76 МБ весов с Hugging Face)."""
    with INDRA['lock']:
        if INDRA['conv'] is not None:
            return INDRA['conv']
        INDRA['state'], INDRA['error'] = 'loading', ''
        try:
            import indra_ocr
            INDRA['conv'] = indra_ocr.load(threads=max(1, min(4, os.cpu_count() or 2)))
            _install_reread(INDRA['conv'])
            INDRA['state'] = 'ready'
        except Exception as e:                                   # нет пакета, нет сети для весов, нехватка памяти…
            INDRA['state'], INDRA['error'] = 'error', f'{type(e).__name__}: {e}'[:300]
            raise
        return INDRA['conv']


def _to_gray(img):
    import cv2
    return img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def _rot_cw(img, deg):
    import cv2
    d = int(round(deg)) % 360
    return {0: img, 90: cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE), 180: cv2.rotate(img, cv2.ROTATE_180),
            270: cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)}[d]


def _rotate_any(img, deg):
    """Поворот на произвольный угол (deg>0 — против часовой) с расширением холста."""
    import cv2
    h, w = img.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), deg, 1.0)
    cos, sin = abs(m[0, 0]), abs(m[0, 1])
    nw, nh = int(h * sin + w * cos), int(h * cos + w * sin)
    m[0, 2] += nw / 2 - w / 2
    m[1, 2] += nh / 2 - h / 2
    return cv2.warpAffine(img, m, (nw, nh), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def _page_angles(page):
    return float(getattr(page, 'rotation', 0) or 0) % 360, float(getattr(page, 'skew', 0) or 0)


def _aligned(rot, skew, base_skew):
    return min(rot, 360 - rot) < 1 and abs(skew) < max(0.7, abs(base_skew) * 0.4)


def align_and_ocr(conv, img):
    """Распознаёт страницу. Если Indra сообщает поворот/наклон, приводит картинку к прямому виду САМИ
    и распознаёт заново: так рамки строк гарантированно лежат на возвращаемом изображении, и не нужно
    угадывать, в какую сторону и в какой системе координат Indra считает угол. Возвращает
    (page, img, повернуто_по_часовой, наклон_исправлен)."""
    page = conv.ocr(_to_gray(img))
    rot, skew = _page_angles(page)
    if _aligned(rot, skew, 0):
        return page, img, 0, 0.0
    quarter = int(round(rot / 90.0)) * 90 % 360
    rot_options = [0] if quarter == 0 else ([180] if quarter == 180 else [quarter, 360 - quarter])
    skew_options = [0.0] if abs(skew) < 0.7 else [skew, -skew]
    for r in rot_options:
        for s in skew_options:
            cand = _rot_cw(img, r)
            if s:
                cand = _rotate_any(cand, s)
            pg = conv.ocr(_to_gray(cand))
            r2, s2 = _page_angles(pg)
            if _aligned(r2, s2, skew):
                return pg, cand, r, s
    return page, img, 0, 0.0                                       # подтвердить систему координат не удалось


# ---------------------------------------------------------------- перекос строк
# Распознаватель Indra читает строку в окне высотой в 4,2 её рамки и чувствителен к наклону
# базовой линии: строка, наклонённая на 1–3° (абзац «поехал» при печати, лист согнут, у фото
# есть перспектива), читается с ошибками или остаётся пустой, хотя страница в целом выровнена.
# Такие строки читаются повторно — каждая на своей полосе, повёрнутой так, чтобы базовая линия
# стала горизонтальной; повторная выдача занимает первую, когда уверенность в ней заметно выше.
REREAD_CONF = 0.97        # строки с уверенностью ниже проверяются на перекос
REREAD_MIN_ANGLE = 0.35   # градусов: меньший наклон распознаватель не замечает
REREAD_MIN_ASPECT = 3.0   # только строки шире своей высоты хотя бы во столько раз (устойчивая оценка угла)
REREAD_BATCH = 12         # полос в одном вызове детектора (стопка не выше REREAD_STACK_H: на низкой стопке рамки точнее)
REREAD_STACK_H = 1700     # пикселей


def _line_angle(gray, box):
    """Угол (градусы, против часовой стрелки), который выравнивает базовую линию строки: поворот,
    при котором максимум строкового профиля чернила в полосе строки выше всего (на базовой линии
    чернила больше всего)."""
    import cv2
    import numpy as np
    x0, y0, x1, y1 = [float(v) for v in box[:4]]
    h, cy = y1 - y0, (y0 + y1) / 2
    H, W = gray.shape
    band = gray[int(max(0, cy - h)):int(min(H, cy + h)), int(max(0, x0)):int(min(W, x1))]
    if band.size < 16:
        return 0.0
    ink = (band < np.percentile(band, 50) * 0.75).astype(np.float32)
    hh, ww = ink.shape
    c = (ww / 2, hh / 2)

    def score(a):
        r = cv2.warpAffine(ink, cv2.getRotationMatrix2D(c, a, 1.0), (ww, hh), flags=cv2.INTER_NEAREST, borderValue=0)
        return float(r.sum(axis=1).max())

    grid = np.arange(-6.0, 6.0 + 1e-6, 0.25)
    scores = [score(a) for a in grid]
    if max(scores) <= 0:
        return 0.0                                                # в рамке нет чернила — наклон неопределим
    best = float(grid[int(np.argmax(scores))])
    fine = np.arange(best - 0.25, best + 0.25 + 1e-6, 0.05)
    return float(fine[int(np.argmax([score(a) for a in fine]))])


def _level_strip(gray, box, ang):
    """Полоса вокруг строки, повёрнутая на ang градусов вокруг центра строки и положенная на
    поле цвета бумаги: (canvas, поле, bx0, by0, bw, bh) в пикселях страницы."""
    import cv2
    import numpy as np
    x0, y0, x1, y1 = [float(v) for v in box[:4]]
    h, cy = y1 - y0, (y0 + y1) / 2
    H, W = gray.shape
    bx0, bx1 = int(max(0, x0 - 0.6 * h)), int(min(W, x1 + 0.6 * h))
    by0, by1 = int(max(0, cy - 2.0 * h)), int(min(H, cy + 2.0 * h))
    band = gray[by0:by1, bx0:bx1]
    bh, bw = band.shape
    paper = int(np.percentile(band, 90))
    m = int(0.8 * h) + 6
    rot = cv2.warpAffine(band, cv2.getRotationMatrix2D((bw / 2, bh / 2), ang, 1.0), (bw, bh),
                         flags=cv2.INTER_LINEAR, borderValue=paper)
    canvas = np.full((bh + 2 * m, bw + 2 * m), paper, np.uint8)
    canvas[m:m + bh, m:m + bw] = rot
    return canvas, m, bx0, by0, bw, bh


def _reread_tilted(o, gray, boxes, rec):
    """Читает перекошенные строки заново, каждую на своей выровненной полосе; выдача заменяет
    первую, когда её уверенность явно выше.  rec меняется на месте."""
    import math
    import numpy as np
    orig = o._univerter_recognize
    level = o._univerter_level
    todo = []                                   # [строка, угол, полоса, верх на стопке, рамка]
    for i, (text, conf, _) in enumerate(rec):
        b = boxes[i, :4]
        w, h = float(b[2] - b[0]), float(b[3] - b[1])
        if conf >= REREAD_CONF or w < REREAD_MIN_ASPECT * h or h < 4:
            continue
        ang = _line_angle(gray, b)
        if abs(ang) >= REREAD_MIN_ANGLE:
            todo.append([i, ang, _level_strip(gray, b, ang), 0, None])
    start = 0
    while start < len(todo):
        part, top = [], 0
        for item in todo[start:start + REREAD_BATCH]:          # стопка полос: между ними белые промежутки
            if part and top + item[2][0].shape[0] > REREAD_STACK_H:
                break
            item[3] = top
            top += item[2][0].shape[0] + 60
            part.append(item)
        start += len(part)
        big = np.full((top, max(item[2][0].shape[1] for item in part)), 255, np.uint8)
        for item in part:
            canvas, y = item[2][0], item[3]
            big[y:y + canvas.shape[0], :canvas.shape[1]] = canvas
        det, _ = o.detect_all(big)
        for item in part:
            i, (canvas, m, bx0, by0, bw, bh), y = item[0], item[2], item[3]
            b = boxes[i, :4]
            h = float(b[3] - b[1])
            cy = y + m + bh / 2                 # центр строки на стопке
            xa, xb = m + (float(b[0]) - bx0), m + (float(b[2]) - bx0)
            near = [d for d in det[:, :4] if abs((d[1] + d[3]) / 2 - cy) <= 0.5 * h
                    and min(d[2], xb) - max(d[0], xa) > 0.3 * (xb - xa)]
            ya, yb = (min(d[1] for d in near), max(d[3] for d in near)) if near else (cy - 0.4 * h, cy + 0.4 * h)
            item[4] = [max(0, xa - 2), ya - 1, min(big.shape[1], xb + 2), yb + 1]   # вся строка, как на странице
        sel = np.array([item[4] for item in part], np.float32).reshape(-1, 4)
        out = orig(big, np.hstack([sel, np.ones((len(sel), 1), np.float32)]), vertical=False)
        for item, r in zip(part, out):
            i, ang, (canvas, m, bx0, by0, bw, bh), y, box = item
            new_text, new_conf, new_toks = r
            old_text, old_conf = rec[i][0], rec[i][1]
            if not new_text.strip():
                continue
            better = new_conf > old_conf + 0.01 or (new_conf >= 0.9 and old_conf < 0.9)
            if not better or (not old_text.strip() and new_conf < 0.7):
                continue                       # была пустой: её заполняет только уверенная выдача
            a = math.radians(ang)
            ca, sa = math.cos(a), math.sin(a)
            yc = (box[1] + box[3]) / 2 - y - m - bh / 2
            toks = [(t[0], ca * (t[1] - m - bw / 2) - sa * yc + bw / 2 + bx0, *t[2:]) for t in new_toks]
            rec[i] = (new_text, new_conf, toks)
            level[tuple(round(float(v), 1) for v in boxes[i, :4])] = (ang, round(box[3] - box[1], 1))
    return rec


def _install_reread(conv):
    """Распознаватель строк Indra получает повторное чтение перекошенных строк.
    Внутреннее API (recognize/detect_all) — не часть документированного интерфейса: в другой сборке
    пакета его может не быть, тогда распознавание работает как есть, без повторного чтения."""
    o = getattr(conv, 'ocr', None)
    if not callable(getattr(o, 'recognize', None)) or not callable(getattr(o, 'detect_all', None)):
        INDRA.setdefault('warnings', []).append('reread: у этой сборки Indra нет внутреннего API (recognize/detect_all)')
        return
    o._univerter_recognize = o.recognize
    o._univerter_level = {}                     # рамка строки -> (угол, высота чернила выровненной строки)

    def recognize(gray, boxes, batch=64, vertical=False):
        rec = list(o._univerter_recognize(gray, boxes, batch=batch, vertical=vertical))
        if vertical or not len(rec):
            return rec
        try:
            return _reread_tilted(o, gray, boxes, rec)
        except Exception as e:                  # повторное чтение — только улучшение, его сбой не мешает распознаванию
            INDRA.setdefault('warnings', []).append(f'reread: {type(e).__name__}: {e}'[:200])
            return rec
    o.recognize = recognize


def _line_tilt(conv, gray, box):
    """(угол строки, высота её чернила): для перечитанной строки — измеренная высота выровненной
    строки, иначе рамка минус разбухание от наклона (рамка наклонной строки выше её чернила)."""
    import math
    found = getattr(conv.ocr, '_univerter_level', {}).get(tuple(round(v, 1) for v in box))
    if found:
        return found
    ang = _line_angle(gray, box)
    h, w = box[3] - box[1], box[2] - box[0]
    return ang, max(0.55 * h, h - 0.4 * w * abs(math.tan(math.radians(ang))))


def _split_merged_lines(conv, gray, lines):
    """Строку, в которой детектор слил две строки текста (рамка вдвое выше, уверенность низкая),
    делит по просвету чернила и читает каждую половину на выровненной полосе. lines меняется на месте."""
    import math
    import numpy as np
    if len(lines) < 3 or not callable(getattr(conv.ocr, '_univerter_recognize', None)):
        return
    hs = [l['box'][3] - l['box'][1] for l in lines
          if (l['box'][2] - l['box'][0]) >= 3 * (l['box'][3] - l['box'][1]) and 'ang' in l]
    if not hs:
        return
    med = float(np.median(hs))
    out = []
    for l in lines:
        x0, y0, x1, y1 = l['box']
        h, w = y1 - y0, x1 - x0
        if l['conf'] >= 0.9 or h < 1.25 * med or w < 6 * med:   # рамка выше обычной и читается плохо: возможно, это две строки
            out.append(l)
            continue
        ang = _line_angle(gray, l['box'])
        canvas, m, bx0, by0, bw, bh = _level_strip(gray, l['box'], ang)
        xa, xb = int(m + x0 - bx0), int(m + x1 - bx0)
        band = canvas[:, max(0, xa):min(canvas.shape[1], xb)]
        prof = np.convolve((band < np.percentile(band, 60) * 0.8).sum(axis=1).astype(np.float32), np.ones(5) / 5, 'same')
        c = m + bh / 2
        lo, hi = int(c - 0.4 * h), int(c + 0.4 * h)
        if hi - lo < 6 or w < 3 * h:
            out.append(l)
            continue
        g = lo + int(np.argmin(prof[lo:hi]))
        peak = max(float(prof[int(c - 0.5 * h):int(c + 0.5 * h) + 1].max()), 1.0)
        if prof[g] > 0.12 * peak:
            out.append(l)                        # между строками нет чистого просвета — это одна строка
            continue
        top, bot = g, g
        while top - 1 >= 0 and prof[top - 1] <= 0.12 * peak:   # через просвет до чернила строки…
            top -= 1
        while bot + 1 < len(prof) and prof[bot + 1] <= 0.12 * peak:
            bot += 1
        gap = 0                                                  # …и по её чернилу (внутри буквы тоже бывает тонко)
        while top - 1 >= 0 and (prof[top - 1] > 0.12 * peak or gap < 4):
            top -= 1
            gap = gap + 1 if prof[top] <= 0.12 * peak else 0
        gap = 0
        while bot + 1 < len(prof) and (prof[bot + 1] > 0.12 * peak or gap < 4):
            bot += 1
            gap = gap + 1 if prof[bot] <= 0.12 * peak else 0
        if g - top < 0.35 * med or bot - g < 0.35 * med:
            out.append(l)
            continue
        halves = np.array([[xa, top, xb, g - 1, 1, 1], [xa, g + 1, xb, bot, 1, 1]], np.float32)
        res = conv.ocr._univerter_recognize(canvas, halves, vertical=False)
        if not (res[0][1] > l['conf'] + 0.05 and res[1][1] > l['conf'] + 0.05):
            out.append(l)
            continue
        a = math.radians(ang)
        ca, sa = math.cos(a), math.sin(a)
        for (text, conf, _), (hx0, hy0, hx1, hy1) in zip(res, halves[:, :4]):   # полоса → страница: обратный поворот вокруг центра
            pts = []
            for xs, ys in ((hx0, hy0), (hx1, hy0), (hx0, hy1), (hx1, hy1)):
                dx, dy = xs - m - bw / 2, ys - m - bh / 2
                pts.append((ca * dx - sa * dy + bw / 2 + bx0, sa * dx + ca * dy + bh / 2 + by0))
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            lh = max(0.55 * (hy1 - hy0), (hy1 - hy0) - 0.4 * (hx1 - hx0) * abs(math.tan(a)))
            out.append({'box': [round(float(v), 1) for v in (min(xs), min(ys), max(xs), max(ys))], 'text': text,
                        'conf': float(conf), 'ang': round(float(ang), 2), 'ih': round(float(lh), 1)})
    lines[:] = out


# ---------------------------------------------------------------- линейчатые таблицы
# Таблицы, расчерченные линейками (ведомости, журналы, формы), Indra собирает по центрам строк:
# у фото с перспективой центры соседних колонок не совпадают по высоте, и строки разъезжаются.
# Здесь структура берётся с самих линеек — горизонтали дают строки, вертикали — колонки, —
# а распознанные строки раскладываются по клеткам по их центрам.


def _y_at(seg, x):
    return seg[1] + (seg[3] - seg[1]) * (x - seg[0]) / max(1.0, seg[2] - seg[0])


def _x_at(seg, y):
    return seg[0] + (seg[2] - seg[0]) * (y - seg[1]) / max(1.0, seg[3] - seg[1])


def _line_segments(ink, horizontal, min_len):
    """Тонкие отрезки маски чернила (длинные беги, пережившие морфологическое открытие):
    [x0, y0, x1, y1, толщина]; куски одной линейки, разорванной текстом, склеены."""
    import cv2
    import numpy as np
    H, W = ink.shape
    k = (max(20, W // 50), 1) if horizontal else (1, max(20, H // 70))
    mask = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, k))
    n, lab, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    segs = []
    for i in range(1, n):
        x, y, w, h, area = (int(v) for v in stats[i])
        if horizontal:
            if w < min_len or h > 0.35 * w:
                continue
            ys, xs = np.nonzero(lab[y:y + h, x:x + w] == i)
            a, b = np.polyfit(xs, ys, 1)
            segs.append([x, y + b, x + w, y + a * w + b, area / max(w, 1)])
        else:
            if h < min_len or w > 0.35 * h:
                continue
            ys, xs = np.nonzero(lab[y:y + h, x:x + w] == i)
            a, b = np.polyfit(ys, xs, 1)
            segs.append([x + b, y, x + a * h + b, y + h, area / max(h, 1)])
    segs.sort(key=lambda s: s[0] if horizontal else s[1])
    out = []
    for s in segs:                               # куски встречаются там, где был разрыв, на одной высоте
        best = None
        for o in out:
            if horizontal:
                near = o[2] - 0.3 * (o[2] - o[0]) <= s[0] <= o[2] + max(60, 0.25 * W)
                dy = abs(_y_at(o, s[0]) - s[1]) if near else 1e9
            else:
                near = o[3] - 0.3 * (o[3] - o[1]) <= s[1] <= o[3] + max(60, 0.25 * H)
                dy = abs(_x_at(o, s[1]) - s[0]) if near else 1e9
            if near and dy <= 5 and (best is None or dy < best[0]):
                best = (dy, o)
        if best:
            o = best[1]
            if (s[2] if horizontal else s[3]) > (o[2] if horizontal else o[3]):
                o[2], o[3] = s[2], s[3]          # продолжаем до дальнего конца
            o[4] = min(o[4], s[4])
        else:
            out.append(list(s))
    return out


def _linked(a, b, text_h, H, vsegs):
    """Две горизонтали одной таблицы: один пролёт и либо близко (строка), либо соединены вертикалью."""
    lo, hi = max(a[0], b[0]), min(a[2], b[2])
    if hi - lo < 0.7 * min(a[2] - a[0], b[2] - b[0]):
        return False
    xm = (lo + hi) / 2
    gap = abs(_y_at(a, xm) - _y_at(b, xm))
    if gap <= 3.5 * text_h:
        return True
    if gap > 0.12 * H:
        return False
    return any(min(_y_at(a, v[0]), _y_at(a, v[2])) >= v[1] - 2
               and max(_y_at(b, v[0]), _y_at(b, v[2])) <= v[3] + 2 for v in vsegs)


def _underline(seg, line_boxes, text_h):
    """Линейка, принадлежащая одной строке текста: текст стоит прямо на ней и примерно той же длины."""
    length = seg[2] - seg[0]
    for x0, y0, x1, y1 in line_boxes:
        if min(x1, seg[2]) - max(x0, seg[0]) >= 0.8 * length and length <= 1.3 * (x1 - x0):
            if -0.35 * text_h <= _y_at(seg, (x0 + x1) / 2) - y1 <= 0.4 * text_h:
                return True
    return False


def _ruled_tables(gray, line_boxes, text_h):
    """Расчерченные таблицы страницы: [{'bbox', 'cols' (доли ширины), 'boxed' (есть боковые рамки),
    'rows' ([{'h', 'thick', 'cells': [{'c', 'span', 'lines'}]}])}], {строка: номер таблицы}."""
    import cv2
    import numpy as np
    H, W = gray.shape
    ink = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 12)
    hsegs = _line_segments(ink, True, max(120, W // 8))
    vsegs = _line_segments(ink, False, max(20, H // 70) + 2)
    thick = [s[4] for s in hsegs + vsegs]
    cap = 1.8 * float(np.median(thick)) + 1.0 if thick else 0.0   # края листа и тени толще линеек
    hsegs = [s for s in hsegs if s[4] <= cap and 0.02 * H < min(s[1], s[3]) and max(s[1], s[3]) < 0.98 * H]
    vsegs = [s for s in vsegs if s[4] <= cap]
    used, groups = [False] * len(hsegs), []
    order = sorted(range(len(hsegs)), key=lambda i: (hsegs[i][1] + hsegs[i][3]) / 2)
    for i in order:
        if used[i]:
            continue
        group, used[i], grown = [i], True, True
        while grown:
            grown = False
            for j in order:
                if not used[j] and any(_linked(hsegs[j], hsegs[g], text_h, H, vsegs) for g in group):
                    group.append(j)
                    used[j] = grown = True
        groups.append(group)
    tables, marks = [], {}
    for group in groups:
        segs = sorted((hsegs[i] for i in group), key=lambda s: (s[1] + s[3]) / 2)
        if len(segs) < 2:
            continue
        med = float(np.median([s[2] - s[0] for s in segs]))       # линейки одной таблицы делят один пролёт...
        cx = float(np.median([(s[0] + s[2]) / 2 for s in segs]))
        gx0, gx1 = np.percentile([s[0] for s in segs], 25), np.percentile([s[2] for s in segs], 75)
        segs = [s for s in segs if (0.75 * med <= s[2] - s[0] <= 1.3 * med and abs((s[0] + s[2]) / 2 - cx) <= 0.15 * med)
                or (s[0] >= gx0 - 0.1 * med and s[2] <= gx1 + 0.1 * med and s[2] - s[0] >= 0.4 * med)]   # ...пусть часть из них видна не целиком
        if len(segs) < 2:
            continue
        gx0, gx1 = min(s[0] for s in segs), max(s[2] for s in segs)
        if not any(abs((v[0] + v[2]) / 2 - gx0) < 0.06 * (gx1 - gx0) or abs((v[0] + v[2]) / 2 - gx1) < 0.06 * (gx1 - gx0)
                   for v in vsegs):                                # без боковых рамок подчёркнутый текст — не таблица
            segs = [s for s in segs if not _underline(s, line_boxes, text_h)]
            if len(segs) < 2:
                continue
        bounds = []                               # [верхняя, нижняя, жирная]: двойная линейка — одна граница
        for s in segs:
            if bounds and abs((s[1] + s[3]) / 2 - (bounds[-1][1][1] + bounds[-1][1][3]) / 2) < 0.6 * text_h:
                bounds[-1][1], bounds[-1][2] = s, True
            else:
                bounds.append([s, s, False])

        def in_band(k, top, bot):
            x0, y0, x1, y1 = line_boxes[k]
            c = (x0 + x1) / 2, (y0 + y1) / 2
            return _y_at(top, c[0]) <= c[1] <= _y_at(bot, c[0])

        def band_h(band):
            top, bot = band[0][1], band[1][0]
            xm = (max(top[0], bot[0]) + min(top[2], bot[2])) / 2
            return _y_at(bot, xm) - _y_at(top, xm)

        keep = []                                 # полосы между соседними границами
        for cur, nxt in zip(bounds[:-1], bounds[1:]):
            if band_h([cur, nxt]) >= 0.5 * text_h:
                keep.append([cur, nxt])
        # полоса высотой в две строки скрывает потерянную детектором линейку (текст печатался поверх неё):
        # она ищется там, куда её ставит шаг строк таблицы, среди пикселей маски чернила
        heights0 = [band_h(b) for b in keep if any(in_band(k, b[0][1], b[1][0]) for k in range(len(line_boxes)))]
        if len(keep) >= 3 and heights0:
            mh = min(heights0) if min(heights0) >= 0.6 * text_h else float(np.median(heights0))
            fixed = []
            for band in keep:
                while band_h(band) > 1.6 * mh and band_h(band) > 1.6 * text_h:
                    top, bot = band[0][1], band[1][0]
                    xa, xb = int(max(top[0], bot[0])), int(min(top[2], bot[2]))
                    found = None
                    if xb - xa > 20:
                        xs = np.arange(xa, xb)
                        ye = _y_at(top, xs) + mh
                        ya, yb = int(ye.min()) - 4, int(ye.max()) + 5
                        strip = ink[ya:yb, xa:xb]
                        sel = np.zeros_like(strip)
                        for r in range(strip.shape[0]):
                            sel[r, :] = (np.abs((ya + r) - ye) <= 3) * 255
                        cand = cv2.morphologyEx(strip & sel, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (10, 1)))
                        if (cand.any(axis=0)).sum() >= 0.3 * (xb - xa):
                            found = [float(xa), float(_y_at(top, xa) + mh), float(xb), float(_y_at(top, xb) + mh), 1.0]
                    if not found:
                        break
                    fixed.append([band[0], [found, found, False]])
                    band = [[found, found, False], band[1]]
                fixed.append(band)
            keep = fixed
        rows = []
        for b_top, b_bot in keep:
            top, bot = b_top[1], b_bot[0]
            has_text = any(in_band(k, top, bot) for k in range(len(line_boxes)))
            if band_h([b_top, b_bot]) < 0.9 * text_h and not has_text and rows:
                rows[-1][1][2] = True             # это просвет двойной линейки, а не строка
                rows[-1][1][1] = b_bot[1]
                continue
            rows.append([b_top, b_bot])
        if not rows:
            continue
        X0 = min(min(r[0][1][0], r[1][0][0]) for r in rows)
        X1 = max(max(r[0][1][2], r[1][0][2]) for r in rows)
        Y0 = min(r[0][1][1] for r in rows)
        Y1 = max(r[1][0][3] for r in rows)
        wt, ym_t = X1 - X0, (Y0 + Y1) / 2
        # боковые края таблицы: её рамки, если они прочерчены (они следуют перспективе фото), иначе концы
        # цельных линеек
        side = [v for v in vsegs if v[1] <= Y0 + 0.5 * (Y1 - Y0) and v[3] >= Y1 - 0.5 * (Y1 - Y0)]
        left = [v for v in side if abs(_x_at(v, ym_t) - X0) < 0.06 * wt]
        right = [v for v in side if abs(_x_at(v, ym_t) - X1) < 0.06 * wt]
        full = [s for s in segs if s[2] - s[0] >= 0.85 * med]

        def edges(y):
            if left and right:
                return _x_at(max(left, key=lambda v: v[3] - v[1]), y), _x_at(max(right, key=lambda v: v[3] - v[1]), y)
            ys = [(s[1] + s[3]) / 2 for s in full]
            if len(ys) < 2:
                return full[0][0], full[0][2]
            y = min(max(y, min(ys)), max(ys))
            return float(np.polyval(np.polyfit(ys, [s[0] for s in full], 1), y)), float(np.polyval(np.polyfit(ys, [s[2] for s in full], 1), y))

        # разделители как доли ширины строки (перспектива сдвигает их вдоль таблицы)
        grid, seen = [], []
        for b_top, b_bot in rows:
            top, bot = b_top[1], b_bot[0]
            xm = (max(top[0], bot[0]) + min(top[2], bot[2])) / 2
            ym = (_y_at(top, xm) + _y_at(bot, xm)) / 2
            xl, xr = edges(ym)
            seps = []
            for v in vsegs:
                if (xl + 0.03 * (xr - xl) < _x_at(v, ym) < xr - 0.03 * (xr - xl)
                        and v[1] <= _y_at(top, v[0]) + 0.3 * text_h and v[3] >= _y_at(bot, v[2]) - 0.3 * text_h):
                    seps.append((_x_at(v, ym) - xl) / (xr - xl))
            seen.append(seps)
            for f in seps:
                near = [g for g in grid if abs(g[0] - f) < 0.04]
                near[0].append(f) if near else grid.append([f])
        grid = sorted((float(np.mean(g)) for g in grid))
        present = [[any(abs(g - f) < 0.04 for f in seps) for g in grid] for seps in seen]
        cols = len(grid) + 1
        grid_at = [[b_top, b_bot, None] for b_top, b_bot in rows]
        for k, (x0, y0, x1, y1) in enumerate(line_boxes):
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            xl, xr = edges(cy)
            if not (xl - 0.6 * text_h <= cx <= xr + 0.6 * text_h and Y0 - 0.6 * text_h <= cy <= Y1 + 0.6 * text_h):
                continue
            if min(x1, xr) - max(x0, xl) < 0.5 * (x1 - x0):
                continue                           # строка большей частью за краем таблицы (печать поверх рамки)
            for ri, (b_top, b_bot, _) in enumerate(grid_at):
                top, bot = b_top[1], b_bot[0]
                yt, yb = _y_at(top, cx), _y_at(bot, cx)
                if cy < yt and (ri > 0 or yt - y1 > 0.45 * text_h or x1 - x0 > 0.6 * (X1 - X0)):
                    continue                       # над таблицей: внутрь первой строки висит только короткий текст вплотную к рамке
                if cy <= yb:
                    xl, xr = edges(cy)
                    f = (cx - xl) / (xr - xl)
                    c = sum(1 for g, p in zip(grid, present[ri]) if p and g < f)
                    grid_at[ri][2] = (grid_at[ri][2] or []) + [(c, k)]
                    break
        text_w = float(np.median([b[2] - b[0] for b in line_boxes])) if line_boxes else 0.0
        filled = [r for r in grid_at if r[2]]
        if cols == 1 and len(rows) == 1:
            continue                               # одиночная рамка (штамп, поле бланка): текст остаётся в потоке
        if not (left and right) and cols < 2 and len(rows) < 3 and med < 3 * text_w:
            continue                               # линейка-другая без текста: подчёркивание, линия бланка
        if cols < 2 and len(rows) < 3 and not filled:
            continue
        out_rows = []
        for ri, (b_top, b_bot, found) in enumerate(grid_at):
            cells, by_c = [], {}
            for c, k in sorted(found or [], key=lambda t: (t[0], line_boxes[t[1]][1], line_boxes[t[1]][0])):
                by_c.setdefault(c, []).append(k)
            for c, ks in sorted(by_c.items()):
                nxt = next((g for g, p in enumerate(present[ri]) if p and g >= c), None)   # разделитель справа от клетки
                cells.append({'c': c, 'span': nxt - c + 1 if nxt is not None else cols - c, 'lines': ks})
            out_rows.append({'h': round(band_h([b_top, b_bot]), 1), 'thick': bool(b_bot[2]), 'cells': cells})
        edges_f = [0.0] + grid + [1.0]
        for r in out_rows:
            for c in r['cells']:
                for k in c['lines']:
                    marks[k] = len(tables)
        tables.append({'bbox': [round(float(v), 1) for v in (X0, Y0, X1, Y1)],
                       'cols': [round(edges_f[i + 1] - edges_f[i], 4) for i in range(cols)],
                       'boxed': bool(left and right), 'rows': out_rows})
    return tables, marks


def _picture_regions(gray, line_boxes, table_boxes):
    """Рамки нетекстовых областей страницы (фотографии, рисунки, схемы, печати, подписи): чернила,
    оставшиеся после того, как с уменьшенной карты сняты строки текста и расчерченные таблицы.
    Краем листа и фоном фото не считаются: области, доходящие до края кадра, отбрасываются."""
    import cv2
    import numpy as np
    H, W = gray.shape
    k = 500.0 / max(H, W)
    small = cv2.resize(gray, (max(1, int(W * k)), max(1, int(H * k))), interpolation=cv2.INTER_AREA)
    h, w = small.shape
    ink = cv2.adaptiveThreshold(small, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY_INV, 31, 10)
    ink0 = ink.copy()
    inbox = np.zeros_like(ink)                     # чернило внутри рамок строк — это текст, а не рисунок
    for x0, y0, x1, y1 in list(line_boxes) + [list(b) for b in table_boxes]:
        pad = 0.25 * max(8.0, y1 - y0)
        ix0, iy0 = int(max(0, (x0 - pad) * k)), int(max(0, (y0 - pad) * k))
        ix1, iy1 = int(min(w, (x1 + pad) * k)) + 1, int(min(h, (y1 + pad) * k)) + 1
        if ix1 > ix0 and iy1 > iy0:
            ink[iy0:iy1, ix0:ix1] = 0
            if (x1 - x0) * (y1 - y0) > 0:
                inbox[iy0:iy1, ix0:ix1] = 255
    close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))   # закрываем полосы, снятые вместе с текстом
    mask = cv2.morphologyEx(cv2.morphologyEx(ink, cv2.MORPH_CLOSE, close), cv2.MORPH_OPEN,
                            cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
    n, lab, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    out = []
    for i in range(1, n):
        x, y, bw, bh, area = (int(v) for v in stats[i])
        if x <= 1 or y <= 1 or x + bw >= w - 1 or y + bh >= h - 1:
            continue                               # край кадра: стол, соседние листы, тень
        if bw < 0.05 * w or bh < 0.05 * h or area < 0.004 * w * h or area < 0.12 * bw * bh:
            continue                               # мелочь, линии, тени
        sub = ink0[y:y + bh, x:x + bw]
        total = int(np.count_nonzero(sub))
        if total and np.count_nonzero(sub & inbox[y:y + bh, x:x + bw]) > 0.55 * total:
            continue                               # почти всё чернило области — распознанный текст (плотный жирный)
        out.append([x / k, y / k, min(W, (x + bw) / k), min(H, (y + bh) / k)])
    out.sort(key=lambda b: (b[1], b[0]))
    return [[round(float(v), 1) for v in b] for b in out[:16]]


# ---------------------------------------------------------------- макет текстового слоя PDF
# Страница текстового PDF разбирается так же, как распознанная: текст берётся из слоя (он точный),
# а линии таблиц, рисунки и абзацы — по растру страницы и геометрии строк.
LIST_MARK = re.compile(r'^\s*(?:[\u2022\-\u2013\u25aa\u25e6*\u00b7\u2192]|\(?\d{1,3}[.)]|\(?[a-z\u0430-\u044f\u0451][)])\s')


def _assemble_frags(frags):
    """Фрагменты текстового слоя PDF (куски одного начертания) → строки: общая базовая линия,
    просвет не шире 1.2 кегля. Фрагмент: [x0, x1, базовая, кегль, флаги, текст] в пикселях растра.
    Возвращает [{'box', 'em', 'flags', 'fr'}], fr — номера фрагментов слева направо."""
    lines = []
    for k in sorted(range(len(frags)), key=lambda i: (frags[i][2], frags[i][0])):
        x0, x1, yb, em = [float(v) for v in frags[k][:4]]
        fl = int(frags[k][4]) if len(frags[k]) > 4 else 0
        em = max(em, 1.0)
        hit = None
        for L in reversed(lines[-80:]):
            if abs(L['yb'] - yb) <= 0.4 * max(em, L['em']):
                if -0.3 * em <= x0 - L['box'][2] <= 1.2 * em:
                    hit = L
                    break
            elif em <= 0.8 * L['em'] and abs(L['yb'] - yb) <= 0.6 * em and -0.15 * em <= x0 - L['box'][2] <= 0.3 * em:
                hit = L                                   # надстрочный или подстрочный знак вплотную к строке
                break
        if hit is None:
            lines.append({'box': [x0, yb - 0.75 * em, x1, yb + 0.22 * em], 'yb': yb, 'em': em, 'flags': [fl], 'fr': [k]})
        else:
            b = hit['box']
            hit['box'] = [min(b[0], x0), min(b[1], yb - 0.75 * em), max(b[2], x1), max(b[3], yb + 0.22 * em)]
            hit['em'] = max(hit['em'], em)
            hit['flags'].append(fl)
            hit['fr'].append(k)
    lines.sort(key=lambda L: (L['box'][1], L['box'][0]))
    return lines


def _line_text(L, frags):
    out = ''
    for n, k in enumerate(L['fr']):
        s = str(frags[k][5]) if len(frags[k]) > 5 else ''
        if s and out and n > 0:
            gap = float(frags[k][0]) - float(frags[L['fr'][n - 1]][1])
            if gap > 0.12 * max(float(frags[k][3]), 1.0) and not out.endswith(' ') and not s.startswith(' '):
                out += ' '
        out += s
    return re.sub(r'\s+', ' ', out).strip()


def _rule_cuts(tables, lines, em, frags):
    """Строка, перешагивающая внутреннюю линейку таблицы, — это текст двух клеток:
    точки разреза — ближайшие к линейке границы фрагментов. Возвращает [(строка, [номера фрагментов])]."""
    xs = []
    for t in tables:
        if len(t['cols']) < 2 or not any(r['cells'] for r in t['rows']):
            continue
        x0, y0, x1, y1 = t['bbox']
        acc = 0.0
        for f in t['cols'][:-1]:
            acc += f
            xs.append((x0 + acc * (x1 - x0), y0, y1, x0, x1))
    cuts = []
    for L in lines:
        b = L['box']
        cy = (b[1] + b[3]) / 2
        pts = []
        for x, y0, y1, tx0, tx1 in xs:
            if not (y0 <= cy <= y1 and b[0] >= tx0 - 0.5 * em and b[2] <= tx1 + 0.5 * em):
                continue
            if not (b[0] < x - 0.25 * em and b[2] > x + 0.25 * em):
                continue
            best = None
            for a, c in zip(L['fr'], L['fr'][1:]):
                xb = (float(frags[a][1]) + float(frags[c][0])) / 2
                if abs(xb - x) <= 0.8 * em and (best is None or abs(xb - x) < abs(best[0] - x)):
                    best = (xb, c)
            if best is not None:
                pts.append(best[1])
        if pts:
            cuts.append((L, sorted(set(pts))))
    return cuts


def _cut_lines(lines, cuts, frags):
    """Делит строки в точках разреза: кусок до границы — отдельная строка со своей рамкой."""
    by_id = {id(L): pts for L, pts in cuts}
    out = []
    for L in lines:
        pts, prev = sorted(L['fr'].index(f) for f in by_id.get(id(L), [])), 0      # номера фрагментов → позиции в строке
        for stop in pts + [len(L['fr'])]:
            part = L['fr'][prev:stop]
            prev = stop
            if not part:
                continue
            out.append({'box': [min(float(frags[k][0]) for k in part), min(float(frags[k][2]) - 0.75 * float(frags[k][3]) for k in part),
                                max(float(frags[k][1]) for k in part), max(float(frags[k][2]) + 0.22 * float(frags[k][3]) for k in part)],
                        'em': max(float(frags[k][3]) for k in part), 'flags': [int(frags[k][4]) if len(frags[k]) > 4 else 0 for k in part],
                        'fr': part})
    out.sort(key=lambda L: (L['box'][1], L['box'][0]))
    return out


def _reading_blocks(lines, tables, marks, em):
    """Абзацы в порядке чтения. XY-разрезка: полосы между сплошными горизонтальными просветами, внутри
    полосы — колонки между вертикальными; в листе строки складываются в абзацы по шагу, краю и кеглю."""
    import numpy as np
    free = [i for i in range(len(lines)) if i not in marks]
    units = [('l', i, lines[i]['box']) for i in free]
    units += [('t', k, t['bbox']) for k, t in enumerate(tables) if any(r['cells'] for r in t['rows'])]
    if not units:
        return []
    gaps = [lines[b]['box'][1] - lines[a]['box'][3] for a, b in zip(free, free[1:])
            if -0.3 * em < lines[b]['box'][1] - lines[a]['box'][3] < 3 * em and abs(lines[a]['box'][0] - lines[b]['box'][0]) <= 0.35 * em]
    reg = float(np.median(gaps)) if len(gaps) >= 3 else 0.35 * em
    gap_y, gap_x = max(0.7 * em, reg + 0.5 * em), 1.5 * em
    lim = max(0.75 * em, reg + 0.45 * em)

    def split(us):
        for axis, gap in ((1, gap_y), (0, gap_x)):
            us = sorted(us, key=lambda u: (u[2][axis], u[2][1 - axis]))
            parts, end = [[us[0]]], us[0][2][axis + 2]
            for u in us[1:]:
                if u[2][axis] - end >= gap:
                    parts.append([u])
                else:
                    parts[-1].append(u)
                end = max(end, u[2][axis + 2])
            if len(parts) > 1:
                return [leaf for part in parts for leaf in split(part)]
        return [us]

    def paras(ls):
        out = []
        right = max(lines[i]['box'][2] for i in ls)
        xs = [lines[i]['box'][0] for i in ls]
        # стиль абзацного отступа: заметная доля строк начинается правее края набора — короткая строка завершает абзац
        bins = [round(x / (0.25 * em)) for x in xs]
        mode = max(set(bins), key=bins.count) * 0.25 * em
        indented = sum(1 for v in bins if 0.35 * em < v * 0.25 * em - mode <= 3.5 * em) >= 0.25 * len(xs)
        for i in ls:
            b, fe = lines[i]['box'], lines[i]['em']
            bold = sum(1 for f in lines[i]['flags'] if f & 1) * 2 > len(lines[i]['flags'])
            hit = None
            for p in reversed(out[-40:]):
                gap = b[1] - lines[p['lines'][-1]]['box'][3]
                if not (-0.25 * em <= gap <= max(lim, p['reg'] + 0.45 * em)):
                    continue
                if abs(fe - p['em']) > 0.08 * em or bold != p['bold']:
                    continue
                dx = b[0] - p['x0']
                if abs(b[0] - p['xc']) <= 0.35 * em:          # тот же край
                    if len(p['lines']) >= 2 and p['xc'] - p['x0'] > 0.35 * em and abs(dx) <= 0.35 * em:
                        continue                               # висячий отступ: новый пункт списка
                    if indented and len(p['lines']) == 1 and p['x1'] < right - 0.3 * em:
                        continue                               # короткая строка в тексте с отступами — целый абзац
                    hit = p
                    break
                if len(p['lines']) == 1 and 0.35 * em < abs(dx) <= 3.5 * em and p['x1'] >= right - 0.3 * em:
                    hit = p                                   # красная строка или висячий отступ: первая строка доведена до края
                    break
                if abs((b[0] + b[2]) / 2 - p['cx']) <= 0.4 * em and abs(dx) > 0.35 * em:
                    hit = p                                   # текст по центру
                    break
            if hit is None:
                out.append({'lines': [i], 'x0': b[0], 'xc': b[0], 'x1': b[2], 'cx': (b[0] + b[2]) / 2, 'em': fe, 'bold': bold, 'reg': 0.0})
            else:
                if len(hit['lines']) == 1:
                    hit['xc'], hit['reg'] = b[0], gap
                hit['lines'].append(i)
        return out

    body = float(np.median([lines[i]['em'] for i in free])) if free else em
    blocks = []
    for leaf in split(units):
        lidx = [u[1] for u in leaf if u[0] == 'l']
        ps = paras(lidx) if lidx else []              # лист может состоять из одной таблицы
        if len(ps) > 1:
            order = split([('p', p, [min(lines[i]['box'][0] for i in p['lines']), min(lines[i]['box'][1] for i in p['lines']),
                                      max(lines[i]['box'][2] for i in p['lines']), max(lines[i]['box'][3] for i in p['lines'])]) for p in ps])
            ps = [u[1] for u in order]
        els = [('p', p, [min(lines[i]['box'][1] for i in p['lines']), min(lines[i]['box'][0] for i in p['lines'])]) for p in ps]
        els += [('t', k, [tables[k]['bbox'][1], tables[k]['bbox'][0]]) for k in {u[1] for u in leaf if u[0] == 't'}]
        for kind, obj, at in sorted(els, key=lambda e: (e[2], e[2][0])):
            if kind == 't':
                tts = {obj}
                blocks.append({'label': 'Table', 'bbox': [float(v) for v in tables[obj]['bbox']],
                               'lines': [i for i in marks if marks[i] in tts], 'tables': sorted(tts)})
                continue
            ls = obj['lines']
            text = ' '.join(lines[i]['text'] for i in ls)
            label = ''
            if obj['em'] >= 1.2 * body or (obj['bold'] and len(ls) == 1 and len(text) <= 90 and not re.search(r'[.,!?;:]$', text)):
                label = 'Section-Header'                   # крупный или полужирный короткий — заголовок
            elif LIST_MARK.match(text) and (len(ls) == 1 or obj['xc'] - obj['x0'] > 0.35 * em):
                label = 'List-Group'
            blocks.append({'label': label, 'lines': ls,
                           'bbox': [float(min(lines[i]['box'][0] for i in ls)), float(min(lines[i]['box'][1] for i in ls)),
                                    float(max(lines[i]['box'][2] for i in ls)), float(max(lines[i]['box'][3] for i in ls))]})
    return blocks


def _text_layout(frags, gray):
    """Макет страницы текстового PDF: строки из фрагментов слоя, расчерченные таблицы и рисунки
    по растру, абзацы в порядке чтения."""
    import numpy as np
    lines = _assemble_frags(frags)
    tables, pictures, marks = [], [], {}
    em = 10.0
    if lines:
        em = float(np.median([L['em'] for L in lines])) or 10.0
    if len(lines) >= 2:
        text_h = float(np.median([L['box'][3] - L['box'][1] for L in lines]))
        try:
            found, marks = _ruled_tables(gray, [L['box'] for L in lines], text_h)
            cuts = _rule_cuts(found, lines, em, frags)
            if cuts:                                       # текст соседних клеток слипся в строку — делим по линейке
                lines = _cut_lines(lines, cuts, frags)
                found, marks = _ruled_tables(gray, [L['box'] for L in lines], text_h)
            tables = found
        except Exception as e:                             # таблицы — только дополнение к строкам
            INDRA.setdefault('warnings', []).append(f'tables: {type(e).__name__}: {e}'[:200])
            tables, marks = [], {}
        try:
            pictures = _picture_regions(gray, [L['box'] for L in lines], [t['bbox'] for t in tables])
        except Exception as e:
            INDRA.setdefault('warnings', []).append(f'pictures: {type(e).__name__}: {e}'[:200])
    for L in lines:
        L['text'] = _line_text(L, frags)
    for k, t in marks.items():
        lines[k]['t'] = t
    return {'width': int(gray.shape[1]), 'height': int(gray.shape[0]),
            'lines': [{'box': [round(float(v), 1) for v in L['box']], 'em': round(float(L['em']), 2),
                       'bold': sum(1 for f in L['flags'] if f & 1) * 2 > len(L['flags']), 'italic': any(f & 2 for f in L['flags']),
                       'text': L['text'], **({'t': L['t']} if 't' in L else {})} for L in lines],
            'blocks': _reading_blocks(lines, tables, marks, em), 'tables': tables, 'pictures': pictures}


def layout_image_bytes(data):
    """/layout: растр страницы текстового PDF и фрагменты её текстового слоя → макет (без распознавания)."""
    import base64 as _b64
    import cv2
    import numpy as np
    req = json.loads(data.decode('utf-8'))
    img_b64 = str(req.get('image') or '').split(',', 1)[-1]
    gray = cv2.imdecode(np.frombuffer(_b64.b64decode(img_b64), np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise RuntimeError('Не удалось прочитать изображение')
    frags = [f for f in (req.get('frags') or []) if isinstance(f, (list, tuple)) and len(f) >= 4]
    res = _text_layout(frags, gray)
    res['ok'] = True
    return res


def _xywh(b):
    return [float(v) for v in (b if isinstance(b, (list, tuple)) else getattr(b, '__iter__', lambda: [])())][:4]


def ocr_image_bytes(data):
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError('Не удалось прочитать изображение')
    conv = load_indra()
    with OCR_LOCK:
        page, final, rot, skew = align_and_ocr(conv, img)
    lines = []
    gray = _to_gray(final)
    for l in (getattr(page, 'lines', None) or []):
        conf = getattr(l, 'conf', None)
        box = _xywh(getattr(l, 'box', []))
        item = {'box': box, 'text': str(getattr(l, 'text', '') or ''), 'conf': float(conf) if conf is not None else 1.0}
        if len(box) == 4 and box[2] > box[0] and box[3] > box[1]:
            ang, ih = _line_tilt(conv, gray, box)             # наклон строки и высота её чернила — для макета
            item.update(ang=round(float(ang), 2), ih=round(float(ih), 1))
        lines.append(item)
    if lines and max(x['conf'] for x in lines) <= 1.0:               # уверенность приводим к шкале 0–100
        try:
            _split_merged_lines(conv, gray, lines)
        except Exception as e:                                       # деление слитых строк — только улучшение
            INDRA.setdefault('warnings', []).append(f'split: {type(e).__name__}: {e}'[:200])
        for x in lines:
            x['conf'] *= 100.0
    tables = []
    hs = [x['box'][3] - x['box'][1] for x in lines if 'ih' in x]
    if len(lines) >= 2 and hs:
        try:                                                         # расчерченные таблицы: структура с линеек
            found, marks = _ruled_tables(gray, [x['box'] for x in lines], float(np.median(hs)))
            tables = found
            for k, t in marks.items():
                lines[k]['t'] = t
        except Exception as e:                                       # таблицы — только дополнение к строкам
            INDRA.setdefault('warnings', []).append(f'tables: {type(e).__name__}: {e}'[:200])
    pictures = []
    if len(lines) >= 2 and hs:
        try:                                                         # рисунки, фото, печати — нетекстовые области
            pictures = _picture_regions(gray, [x['box'] for x in lines], [t['bbox'] for t in tables])
        except Exception as e:
            INDRA.setdefault('warnings', []).append(f'pictures: {type(e).__name__}: {e}'[:200])
    blocks = []
    for b in (getattr(page, 'blocks', None) or []):
        get = (lambda k: b.get(k)) if isinstance(b, dict) else (lambda k: getattr(b, k, None))
        blocks.append({'label': str(get('label') or ''), 'bbox': _xywh(get('bbox') or []), 'text': str(get('text') or '')})
    out = {'ok': True, 'engine': 'indra', 'width': int(final.shape[1]), 'height': int(final.shape[0]),
           'rotation': rot, 'deskew': skew, 'aligned': None, 'lines': lines, 'blocks': blocks, 'tables': tables,
           'pictures': pictures,
           'text': str(getattr(page, 'text', '') or ''), 'markdown': str(getattr(page, 'markdown', '') or '')}
    if rot or skew:                                                  # клиент покажет/встроит уже выпрямленную картинку
        ok, buf = cv2.imencode('.jpg', final, [cv2.IMWRITE_JPEG_QUALITY, 92])
        if ok:
            out['aligned'] = base64.b64encode(buf.tobytes()).decode('ascii')
    return out


def check_indra():
    """python univerter_server.py --check-indra: ставит модель (при первом запуске) и распознаёт тестовую картинку."""
    if importlib.util.find_spec('indra_ocr') is None:
        print('✗ Пакет indra-ocr не установлен. Выполните: py install_indra.py')
        print('  (на Windows поддержка официально не заявлена авторами Indra — best-effort)')
        return 1
    import cv2
    import numpy as np
    img = np.full((220, 900, 3), 255, np.uint8)
    cv2.putText(img, 'Hello Indra 2024', (30, 140), cv2.FONT_HERSHEY_SIMPLEX, 3.0, (0, 0, 0), 6, cv2.LINE_AA)
    ok, buf = cv2.imencode('.png', img)
    print('Загружаю Indra (при первом запуске скачивается ~76 МБ весов — подождите)…', flush=True)
    try:
        res = ocr_image_bytes(buf.tobytes())
    except Exception as e:
        print(f'✗ Indra не запустилась: {type(e).__name__}: {e}')
        return 1
    text = ' | '.join(l['text'] for l in res['lines'])
    print(f'Распознано: {text!r}')
    if 'hello' in text.lower() or 'indra' in text.lower():
        print('✓ Indra работает.')
        return 0
    print('⚠ Indra запустилась, но тестовый текст не распознан — пришлите этот вывод.')
    return 2


class BadInput(Exception):
    """Файл не тот, за который себя выдаёт. Отдаём 422, а не 500."""


class Handler(BaseHTTPRequestHandler):
    server_version = 'UniverterLocal/1'

    def log_message(self, fmt, *args):
        if CFG['verbose']:
            sys.stderr.write(f'{self.address_string()} {fmt % args}\n')

    def _send(self, code, body=b'', ctype='application/json; charset=utf-8', extra=None):
        origin = self.headers.get('Origin')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        if origin and origin_ok(origin, self.headers):
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')
        self.send_header('Access-Control-Allow-Private-Network', 'true')
        self.send_header('Access-Control-Expose-Headers', 'X-Univerter-Warnings')
        self.send_header('Cache-Control', 'no-store')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode('utf-8'))

    def do_OPTIONS(self):
        if not origin_ok(self.headers.get('Origin'), self.headers):
            return self._json(403, {'error': 'origin not allowed'})
        self._send(204, b'', extra={
            'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
            'Access-Control-Max-Age': '600',
        })

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == '/health':
            return self._json(200, capabilities())
        name = STATIC.get(path)
        if name:
            f = WEB / name
            if not f.exists():
                return self._json(404, {'error': f'{name} не найден рядом со скриптом'})
            return self._send(200, f.read_bytes(), MIME.get(f.suffix, 'application/octet-stream'))
        if path.startswith('/vendor/'):                 # локальные библиотеки интерфейса
            name = path[len('/vendor/'):]
            # Строгий белый список имён: иначе 'C:secret.txt' проходит как drive-relative
            # путь (pathlib отбрасывает всё до сегмента с буквой диска) и уходит из vendor.
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 ._()-]{0,99}', name):
                return self._json(404, {'error': 'not found'})
            f = WEB / 'vendor' / name
            if not f.is_file():
                return self._json(404, {'error': 'not found'})
            return self._send(200, f.read_bytes(), MIME.get(f.suffix, 'application/octet-stream'))
        self._json(404, {'error': 'not found'})

    def _drain_body(self, length):
        """Дочитываем и выбрасываем тело запроса. Без этого ранний отказ (403/404/413)
        рвёт соединение во время загрузки — браузер вместо JSON-ошибки видит сетевой сбой."""
        try:
            remaining = min(int(length), 2 * MAX_BYTES)
        except (TypeError, ValueError):
            return
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def do_POST(self):
        try:
            declared = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            declared = 0
        if not origin_ok(self.headers.get('Origin'), self.headers):
            self._drain_body(declared)
            return self._json(403, {'error': 'origin not allowed'})
        url = urllib.parse.urlparse(self.path)
        if url.path not in ('/convert', '/ocr', '/layout'):
            self._drain_body(declared)
            return self._json(404, {'error': 'not found'})
        to = urllib.parse.parse_qs(url.query).get('to', [''])[0]
        if url.path == '/convert' and to not in ('pdf', 'docx'):   # у /ocr параметра to нет
            self._drain_body(declared)
            return self._json(400, {'error': 'неизвестное направление конвертации'})
        quality = urllib.parse.parse_qs(url.query).get('quality', ['high'])[0]
        if quality not in ('high', 'fast'):
            quality = 'high'
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            length = 0
        if length <= 0:
            return self._json(400, {'error': 'пустой запрос: нужен файл в теле'})
        if length > MAX_BYTES:
            self._drain_body(length)
            return self._json(413, {'error': f'файл больше {MAX_BYTES // 1048576} МБ'})

        td = tempfile.mkdtemp(prefix='univerter_req_')
        try:
            src = Path(td) / ('input.json' if url.path == '/layout' else 'input.docx' if to == 'pdf' else 'input.pdf')
            remaining = length
            with open(src, 'wb') as f:                    # пишем на диск потоком, а не держим 300 МБ в RAM
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
            if remaining:
                return self._json(400, {'error': 'загрузка прервана: получено меньше заявленного размера'})

            if url.path == '/layout':                     # макет текстового слоя: растр + фрагменты, без распознавания
                try:
                    return self._json(200, layout_image_bytes(src.read_bytes()))
                except Exception as e:
                    return self._json(400, {'error': f'{type(e).__name__}: {e}'[:400], 'code': 'bad_request'})

            if url.path == '/ocr':
                if importlib.util.find_spec('indra_ocr') is None:
                    return self._json(503, {
                        'error': 'Indra не установлена. Выполните: py install_indra.py',
                        'code': 'indra_missing',
                        'hint': 'После установки перезапустите univerter_server.py. На Windows поддержка best-effort.'
                    })
                try:
                    return self._json(200, ocr_image_bytes(src.read_bytes()))
                except Exception as e:
                    err = f'{type(e).__name__}: {e}'
                    hint = 'Запустите: py univerter_server.py --check-indra и пришлите полный вывод.'
                    if 'onnx' in err.lower() or 'cuda' in err.lower() or 'dll' in err.lower():
                        hint += ' На Windows часто помогает установка Visual C++ Redistributable или использование Linux/macOS.'
                    return self._json(500, {
                        'error': err[:400],
                        'code': 'indra_failed',
                        'hint': hint
                    })

            try:
                body, log = convert(to, src, quality=quality)
            except BadInput as e:
                return self._json(422, {'error': str(e)[:400], 'code': 'bad_input'})
            except Exception as e:
                return self._json(500, {'error': str(e)[:400]})
        finally:
            shutil.rmtree(td, ignore_errors=True)

        warn = urllib.parse.quote(json.dumps(log, ensure_ascii=False)[:5900])   # режем ДО quoting: иначе можно разрезать %XX-последовательность
        ctype = 'application/pdf' if to == 'pdf' else \
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        self._send(200, body, ctype, extra={'X-Univerter-Warnings': warn})


class Server(ThreadingHTTPServer):
    """На Windows SO_REUSEADDR позволяет двум программам занять один порт — тогда запросы
    уходят чужому процессу (в браузере: ERR_EMPTY_RESPONSE). Запрещаем это."""
    allow_reuse_address = (os.name != 'nt')
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def self_check(port):
    """Python-запрос к самому себе (в обход прокси браузера): отвечает ли именно наш сервис."""
    url = f'http://127.0.0.1:{port}/health'
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=5) as r:
            ok = json.loads(r.read().decode('utf-8')).get('ok') is True
        print('Самопроверка: сервис отвечает ✓' if ok else
              '⚠ Самопроверка: на порту отвечает НЕ Univerter — порт занят другой программой. Запустите с --port 8766',
              flush=True)
    except Exception as e:
        print(f'⚠ Самопроверка не прошла ({e}). Порт, вероятно, занят другой программой или блокируется '
              f'антивирусом. Запустите с --port 8766', flush=True)


def main():
    # Консоль Windows (cp866/cp1251) может не уметь выводить ✓/✗ — не даём сервису упасть из-за этого
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors='replace')
        except Exception:
            pass
    ap = argparse.ArgumentParser(description='Локальный движок Univerter (LibreOffice + pdf2docx)')
    ap.add_argument('--port', type=int, default=8765)
    ap.add_argument('--host', default='127.0.0.1', help='адрес привязки (0.0.0.0 — доступ с других машин)')
    ap.add_argument('--soffice', help='путь к soffice, если его нет в PATH')
    ap.add_argument('--timeout', type=int, default=180, help='таймаут LibreOffice на файл, с')
    ap.add_argument('--allow-origin', action='append', default=[],
                    help='дополнительный разрешённый origin (если страница Univerter открыта не локально)')
    ap.add_argument('--open', action='store_true', help='открыть Univerter в браузере')
    ap.add_argument('--verbose', action='store_true', help='печатать каждый запрос (диагностика)')
    ap.add_argument('--check-indra', action='store_true', help='проверить установку Indra (скачает модель при первом запуске) и выйти')
    a = ap.parse_args()

    if a.check_indra:
        raise SystemExit(check_indra())
    CFG['soffice'] = fid.find_soffice(a.soffice)
    CFG['timeout'] = a.timeout
    CFG['extra_origins'] = a.allow_origin
    CFG['verbose'] = a.verbose
    caps = capabilities()

    try:
        srv = Server((a.host, a.port), Handler)
    except OSError as e:
        raise SystemExit(f'Не удалось занять порт {a.port}: {e}')

    url = f'http://127.0.0.1:{a.port}/' if a.host in ('127.0.0.1', 'localhost') else f'http://{a.host}:{a.port}/'
    print(f'Univerter local engine: {url}', flush=True)
    print(f'  DOCX -> PDF (LibreOffice): {"✓ " + CFG["soffice"] if caps["soffice"] else "✗ LibreOffice не найден"}')
    print(f'  PDF -> DOCX (pdf2docx):    {"✓" if caps["pdf2docx"] else "⏳ ставится в фоне (pip)"}')
    print(f'  OCR (Indra):               {"✓ установлена (модель загружается в фоне)" if caps["indra"] else "⏳ ставится в фоне (pip), после скачаются веса"}', flush=True)
    print('Окно не закрывайте, пока работаете в Univerter. Остановить: Ctrl+C', flush=True)
    threading.Thread(target=ensure_packages, daemon=True, name='autoinstall').start()
    threading.Timer(0.5, self_check, args=(a.port,)).start()
    if a.open:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\nОстановлено')


if __name__ == '__main__':
    main()
