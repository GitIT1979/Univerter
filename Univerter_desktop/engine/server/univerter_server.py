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
    return _rotate_about(img, deg)[0]


def _rotate_about(img, deg):
    """То же, второй результат — обратное преобразование: рамки с повёрнутой картинки пересчитываются в исходную."""
    import cv2
    h, w = img.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), deg, 1.0)
    cos, sin = abs(m[0, 0]), abs(m[0, 1])
    nw, nh = int(h * sin + w * cos), int(h * cos + w * sin)
    m[0, 2] += nw / 2 - w / 2
    m[1, 2] += nh / 2 - h / 2
    return cv2.warpAffine(img, m, (nw, nh), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE), cv2.invertAffineTransform(m)


def _page_angles(page):
    return float(getattr(page, 'rotation', 0) or 0) % 360, float(getattr(page, 'skew', 0) or 0)


def _aligned(rot, skew, base_skew):
    return min(rot, 360 - rot) < 1 and abs(skew) < max(0.7, abs(base_skew) * 0.4)


def align_and_ocr(conv, img):
    """Распознаёт страницу. Если Indra сообщает поворот/наклон, приводит картинку к прямому виду САМИ
    и распознаёт заново: так рамки строк гарантированно лежат на возвращаемом изображении, и не нужно
    угадывать, в какую сторону и в какой системе координат Indra считает угол. Возвращает
    (page, img, повернуто_по_часовой, наклон_исправлен, выровнена_по_строкам)."""
    page = conv.ocr(_to_gray(img))
    rot, skew = _page_angles(page)
    if _aligned(rot, skew, 0):
        lev = _level_page(conv, img, page)
        if lev:
            (n0, k0), (n1, k1) = _read_score(page), _read_score(lev[0])
            if k1 >= k0 + LEVEL_MIN_GAIN or n1 >= n0 + 2 and k1 >= k0:   # выровненный лист прочитан полнее: строк и букв больше
                return lev[0], lev[1], 0, 0.0, True
        return page, img, 0, 0.0, False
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
                return pg, cand, r, s, False
    return page, img, 0, 0.0, False                                # подтвердить систему координат не удалось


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


def _ruled_tables(gray, line_boxes, text_h, inside=()):
    """Расчерченные таблицы страницы: [{'bbox', 'cols' (доли ширины), 'boxed' (есть боковые рамки),
    'rows' ([{'h', 'thick', 'cells': [{'c', 'span', 'lines'}]}])}], {строка: номер таблицы}.
    inside — рамки картинок страницы: таблица, лежащая в такой рамке, — линии на фото, а не таблица."""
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
    tables, marks, frames = [], {}, []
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

        hmask = None                                 # маска длинных горизонталей: по ней линейка ищется у самой строки

        def rule_y(seg, x):
            """Линейка изогнута (кулёр листа, перспектива): прямой отрезок — лишь её хорда, и у края таблицы настоящая
            линейка на десяток пикселей выше или ниже хорды (номер «14» попадал в строку 13). Здесь — положение
            линейки возле точки x по маске чернила; не нашлась — хорда."""
            nonlocal hmask
            y0 = _y_at(seg, x)
            kx = max(20, W // 50)
            xa = int(x) - kx // 2
            if xa < 0 or xa + kx > W:
                return y0
            if hmask is None:
                hmask = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (kx, 1)))
            ya = max(0, int(y0) - int(0.8 * text_h))
            win = hmask[ya:int(y0) + int(0.8 * text_h) + 1, xa:xa + kx]
            rows = np.nonzero(win.sum(axis=1) >= 0.6 * kx)[0]
            if not len(rows):
                return y0
            return float(ya + int(rows[np.argmin(np.abs(ya + rows - y0))])) + 0.5

        def traced(seg):
            """Линейка, какой она видна на листе: ломаная по маске чернила. С чернила снимается именно она —
            иначе край изогнутой линейки остаётся кусочком, который выходит рисунком в клетке."""
            kx = max(20, W // 50)
            step = max(4, kx // 2)
            pts = [(min(float(x), float(seg[2])), rule_y(seg, min(float(x), float(seg[2])))) for x in np.arange(seg[0], seg[2] + step, step)]
            return [[float(pts[i][0]), float(pts[i][1]), float(pts[i + 1][0]), float(pts[i + 1][1]), float(seg[4])]
                    for i in range(len(pts) - 1) if pts[i + 1][0] > pts[i][0]]

        def in_band(k, top, bot):
            x0, y0, x1, y1 = line_boxes[k]
            c = (x0 + x1) / 2, (y0 + y1) / 2
            return rule_y(top, c[0]) <= c[1] <= rule_y(bot, c[0])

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
                return (full[0][0], full[0][2]) if full else (float(X0), float(X1))   # цельных линеек нет — края кончаются там же, где строки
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
            # вертикаль таблицы кончается у её линеек; линия, уходящая далеко за таблицу, — просвечивающая
            # линейка оборота или сгиб листа (ведомость: 8 колонок вместо 6). Правило не мешает линейкам
            # журнала, продолжающимся ниже последней строки
            # таблица в рамке: её вертикали кончаются у верхней и нижней линеек, — ушедшие дальше (на две строки)
            # линии просвечивают с оборота; без рамки (журнал) линейки продолжаются и ниже последней строки
            over = max(0.3 * (Y1 - Y0), 3.0 * max(band_h(b) for b in keep)) if not (left and right) \
                else max(1.5 * text_h, 0.1 * (Y1 - Y0))
            for v in vsegs:
                if (xl + 0.03 * (xr - xl) < _x_at(v, ym) < xr - 0.03 * (xr - xl)
                        and v[1] <= _y_at(top, v[0]) + 0.3 * text_h and v[3] >= _y_at(bot, v[2]) - 0.3 * text_h
                        and v[1] >= Y0 - over and v[3] <= Y1 + over):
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
                yt, yb = rule_y(top, cx), rule_y(bot, cx)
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
        if cols == 1 and len(rows) == 1:          # одиночная рамка: с текстом или с боковинами — таблица 1×1
            box_area = (X1 - X0) * (Y1 - Y0)      # («Утверждаю», поле бланка, место для печати); рамка вокруг
            if box_area >= 0.5 * W * H:           # всего листа таблицей не бывает — это граница страницы
                if left and right:
                    frames.append([float(v) for v in (X0, Y0, X1, Y1)])
                continue
            if not (filled or (left and right)):
                continue
        if not (left and right) and cols < 2 and len(rows) < 3 and med < 3 * text_w:
            continue                               # линейка-другая без текста: подчёркивание, линия бланка
        if cols < 2 and len(rows) < 3 and not filled:
            continue
        if inside and any(max(0.0, min(X1, im[2]) - max(X0, im[0])) * max(0.0, min(Y1, im[3]) - max(Y0, im[1])) >= 0.6 * (X1 - X0) * (Y1 - Y0) for im in inside):
            continue                               # «таблица» внутри картинки — линии на фото (окна, полосы): это рисунок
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
        seen = []                                 # линейки таблицы, какие видны: по ним с чернила снимается при поиске рисунков
        for b_top, b_bot in rows:
            for seg in (b_top[0], b_top[1], b_bot[0]):
                if not any(seg is q for q in seen):
                    seen.append(seg)
        # с чернила снимается хорда линейки (как раньше — по ней устойчиво чистится край листа у ведомостей);
        # след изогнутой линейки («trace», только где он отходит от хорды) нужен, чтобы узнать её остаток в клетке
        hr = [seg for seg in seen]
        tr = [piece for seg in seen for piece in traced(seg)
              if abs(_y_at(seg, (piece[0] + piece[2]) / 2) - (piece[1] + piece[3]) / 2) > 1.5]
        vr = [v for v in vsegs if X0 - 0.6 * text_h <= (v[0] + v[2]) / 2 <= X1 + 0.6 * text_h
              and Y0 - 0.6 * text_h <= (v[1] + v[3]) / 2 <= Y1 + 0.6 * text_h]
        tables.append({'bbox': [round(float(v), 1) for v in (X0, Y0, X1, Y1)],
                       'cols': [round(edges_f[i + 1] - edges_f[i], 4) for i in range(cols)],
                       'boxed': bool(left and right), 'rows': out_rows,
                       'rules': [[float(v) for v in seg[:5]] for seg in hr + vr],
                       'trace': [[float(v) for v in seg[:5]] for seg in tr]})
    return tables, marks, frames


def _text_height(lines):
    """Высота строки страницы: по уверенно прочитанным строкам — рамки почерка и обрывков выше и шире."""
    hs = [x['box'][3] - x['box'][1] for x in lines if 'ih' in x and float(x.get('conf', 0) or 0) >= 60]
    if not hs:
        hs = [x['box'][3] - x['box'][1] for x in lines if 'ih' in x]
    return float(sorted(hs)[len(hs) // 2]) if hs else 0.0


def _is_text(line):
    """Строка, которая уйдёт в документ текстом: уверенно прочитанная либо с содержательным словом/числом.
    Обрывки («I no e», «ao ou») текстом не бывают — им место в рисунке."""
    t = str(line.get('text') or '').strip()
    if not t or float(line.get('conf', 0) or 0) < 45:
        return False
    if float(line.get('conf', 0) or 0) >= 70:
        return True
    return any((len(w) >= 4 and any(ch.isalpha() for ch in w)) or sum(ch.isdigit() for ch in w) >= 2 for w in t.split())


def _page_graphics(gray, lines, rules, text_h, color=None, tables=(), protect=()):
    """Всё, что на странице не текст и не линейки таблиц, — рисунок: фото, печать, подпись, почерк, схема.
    Это дополнение к тексту, а не отбор по порогам: неопознанное чернило никуда не пропадает.
    lines — строки, которые уйдут в документ текстом (их рамки вычищаются из чернила; 'i' — номер строки);
    rules — отрезки линеек таблиц [[x0, y0, x1, y1, толщина]]; color — страница в цвете (синяя ручка и печать
    узнаются по насыщенности, а не по темноте); tables — рамки распознанных таблиц.
    Возвращает (boxes, embed, frame): boxes — [[x0, y0, x1, y1, 'thin' | 'blob']] в пикселях страницы;
    embed — номера строк, которым место внутри рисунка (подписи в рамках схемы, текст в сетке линеек):
    иначе рисунок с ними продублировал бы текст; frame — рамка, идущая вокруг всего листа, или None;
    protect — рамки всех строк страницы: край листа вырезается так, чтобы их не задеть;
    shades — [[x0, y0, x1, y1, тон], ...]: ровная серая заливка (шапка и полосы таблицы, выделение абзаца) —
    клетки таблицы приходят прямоугольниками клетки, тон — яркость относительно бумаги."""
    import cv2
    import numpy as np
    H, W = gray.shape
    k = min(1.0, 1400.0 / max(H, W))
    # уменьшаем с сохранением самого тёмного пикселя из каждых четырёх: тонкий штрих ручки не растворяется в фоне
    small = gray if k >= 1 else cv2.resize(cv2.erode(gray, np.ones((2, 2), np.uint8)) if k < 0.8 else gray,
                                          (max(1, round(W * k)), max(1, round(H * k))), interpolation=cv2.INTER_AREA)
    h, w = small.shape
    lh = max(4.0, text_h * k)                      # высота строки в пикселях рабочей копии
    page = float(w * h)
    lboxes = [[int(round(v * k)) for v in L['box']] for L in lines]
    # зона текста страницы: по ней узнаём, что выходит за кадр — край листа, стол, пальцы, а не рисунок документа
    hull = None
    if lboxes or rules:
        pts = [(qx, qy) for q in lboxes for qx, qy in ((q[0], q[1]), (q[2], q[3]))]
        pts += [(int(round(seg[i] * k)), int(round(seg[i + 1] * k))) for seg in rules for i in (0, 2)]
        hull = [int(max(0, min(p[0] for p in pts) - lh)), int(max(0, min(p[1] for p in pts) - lh)),
                int(min(w, max(p[0] for p in pts) + lh)), int(min(h, max(p[1] for p in pts) + lh))]
    # зона текста без полей: линейка документа всегда внутри неё, край листа — за ней
    tight = [int(max(0, min(q[0] for q in lboxes) - 0.3 * lh)), int(max(0, min(q[1] for q in lboxes) - 0.3 * lh)),
             int(min(w, max(q[2] for q in lboxes) + 0.3 * lh)), int(min(h, max(q[3] for q in lboxes) + 0.3 * lh))] if lboxes else None
    # текст занимает почти весь кадр (скан, страница PDF): за его рамкой листа нет, окружения и края не бывает
    full_frame = bool(tight and tight[2] - tight[0] >= 0.92 * w and tight[3] - tight[1] >= 0.9 * h)
    zone = small[hull[1]:hull[3], hull[0]:hull[2]] if hull else small
    paper = float(np.percentile(zone, 90)) if zone.size else 255.0
    paper = paper or 255.0
    # страница ли это. Обычно видно по числу строк; на странице с фото и схемами уверенных строк бывает меньше пяти —
    # тогда признак листа — бумага: большая часть кадра светлее трёх четвертей уровня бумаги, и распознано
    # хотя бы пять рамок строк. Без этого стол и край листа вокруг такой страницы остаются «рисунками»
    n_boxes = max(len(lboxes), len(protect))
    doc_page = bool(hull and (hull[2] - hull[0]) * (hull[3] - hull[1]) >= 0.2 * page
                    and (len(lboxes) >= 5 or (n_boxes >= 5 and float(np.mean(small >= 0.75 * paper)) >= 0.5)))
    # цветные чернила: насыщенность заметно выше бумажной (синяя ручка, фиолетовая печать — даже светлые)
    if color is not None and color.ndim == 3:
        col = cv2.resize(color, (w, h), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(col, cv2.COLOR_BGR2HSV)
        sat = hsv[:, :, 1].astype(np.float32)
        paper_sat = float(np.median(sat[hull[1]:hull[3], hull[0]:hull[2]])) if hull else float(np.median(sat))
        colored = (sat >= max(55.0, paper_sat + 40)).astype(np.uint8) * 255
        brown = (colored > 0) & (hsv[:, :, 0] >= 7) & (hsv[:, :, 0] <= 30)   # рыжий и коричневый тон
    else:
        colored = np.zeros((h, w), np.uint8)
        brown = np.zeros((h, w), bool)

    def in_zone(x, y, bw, bh, lab_img, label, zone):
        """Доля пикселей объекта (метка label в lab_img, рамка x, y, bw, bh), лежащих внутри прямоугольника zone."""
        if not zone:
            return 0
        sx0, sy0, sx1, sy1 = max(0, zone[0] - x), max(0, zone[1] - y), min(bw, zone[2] - x), min(bh, zone[3] - y)
        if sx1 <= sx0 or sy1 <= sy0:
            return 0
        return int(np.count_nonzero(lab_img[y + sy0:y + sy1, x + sx0:x + sx1] == label))

    # фон — уровень бумаги рядом: замыкание окном в три строки убирает текст и штрихи, но следует за тенью;
    # чернило — темнее фона на 16% (штрих ручки, печать), либо совсем тёмное (недра фото), либо цветное
    ks = max(9, int(round(6 * lh)) | 1)
    # белые участки фото ярче бумаги: чтобы они не поднимали фон соседней бумаги (и она не стала чернилом),
    # яркость перед замыканием обрезаем по уровню бумаги
    bg = cv2.morphologyEx(cv2.min(small, int(min(255, 1.05 * paper))), cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (ks, ks)))
    ink = ((small < bg * 0.84) | (small < 0.6 * paper) | (colored > 0)).astype(np.uint8) * 255
    # окружение листа: всё тёмное, соединённое с краем кадра и не относящееся к тексту страницы (стол, пальцы,
    # край листа, крышка сканера), вместе с приставшей к нему тенью — из чернила убирается
    junk = np.zeros((h, w), np.uint8)               # убранное окружение листа: к нему липнут щепки (пружина, дырокол)
    if doc_page and not full_frame:
        # небумага: явно тёмное (стол, крышка сканера) либо темнее своего окружения (окно в 8% стороны кадра) —
        # пальцы, край листа, тень. Неровная освещённость листа окружением не становится и со столом не сливается
        bs = max(9, int(round(0.08 * max(w, h))) | 1)
        bgl = cv2.morphologyEx(small, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (bs, bs)))
        core = (((small < 0.62 * paper) | ((small < 0.88 * paper) & (small < 0.9 * bgl))).astype(np.uint8) * 255)
        kc = max(1, int(0.5 * lh))
        core = cv2.morphologyEx(core, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * kc + 1, 2 * kc + 1)))
        ns, slab, sst, _ = cv2.connectedComponentsWithStats(core, connectivity=8)
        around = np.zeros((h, w), np.uint8)
        for i in range(1, ns):
            x, y, bw, bh, area = (int(v) for v in sst[i])
            if (x <= 0 or y <= 0 or x + bw >= w or y + bh >= h) and in_zone(x, y, bw, bh, slab, i, hull) < 0.5 * area:
                around[slab == i] = 255            # тень по самому листу большей частью лежит в зоне текста — его не трогаем
        if color is not None and color.ndim == 3:
            # пальцы, держащие лист: светлую кожу насыщенность считает чернилом. Кожа — тело пальца, если оно тянется
            # от рамки кадра и лежит в основном вне текста страницы; штрихи под ним остаются, как под тенью
            ycc = cv2.cvtColor(col, cv2.COLOR_BGR2YCrCb)
            skin = ((ycc[:, :, 1] >= 133) & (ycc[:, :, 1] <= 173) & (ycc[:, :, 2] >= 77) & (ycc[:, :, 2] <= 127)
                    & (ycc[:, :, 0] >= 70) & (sat >= max(35.0, paper_sat + 25))).astype(np.uint8) * 255
            rk = max(1, int(round(0.6 * lh)))
            skin = cv2.morphologyEx(skin, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * rk + 1, 2 * rk + 1)))
            if skin.any():
                nf, flab, fst, _ = cv2.connectedComponentsWithStats(skin | core, connectivity=8)
                for i in range(1, nf):
                    x, y, bw, bh, area = (int(v) for v in fst[i])
                    if (x <= 0 or y <= 0 or x + bw >= w or y + bh >= h) and in_zone(x, y, bw, bh, flab, i, hull) < 0.5 * area:
                        around[(flab == i) & (skin > 0)] = 255
        if around.any():
            grow = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
            lighter = (small < 0.93 * paper).astype(np.uint8) * 255
            for _ in range(15):                      # тень шириной до полутора строк вместе с окружением
                around = cv2.dilate(around, grow) & lighter
            around = cv2.dilate(around, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * kc + 1, 2 * kc + 1)))
            # тонкие штрихи под тенью, пальцем или столом (текст, подпись, печать) остаются: убирается только толща
            rs = max(1, int(round(0.2 * lh)))
            thick0 = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * rs + 1, 2 * rs + 1)))
            strokes = cv2.bitwise_and(ink, cv2.bitwise_not(cv2.dilate(thick0, np.ones((3, 3), np.uint8))))
            ink[(around > 0) & (strokes == 0)] = 0
            junk[(around > 0) & (strokes == 0)] = 255
    pad = int(0.3 * lh) + 2
    for a, b, c, d in lboxes:
        ink[max(0, b - pad):min(h, d + pad + 1), max(0, a - pad):min(w, c + pad + 1)] = 0
    for seg in rules:
        a, b = (int(round(seg[0] * k)), int(round(seg[1] * k))), (int(round(seg[2] * k)), int(round(seg[3] * k)))
        cv2.line(ink, a, b, 0, max(1, int(seg[4] * k)) + 2 * pad)
    r = max(1, int(round(0.3 * lh)))
    work = cv2.dilate(ink, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1)))
    keep = np.ones((h, w), np.uint8)                 # строки: их нельзя задеть, вырезая край листа
    for a, b, c, d in [[int(round(v * k)) for v in bx] for bx in protect]:
        keep[max(0, b):min(h, d), max(0, a):min(w, c)] = 0
    sb = cv2.blur(small, (5, 5))
    if doc_page:
        nb = max(2, int(round(0.015 * max(w, h))))
        # сторона кадра, за которой не бумага (стол, крышка сканера): только у такой стороны бывает окружение листа
        rough = [float(np.median(v)) < 0.75 * paper for v in (small[:nb], small[-nb:], small[:, :nb], small[:, -nb:])]

        def side_ok(top, bottom, left, right):
            """Кластер упирается в рамку стороной, за которой не бумага, а текст страницы до неё не доходит."""
            return ((top and rough[0] and hull[1] >= 2 * lh) or (bottom and rough[1] and hull[3] <= h - 2 * lh)
                    or (left and rough[2] and hull[0] >= 2 * lh) or (right and rough[3] and hull[2] <= w - 2 * lh))

        for _ in range(2):
            n, lab, st, _ = cv2.connectedComponentsWithStats(work, connectivity=8)
            cands, inner = [], set()
            for i in range(1, n):
                x, y, bw, bh, area = (int(v) for v in st[i])
                out = in_zone(x, y, bw, bh, lab, i, hull) < 0.5 * area
                if x <= 0 or y <= 0 or x + bw >= w or y + bh >= h or out:
                    cands.append(i)                  # чернило по краю кадра или вне текста страницы
                    if not out:
                        inner.add(i)                 # тело большей частью в зоне текста: внутри него режутся только тонкие полосы
            if cands:
                # край листа — прямые длинные полосы (тень вдоль края, крышка сканера, пружина) — вырезается
                # по отдельным прямым, с чем бы они ни срослись: печать и подпись у самого края листа остаются.
                # Полоса — край листа, если доходит до рамки кадра либо за ней сразу не-бумага (стол, тень).
                # Линейка документа (подчёркивание, линия таблицы) имеет с обеих сторон бумагу и не трогается.
                mask = cv2.dilate(np.isin(lab, cands).astype(np.uint8) * 255, np.ones((3, 3), np.uint8))
                m2 = (cv2.resize(mask, (max(1, w // 2), max(1, h // 2)), interpolation=cv2.INTER_AREA) > 0).astype(np.uint8) * 255
                L2 = max(12, int(round(0.045 * max(w, h))))
                segs = cv2.HoughLinesP(m2, 1, np.pi / 360, threshold=L2 // 2, minLineLength=L2, maxLineGap=max(2, int(round(0.15 * lh))))
                on, cut = mask > 0, np.zeros((h, w), np.uint8)
                K = int(round(2.5 * lh))
                ks = np.arange(1, K + 1)
                for sx1, sy1, sx2, sy2 in (np.asarray(segs).reshape(-1, 4) if segs is not None else ()):
                    x1, y1, x2, y2 = int(sx1) * 2, int(sy1) * 2, int(sx2) * 2, int(sy2) * 2
                    ln = float(np.hypot(x2 - x1, y2 - y1))
                    if ln < 2:
                        continue
                    dx, dy = (x2 - x1) / ln, (y2 - y1) / ln
                    nx, ny = -dy, dx
                    fs = np.arange(0.02, 0.98, 3.0 / ln)
                    px, py = x1 + (x2 - x1) * fs, y1 + (y2 - y1) * fs
                    ext, luma = [], []
                    for sgn in (-1, 1):
                        qx = np.clip(np.round(px[:, None] + nx * ks[None, :] * sgn).astype(np.int64), 0, w - 1)
                        qy = np.clip(np.round(py[:, None] + ny * ks[None, :] * sgn).astype(np.int64), 0, h - 1)
                        hit = on[qy, qx]
                        ext.append(np.where(hit.all(axis=1), K, np.argmin(hit, axis=1) + 1))   # толщина полосы от линии
                        dist = ext[-1] + int(round(0.5 * lh))
                        qx = np.round(px + nx * dist * sgn).astype(np.int64)
                        qy = np.round(py + ny * dist * sgn).astype(np.int64)
                        inside = (qx >= 0) & (qx < w) & (qy >= 0) & (qy < h)
                        luma.append(np.where(inside, sb[np.clip(qy, 0, h - 1), np.clip(qx, 0, w - 1)], 0.0))
                    border = min(x1, x2) <= 3 or min(y1, y2) <= 3 or max(x1, x2) >= w - 4 or max(y1, y2) >= h - 4
                    dark = max(float(np.mean(v < 0.8 * paper)) for v in luma) >= 0.5
                    in_zone_pts = float(np.mean((px >= tight[0]) & (px < tight[2]) & (py >= tight[1]) & (py < tight[3]))) if tight else 1.0
                    if not (border or dark or in_zone_pts < 0.2):
                        continue                         # линейка внутри зоны текста — часть документа
                    cap = int(round(1.5 * lh))
                    e0, e1 = int(np.median(ext[0])), int(np.median(ext[1]))
                    mx, my = int(np.clip(round((x1 + x2) / 2), 0, w - 1)), int(np.clip(round((y1 + y2) / 2), 0, h - 1))
                    body = int(lab[my, mx]) or int(lab[max(0, my - 2):my + 3, max(0, mx - 2):mx + 3].max())
                    if body in inner and max(e0, e1) >= cap:
                        continue                         # прямая в толще тела (шапка-баннер, фото у края кадра) — не край листа
                    a = min(cap, e0 + 1)
                    b = min(cap, e1 + 1)
                    e = int(round(0.6 * lh))
                    sx, sy, ex, ey = x1 - dx * e, y1 - dy * e, x2 + dx * e, y2 + dy * e
                    poly = np.array([[sx - nx * a, sy - ny * a], [ex - nx * a, ey - ny * a],
                                     [ex + nx * b, ey + ny * b], [sx + nx * b, sy + ny * b]], np.int32)
                    if not (border or dark):
                        # полоса целиком вне зоны текста (край листа, поля): срезается, если под неё не попала строка
                        pm = np.zeros((h, w), np.uint8)
                        cv2.fillConvexPoly(pm, poly, 1)
                        if np.count_nonzero(pm & (keep == 0)) > 0.25 * max(1, np.count_nonzero(pm)):
                            continue
                    cv2.fillConvexPoly(cut, poly, 255)
                work[(cut > 0) & (keep > 0)] = 0
                junk[cut > 0] = 255
                n, lab, st, _ = cv2.connectedComponentsWithStats(work, connectivity=8)
            thin_sur, heavy = [], []
            for i in range(1, n):
                x, y, bw, bh, area = (int(v) for v in st[i])
                thin = min(bw, bh) <= 1.2 * lh
                top, bottom, left, right = y <= 0, y + bh >= h, x <= 0, x + bw >= w
                on_edge = top or bottom or left or right
                if on_edge and (thin or side_ok(top, bottom, left, right)):
                    if in_zone(x, y, bw, bh, lab, i, hull) < 0.5 * area:
                        if thin:
                            thin_sur.append(i)          # тонкая полоса (край листа, его тень) — целиком
                        elif not full_frame:
                            heavy.append(i)             # крупное поле (стол, пальцы) — только толстой частью,
                                                            # чтобы сросшиеся с ним подпись и печать остались
                elif thin and max(bw, bh) >= 0.12 * max(w, h) and in_zone(x, y, bw, bh, lab, i, tight) < 0.2 * area:
                    thin_sur.append(i)                  # длинная тонкая линия вдоль полей — тень края листа, не линия документа
            if thin_sur:
                gone = np.isin(lab, thin_sur)
                work[gone] = 0
                junk[gone] = 255
            if heavy:
                m = np.isin(lab, heavy).astype(np.uint8) * 255
                thick = cv2.morphologyEx(m, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * int(round(1.5 * lh)) + 1,) * 2))
                work[cv2.dilate(thick, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * (r + 1) + 1,) * 2)) > 0] = 0
                junk[cv2.dilate(thick, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * (r + 1) + 1,) * 2)) > 0] = 255
            if not thin_sur and not heavy:
                break
    # близкие штрихи — один предмет (буквы почерка, части рисунка); строки форм на расстоянии шага — разные
    junk_near = cv2.dilate(junk, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * int(lh) + 1, 2 * int(lh) + 1)))
    r2 = max(r, int(round(0.5 * lh)))
    work2 = cv2.dilate(work, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r2 + 1, 2 * r2 + 1)))
    n2, lab2, st2, _ = cv2.connectedComponentsWithStats(work2, connectivity=8)
    if n2 <= 1:
        return [], set(), None, []
    # фон снимка (тень, стол, соседний лист), сросшийся с линейками таблицы в одно поле на весь лист, сам по себе не рисунок:
    # рисунками в нём остаются тёмные и цветные предметы (печать, подпись, фото), светлое же поле убирается
    for c in range(1, n2):
        x, y, bw, bh, area = (int(v) for v in st2[c][:5])
        if not (bw >= 0.8 * w and bh >= 0.8 * h and area <= 0.35 * max(1, bw * bh) and (x <= 0 or y <= 0 or x + bw >= w or y + bh >= h)):
            continue
        solid_px = (lab2 == c) & ((small < 0.78 * bg) | (colored > 0))
        lab2[lab2 == c] = 0
        n3, lab3, st3, _ = cv2.connectedComponentsWithStats(solid_px.astype(np.uint8), connectivity=8)
        for j in range(1, n3):
            if st3[j][4] >= max(12, 0.3 * lh * lh):
                lab2[lab3 == j] = n2
                n2 += 1
    ys, xs = np.nonzero(ink)
    cl = lab2[ys, xs]
    keep = cl > 0
    ys, xs, cl = ys[keep], xs[keep], cl[keep]
    cnt = np.bincount(cl, minlength=n2)
    solid = np.bincount(cl, weights=((small[ys, xs] < 0.86 * bg[ys, xs]) | (colored[ys, xs] > 0)).astype(np.float64), minlength=n2)
    lsum = np.bincount(cl, weights=small[ys, xs].astype(np.float64), minlength=n2)
    l2sum = np.bincount(cl, weights=small[ys, xs].astype(np.float64) ** 2, minlength=n2)
    darkn = np.bincount(cl, weights=(small[ys, xs] < 0.6 * paper).astype(np.float64), minlength=n2)
    coln = np.bincount(cl, weights=(colored[ys, xs] > 0).astype(np.float64), minlength=n2)
    brown_n = np.bincount(cl, weights=brown[ys, xs].astype(np.float64), minlength=n2)
    x0 = np.full(n2, w, np.int64); np.minimum.at(x0, cl, xs)
    x1 = np.zeros(n2, np.int64); np.maximum.at(x1, cl, xs + 1)
    y0 = np.full(n2, h, np.int64); np.minimum.at(y0, cl, ys)
    y1 = np.zeros(n2, np.int64); np.maximum.at(y1, cl, ys + 1)
    tboxes = [[int(round(v * k)) for v in t['bbox']] for t in tables]

    def in_table(a, b, c, d, share=0.7):
        for (ta, tb, tc, td) in tboxes:
            inter = max(0, min(c, tc) - max(a, ta)) * max(0, min(d, td) - max(b, tb))
            if inter >= share * max(1, (c - a) * (d - b)):
                return True
        return False

    pboxes = [[int(round(v * k)) for v in bx] for bx in protect]   # рамки всех строк страницы в рабочей копии
    # таблица на весь лист (ведомость): сбоку от неё в кадре — окружение
    wide = max([tb for tb in tboxes if tb[2] - tb[0] >= 0.3 * w and tb[3] - tb[1] >= 0.5 * h],
               key=lambda q: (q[2] - q[0]) * (q[3] - q[1]), default=None)
    final, shades = [], []
    for c in range(1, n2):
        if not cnt[c]:
            continue
        box = [int(x0[c]), int(y0[c]), int(x1[c]), int(y1[c])]
        bw, bh = box[2] - box[0], box[3] - box[1]
        thin = min(bw, bh) <= 0.6 * lh
        if cnt[c] < 6 and bw < 0.5 * lh and bh < 0.5 * lh:
            continue                                           # пыль
        if bw < lh and bh < lh and (cnt[c] < 12 or int(small[box[1]:box[3], box[0]:box[2]].min()) > 110):
            continue                                           # меньше знакоместа: остаётся только явная чёрная метка (галочка)
        if cnt[c] < lh * lh and cnt[c] < 0.03 * max(1.0, bw * bh):
            continue                                           # редкая щепка у края листа (дырокол, пружина)
        if (max(bw, bh) <= 3 * lh or min(bw, bh) <= 1.2 * lh) and tight and in_zone(x0[c], y0[c], bw, bh, lab2, c, tight) < 0.2 * cnt[c] \
                and np.any(junk_near[ys[cl == c], xs[cl == c]]):
            continue                                           # мелкий огрызок вне текста, прилипший к убранному окружению
        dens = cnt[c] / max(1.0, bw * bh)
        lum = lsum[c] / max(1, cnt[c]) / paper
        # тонкая светлая линия — просвечивающая линейка оборота или сгиб: у настоящей линии (подчёркивание, штрих
        # ручки, рамка) есть тёмное ядро, у этой его нет
        strip = thin or (dens <= 0.3 and max(bw, bh) >= 3 * min(bw, bh))   # тонкая или узкая длинная полоса
        if strip and lum >= 0.62 and darkn[c] <= 0.2 * cnt[c] and coln[c] <= 0.1 * cnt[c] and not in_table(*box):
            continue
        # у самого края кадра снятого листа (пружина, дырокол, край соседнего листа): текст страницы туда не доходит
        if doc_page and not full_frame and max(bw, bh) <= 4 * lh and (x1[c] <= 0.035 * w or x0[c] >= 0.965 * w) \
                and not any(q[0] < x1[c] + 0.3 * lh and q[2] > x0[c] - 0.3 * lh and q[1] < y1[c] + 0.3 * lh and q[3] > y0[c] - 0.3 * lh for q in pboxes):
            continue
        # ровный светлый налёт без тёмного (неравномерность освещения, тень на бумаге) — не рисунок
        if lum >= 0.7 and darkn[c] <= 0.08 * cnt[c] and dens <= 0.1 and coln[c] <= 0.1 * cnt[c]:
            continue
        # заворот и тень листа у бокового края кадра: светлый, рыхлый, не цветной, узкий, и его не касается ни одна строка.
        # Так не выглядит ни печать, ни подпись, ни фото: в них есть тёмное либо цветное, либо они плотные
        if (max(bw, bh) >= 2 * lh and dens <= 0.15 and lum >= 0.6 and coln[c] <= 0.1 * cnt[c] and bw <= 0.25 * w
                and (x0[c] <= 8 * lh or x1[c] >= w - 8 * lh or tight is not None and (x0[c] >= tight[2] - 2 * lh or x1[c] <= tight[0] + 2 * lh))
                and not any(q[0] < x1[c] + 0.3 * lh and q[2] > x0[c] - 0.3 * lh and q[1] < y1[c] + 0.3 * lh and q[3] > y0[c] - 0.3 * lh
                            for q in pboxes)):
            continue
        # рыжее и коричневое чернило — не печать и не ручка (синяя ручка 100–130°, фиолетовая печать 130–160°,
        # красная у 0°), а стол, картон, кожа пальцев, ржавчина: небольшой такой ком вне таблицы — окружение листа
        if max(bw, bh) <= 5 * lh and brown_n[c] >= 0.25 * cnt[c] and brown_n[c] >= 0.7 * coln[c] and not in_table(*box):
            continue
        under = sum(max(0, min(box[2], q[2]) - max(box[0], q[0])) * max(0, min(box[3], q[3]) - max(box[1], q[1])) for q in lboxes)
        # ровная серая заливка (шапка и полосы таблицы, выделение абзаца) — фон текста, не рисунок.
        # Печать поверх текста остаётся рисунком: она тёмная или цветная и неровная по тону.
        # Заливку клеток таблицы меряем прямо по клетке, здесь достаточно не выдать её рисунком
        tbl = max([max(0, min(box[2], tc) - max(box[0], ta)) * max(0, min(box[3], td) - max(box[1], tb)) for ta, tb, tc, td in tboxes]
                  + [0.0]) / max(1.0, bw * bh)
        spread = float(np.sqrt(max(0.0, l2sum[c] / max(1, cnt[c]) - (lsum[c] / max(1, cnt[c])) ** 2))) / paper
        flat = lum >= 0.55 and darkn[c] <= 0.12 * cnt[c] and coln[c] <= 0.1 * cnt[c] and spread <= 0.08
        if not thin and flat and (tbl >= 0.5 or under >= 0.4 * max(1.0, bw * bh) and cnt[c] >= 0.5 * max(1.0, bw * bh - under)):
            if tbl < 0.5:
                shades.append(c)                   # выделение абзаца вне таблицы — заливка абзаца
            continue
        if solid[c] < 0.15 * cnt[c]:
            continue                                           # едва заметный след (стираный карандаш, тень) рисунком не считается
        if not thin and in_table(*box) and cnt[c] < 0.08 * max(1.0, (x1[c] - x0[c]) * (y1[c] - y0[c])):
            continue                                           # внутри таблицы: затенение бумаги, а не печать и не подпись
        if max(bw, bh) >= 20 * lh and in_table(*box, 0.4) and cnt[c] < 0.05 * max(1.0, bw * bh):
            continue                                           # редкое крупное поле вдоль широкой таблицы: тень края листа, фон снимка
        sel = cl == c
        if wide and max(bw, bh) >= 6 * lh and (float(np.median(xs[sel])) >= wide[2] + 2 * lh or float(np.median(xs[sel])) <= wide[0] - 2 * lh) \
                and (x0[c] <= 0 or x1[c] >= w or x0[c] >= 0.75 * w or x1[c] <= 0.25 * w or bh >= 6 * lh and bw <= 0.25 * w) \
                and np.count_nonzero((xs[sel] > wide[0]) & (xs[sel] < wide[2])) < 0.3 * cnt[c] \
                and not any(q[2] > wide[0] - 2 * lh and q[0] < wide[2] + 2 * lh and q[0] < x1[c] + 0.5 * lh and q[2] > x0[c] - 0.5 * lh
                             and q[1] < y1[c] + 0.5 * lh and q[3] > y0[c] - 0.5 * lh for q in lboxes):
            continue                                           # сбоку от таблицы на весь лист (ведомость): соседний лист, обложка, пальцы
        final.append(c)
    if not final and not shades and not tables:
        return [], set(), None, []
    lut = np.zeros(n2, np.int32)
    for j, c in enumerate(final, 1):
        lut[c] = j
    clm = lut[lab2]                                             # номер рисунка в каждом пикселе (0 — фон)
    # замкнутые рамки заливаются изнутри: подпись в блоке схемы — часть схемы
    padded = cv2.copyMakeBorder((clm > 0).astype(np.uint8), 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
    ffmask = np.zeros((padded.shape[0] + 2, padded.shape[1] + 2), np.uint8)
    cv2.floodFill(padded, ffmask, (0, 0), 1)
    holes = padded[1:-1, 1:-1] == 0
    nh, hlab, hst, _ = cv2.connectedComponentsWithStats(holes.astype(np.uint8), connectivity=4)
    hole_of = {}
    for i in range(1, nh):
        x, y, bw, bh, a = (int(v) for v in hst[i])
        if a < 0.3 * lh * lh:
            continue
        sub = hlab[y:y + bh, x:x + bw] == i
        ring = cv2.dilate(sub.astype(np.uint8), np.ones((3, 3), np.uint8)).astype(bool) & ~sub
        labs = clm[y:y + bh, x:x + bw][ring]
        labs = labs[labs > 0]
        if labs.size:
            hole_of.setdefault(int(np.bincount(labs).argmax()), []).append(i)
    hl = np.zeros(nh, np.int32)
    for j, hs_ in hole_of.items():
        for i in hs_:
            hl[i] = j
    clm = np.where(clm > 0, clm, hl[hlab])
    boxes, embed, frame = [], set(), None
    for j, c in enumerate(final, 1):
        x0_, y0_, x1_, y1_ = int(x0[c]), int(y0[c]), int(x1[c]), int(y1[c])
        A = float(max(1, x1_ - x0_) * max(1, y1_ - y0_))
        hole_area = int(sum(hst[i][4] for i in hole_of.get(j, [])))
        border = x0_ <= 0 or y0_ <= 0 or x1_ >= w or y1_ >= h
        if border and (x0_ <= 0 and x1_ >= w or y0_ <= 0 and y1_ >= h) and A >= 0.3 * page:
            # рамка из краёв листа и пружины, не замкнувшаяся в петлю: чернило лежит полосой вдоль рамки кадра
            sel = cl == c
            if float(np.mean((xs[sel] < x0_ + 2 * lh) | (xs[sel] > x1_ - 2 * lh) | (ys[sel] < y0_ + 2 * lh) | (ys[sel] > y1_ - 2 * lh))) >= 0.7:
                continue
        within = [q for q, (a, b, d, e) in enumerate(lboxes) if lines[q].get('t') is None
                  and x0_ <= (a + d) / 2 <= x1_ and y0_ <= (b + e) / 2 <= y1_]
        free_lines = sum(1 for q, L in enumerate(lines) if L.get('t') is None)
        if free_lines >= 4 and len(within) >= 0.4 * free_lines and hole_area >= 0.25 * A:
            if not border:                                  # рамка вокруг текста страницы — граница листа, не рисунок
                frame = [round(float(v / k), 1) for v in (x0_, y0_, x1_, y1_)]
            continue
        m = int(1.5 * lh)                                 # рамка из краёв листа и теней: внутри неё нет своего чернила,
        ix0, iy0, ix1, iy1 = x0_ + m, y0_ + m, max(x0_ + m, x1_ - m), max(y0_ + m, y1_ - m)   # только чужой текст
        inner = int(np.count_nonzero(lab2[iy0:iy1, ix0:ix1] == c)) if (ix1 > ix0 and iy1 > iy0) else 0
        if len(within) >= 6 and inner < 0.02 * max(1.0, (ix1 - ix0) * (iy1 - iy0)):
            continue
        inside = []
        for idx, (a, b, d, e) in enumerate(lboxes):
            if d - a < 2 or e - b < 2 or lines[idx].get('t') is not None:
                continue                                       # строка распознанной таблицы — текст таблицы, что бы ни было вокруг
            sub = clm[max(0, b):min(h, e), max(0, a):min(w, d)] == j
            if sub.size and np.count_nonzero(sub) >= 0.6 * sub.size:
                inside.append(idx)
        if len(hole_of.get(j, [])) >= 2 and hole_area >= 0.4 * A and cnt[c] <= 0.25 * A:
            # сетка линеек или схема из рамок: весь текст внутри показываем рисунком — иначе он задублируется
            inside = [idx for idx, (a, b, d, e) in enumerate(lboxes)
                      if lines[idx].get('t') is None and x0_ <= (a + d) / 2 <= x1_ and y0_ <= (b + e) / 2 <= y1_]
        elif A > 0.06 * page:                                # крупная область: текст в ней редок, иначе это не схема
            if sum((lboxes[q][2] - lboxes[q][0]) * (lboxes[q][3] - lboxes[q][1]) for q in inside) > 0.3 * A:
                inside = []
        embed.update(lines[q]['i'] if 'i' in lines[q] else q for q in inside)
        kind = 'thin' if min(x1_ - x0_, y1_ - y0_) <= 0.6 * lh else 'blob'
        boxes.append([round(float(v / k), 1) for v in (x0_, y0_, x1_, y1_)] + [kind])
    boxes.sort(key=lambda b: (b[1], b[0]))
    shade_out = []
    for c in shades:                                           # вне таблицы — выделение абзаца: рамка сгустка
        if in_table(int(x0[c]), int(y0[c]), int(x1[c] - x0[c]), int(y1[c] - y0[c])):
            continue
        shade_out.append([round(float(v / k), 1) for v in (x0[c], y0[c], x1[c], y1[c])]
                         + [round(lsum[c] / max(1, cnt[c]) / paper, 2)])
    txt = np.zeros((h, w), np.uint8)                          # место, занятое строками (с полями): заливку клетки меряем вне его
    for a, b, c_, d in lboxes:
        txt[max(0, b - pad):min(h, d + pad + 1), max(0, a - pad):min(w, c_ + pad + 1)] = 1
    for ti, t in enumerate(tables):
        # заливка клеток меряется прямо: медиана свободного от строк места клетки против местного уровня бумаги
        tb = [int(round(v * k)) for v in t['bbox']]
        cum = [0.0]
        for f in t['cols']:
            cum.append(cum[-1] + f)
        y = float(tb[1])
        for r in t['rows']:
            rh = float(r['h']) * k
            for cell in (r['cells'] or [{'c': 0, 'span': len(t['cols'])}]):
                c0 = cell['c']
                c1 = min(len(cum) - 1, c0 + (cell.get('span') or 1))
                X0, Y0 = max(0, int(round(tb[0] + (tb[2] - tb[0]) * cum[c0]))), max(0, int(round(y)))
                X1, Y1 = min(w, int(round(tb[0] + (tb[2] - tb[0]) * cum[c1]))), min(h, int(round(y + rh)))
                if X1 - X0 >= 8 and Y1 - Y0 >= 8:
                    msk = txt[Y0 + 2:Y1 - 2, X0 + 2:X1 - 2] == 0
                    vals = small[Y0 + 2:Y1 - 2, X0 + 2:X1 - 2][msk]
                    if vals.size < 12:
                        continue
                    med = float(np.median(vals))
                    q1, q3 = np.percentile(vals, (25, 75))
                    if 0.45 * paper <= med <= 0.93 * float(np.median(bg[Y0:Y1, X0:X1])) and q3 - q1 <= 0.08 * paper:
                        shade_out.append([round(float(v / k), 1) for v in (X0, Y0, X1, Y1)] + [round(med / paper, 2)])
            y += rh
    shade_out.sort(key=lambda b: (b[1], b[0]))
    return boxes, embed, frame, shade_out


# ---------------------------------------------------------------- макет текстового слоя PDF
# Страница текстового PDF разбирается так же, как распознанная: текст берётся из слоя (он точный),
# а линии таблиц, рисунки и абзацы — по растру страницы и геометрии строк.
LIST_MARK = re.compile(r'^\s*(?:[\u2022\-\u2013\u25aa\u25e6*\u00b7\u2192]|\(?\d{1,3}[.)]|\(?[a-z\u0430-\u044f\u0451][)])\s')


WIDE_GAP = 3.0             # кегля: просвет между кусками строки, который ещё может быть растянутым пробелом выключки


def _bridged(spans, ys, right, x0, yb, em):
    """Просвет (right, x0) на базовой линии yb — растянутый пробел, а не межа колонок: над ним и под ним есть
    текст, написанный через его середину. Колонку с двух сторон ограничивает свободная от текста полоса, выключка
    же растягивает пробелы внутри сплошного абзаца. Соседняя строка занята по середине, если через неё проходит
    слово либо обычный (не шире кегля) пробел между её словами. spans — [базовая, x0, x1, кегль] по базовой."""
    import bisect
    c = (right + x0) / 2.0
    groups = []                                        # [базовая, фрагменты соседней строки]
    for s in spans[bisect.bisect_left(ys, yb - 2.5 * em):bisect.bisect_right(ys, yb + 2.5 * em)]:
        if groups and abs(s[0] - groups[-1][0]) <= 0.4 * em:
            groups[-1][1].append(s)
        else:
            groups.append([s[0], [s]])
    up = down = False
    for fy, row in groups:
        if abs(fy - yb) < 0.45 * em:                   # сама эта строка — не соседняя
            continue
        if any(fx0 <= c <= fx1 for _, fx0, fx1, _ in row) or \
                any(b[1] - a[2] <= 1.2 * max(a[3], b[3]) and a[2] <= c <= b[1] for a, b in zip(row, row[1:])):
            if fy < yb:
                up = True
            else:
                down = True
            if up and down:
                return True
    return False


def _assemble_frags(frags):
    """Фрагменты текстового слоя PDF (куски одного начертания) → строки: общая базовая линия,
    просвет не шире 1.2 кегля (шире — только если это растянутый пробел: над просветом и под ним текст).
    Фрагмент: [x0, x1, базовая, кегль, флаги, текст] в пикселях растра.
    Возвращает [{'box', 'em', 'flags', 'fr'}], fr — номера фрагментов слева направо."""
    lines, spans, ys = [], None, None
    for k in sorted(range(len(frags)), key=lambda i: (frags[i][2], frags[i][0])):
        x0, x1, yb, em = [float(v) for v in frags[k][:4]]
        fl = int(frags[k][4]) if len(frags[k]) > 4 else 0
        em = max(em, 1.0)
        hit = None
        for L in reversed(lines[-80:]):
            if abs(L['yb'] - yb) <= 0.4 * max(em, L['em']):
                gap = x0 - L['box'][2]
                if -0.3 * em <= gap <= 1.2 * em:
                    hit = L
                    break
                if 1.2 * em < gap <= WIDE_GAP * em:             # выключка растянула пробелы шире кегля
                    if spans is None:
                        spans = sorted((float(f[2]), float(f[0]), float(f[1]), max(float(f[3]), 1.0)) for f in frags)
                        ys = [s[0] for s in spans]
                    if _bridged(spans, ys, L['box'][2], x0, yb, max(em, L['em'])):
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
    free = [i for i in range(len(lines)) if i not in marks and not lines[i].get('pic')]      # подпись внутри рисунка — не абзац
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
            ps = [u[1] for part in order for u in part]      # split возвращает листы (по части на колонку/полосу), а не сами абзацы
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


def _restore_hyphens(lines, words):
    """Слова текстового слоя с мягким дефисом (U+00AD): на странице это напечатанный дефис — «мастер-эксперт»
    внутри строки либо «кото-» в конце строки, а продолжение («рый») на следующей, — а pdf.js этот знак
    выбрасывает, и слово выходит слитым («мастерэксперт») или разбитым на два («кото рый»). Дефис
    возвращается на место: в слове внутри строки; на конце строки, которой не хватило знака."""
    def hyphenate(s, lens):
        """Вставить дефисы в слово после каждых lens букв: «СанктПетербурге» → «Санкт-Петербурге»,
        «00000» → «000-00-00». Буквы слова не переписываются — заглавные остаются на месте."""
        out, pos = '', 0
        for n in lens:
            out += s[pos:pos + n] + '-'
            pos += n
        return out + s[pos:]

    for raw in words:
        w = str(raw or '')
        if '\xad' not in w:
            continue
        head, rest = w.lower().split('\xad', 1)
        parts = [re.sub(r'^\W+', '', head)] + re.sub(r'\W+$', '', rest).split('\xad')
        if not parts[0] or not parts[-1]:
            continue
        bare = ''.join(parts)                         # как его дал pdf.js — без дефисов
        if any(bare in L['text'].lower() for L in lines):
            edge = re.compile(r'(?<!\w)' + re.escape(bare) + r'(?!\w)', re.IGNORECASE)
            lens = [len(p) for p in parts[:-1]]
            for L in lines:
                L['text'] = edge.sub(lambda m: hyphenate(m.group(0), lens), L['text'])
            continue
        # разрыв строки: слово кончается на одной строке, продолжение начинается на следующей
        end = re.compile(r'(?<!\w)' + re.escape(parts[0]) + r'\s*$', re.IGNORECASE)
        beg = re.compile(r'^(\s*)' + re.escape(''.join(parts[1:])), re.IGNORECASE)
        lens = [len(p) for p in parts[1:-1]]             # дефисы внутри продолжения («00-00» после «000-»)
        for L in lines:
            if end.search(L['text']):
                L['text'] = L['text'].rstrip() + '-'
            m = lens and beg.match(L['text'])
            if m:
                L['text'] = hyphenate(m.group(0), [len(m.group(1))] + lens)


def _expand_pictures(pictures, images, line_boxes, embedded, gray):
    """Рамки картинок PDF (их знает движок, pdf.js — нет) дополняют рисунки по чернилу: светлые части фото
    чернила не дают, а вырезать нужно всю картинку. Рисунок, лежащий в основном внутри рамки, расширяется до
    неё; картинка вовсе без чернала (светлая фотография) сама становится рисунком, если в ней на растре что-то
    видно. Строка текста, заходящая на рамку краем (подпись вплотную к фото, обрезанная картинка), мешает
    расширению: вырезка не должна забирать текст. Текст целиком на картинке остаётся на ней — как на тёмной."""
    import numpy as np
    H, W = gray.shape

    def ov(a, b):
        return max(0.0, min(a[2], b[2]) - max(a[0], b[0])) * max(0.0, min(a[3], b[3]) - max(a[1], b[1]))

    def area(b):
        return max(1.0, (b[2] - b[0]) * (b[3] - b[1]))

    out, used = [], set()
    for im in images:
        im = [max(0.0, min(float(W), float(im[0]))), max(0.0, min(float(H), float(im[1]))),
              max(0.0, min(float(W), float(im[2]))), max(0.0, min(float(H), float(im[3])))]
        if im[2] - im[0] < 3 or im[3] - im[1] < 3:
            continue
        hits = [k for k, p in enumerate(pictures) if ov(p, im) >= 0.5 * area(p)]
        over = [ov(b, im) / area(b) for k, b in enumerate(line_boxes) if k not in embedded]
        if any(0.2 <= v < 0.8 for v in over):
            continue
        if hits:
            used.update(hits)
            out.append(im + ['blob'])
            continue
        if any(v >= 0.2 for v in over):               # текст на светлой картинке: это строка с фоном, а не рисунок
            continue
        xa, ya, xb, yb = int(im[0]), int(im[1]), int(round(im[2])) + 1, int(round(im[3])) + 1
        region = gray[ya:yb, xa:xb]
        if not region.size:
            continue
        ring = np.concatenate([gray[max(0, ya - 4):ya, xa:xb].ravel(), gray[yb:min(H, yb + 4), xa:xb].ravel(),
                               gray[ya:yb, max(0, xa - 4):xa].ravel(), gray[ya:yb, xb:min(W, xb + 4)].ravel()])
        paper = float(np.percentile(ring if ring.size >= 40 else region, 90)) or 255.0
        if float(np.mean(region < 0.92 * paper)) >= 0.03:   # невидимая картинка (маска, белый фон) рисунком не становится
            out.append(im + ['blob'])
    out.extend(p for k, p in enumerate(pictures) if k not in used)
    return out


def _rotated_labels(frags):
    """Вертикальные надписи страницы (текст набран с поворотом на 90°: подпись у края чертежа, ярлык на фото)
    собираются отдельно от строк — в строках им места нет. Куски одной надписи (печатались отдельными
    командами) склеиваются в порядке чтения. Фрагмент: [x0, x1, базовая, кегль, флаги, текст, rot, y0, y1],
    rot = 1 — читается снизу вверх, −1 — сверху вниз. Возвращает (надписи, горизонтальные фрагменты)."""
    hor, ver = [], []
    for f in frags:
        (ver if len(f) > 8 and f[6] else hor).append(f)
    labels = []
    for f in sorted(ver, key=lambda f: (round(float(f[0]) * 2), -float(f[8]) if f[6] > 0 else float(f[7]))):   # с начала чтения
        x0, x1, y0, y1, em = (float(v) for v in (f[0], f[1], f[7], f[8], f[3]))
        em = max(em, 1.0)
        s = str(f[5])
        hit = None
        for L in labels:
            if L['rot'] != f[6] or abs(L['box'][0] - x0) > 0.4 * L['em'] or abs(L['box'][2] - x1) > 0.4 * L['em']:
                continue
            gap = (L['edge'] - y1) if f[6] > 0 else (y0 - L['edge'])   # за последним куском в направлении чтения
            if -0.3 * L['em'] <= gap <= 1.5 * L['em']:
                hit = L
                break
        if hit is None:
            labels.append({'box': [x0, y0, x1, y1], 'em': em, 'flags': [int(f[4]) if len(f) > 4 else 0], 'text': s,
                           'rot': int(f[6]), 'edge': y0 if f[6] > 0 else y1})
            continue
        if gap > 0.12 * em and not hit['text'].endswith(' ') and not s.startswith(' '):
            hit['text'] += ' '
        hit['text'] += s
        hit['box'] = [min(hit['box'][0], x0), min(hit['box'][1], y0), max(hit['box'][2], x1), max(hit['box'][3], y1)]
        hit['em'] = max(hit['em'], em)
        hit['flags'].append(int(f[4]) if len(f) > 4 else 0)
        hit['edge'] = y0 if f[6] > 0 else y1
    return labels, hor


def _text_layout(frags, gray, color=None, images=(), soft=()):
    """Макет страницы текстового PDF: строки из фрагментов слоя, расчерченные таблицы и рисунки
    по растру, абзацы в порядке чтения. images — рамки картинок страницы в пикселях растра (из PDF, /pdfinfo),
    soft — слова слоя с мягким дефисом. Вертикальные надписи — в конце списка строк, с признаком rot."""
    import numpy as np
    labels, frags = _rotated_labels(frags)
    lines = _assemble_frags(frags)
    tables, pictures, marks, frame, shades = [], [], {}, None, []
    em = 10.0
    if lines:
        em = float(np.median([L['em'] for L in lines])) or 10.0
    embed = set()
    if len(lines) >= 2:
        text_h = _text_height(lines)
        boxes = [L['box'] for L in lines]
        try:
            found, marks, frames = _ruled_tables(gray, boxes, text_h, images)
            cuts = _rule_cuts(found, lines, em, frags)
            if cuts:                                       # текст соседних клеток слипся в строку — делим по линейке
                lines = _cut_lines(lines, cuts, frags)
                boxes = [L['box'] for L in lines]
                found, marks, frames = _ruled_tables(gray, boxes, text_h, images)
            tables = found
            frame = frames[0] if frames else None
        except Exception as e:                             # таблицы — только дополнение к строкам
            INDRA.setdefault('warnings', []).append(f'tables: {type(e).__name__}: {e}'[:200])
            tables, marks = [], {}
        for k, t in marks.items():
            lines[k]['t'] = t
        try:                                               # всё, что не текст и не линейки, — рисунок
            # чернило строк снимается расширенными рамками: точки «Ё» и выносные выходят вверх из рамки строки,
            # а правый край фрагмента бывает короче последнего знака (pdf.js не считает в ширину мягкий дефис)
            wide = [[L['box'][0] - 0.15 * L['em'], L['box'][1] - 0.2 * L['em'], L['box'][2] + 0.4 * L['em'], L['box'][3] + 0.1 * L['em']]
                    for L in lines]
            wide += [[L['box'][0] - 0.2 * L['em'], L['box'][1] - 0.2 * L['em'], L['box'][2] + 0.2 * L['em'], L['box'][3] + 0.2 * L['em']] for L in labels]
            pictures, embed, _, shades = _page_graphics(gray, [{'box': b, 'i': k, 't': lines[k].get('t') if k < len(lines) else None}
                                                               for k, b in enumerate(wide)],
                                                        [r for t in tables for r in t['rules']], text_h, color=color, tables=tables, protect=wide)
            for k in embed:
                if k < len(lines):
                    lines[k]['pic'] = 1
        except Exception as e:
            INDRA.setdefault('warnings', []).append(f'pictures: {type(e).__name__}: {e}'[:200])
    if images:
        try:
            pictures = _expand_pictures(pictures, images, [L['box'] for L in lines] + [L['box'] for L in labels], embed, gray)
        except Exception as e:                                 # рамки картинок — только дополнение к чернилу
            INDRA.setdefault('warnings', []).append(f'images: {type(e).__name__}: {e}'[:200])
    for L in lines:
        L['text'] = _line_text(L, frags)
    if soft:
        _restore_hyphens(lines, soft)
    blocks = _reading_blocks(lines, tables, marks, em)
    return {'width': int(gray.shape[1]), 'height': int(gray.shape[0]),
            'lines': [{'box': [round(float(v), 1) for v in L['box']], 'em': round(float(L['em']), 2),
                       'bold': sum(1 for f in L['flags'] if f & 1) * 2 > len(L['flags']), 'italic': any(f & 2 for f in L['flags']),
                       'text': L['text'], **({'t': L['t']} if 't' in L else {}), **({'pic': 1} if 'pic' in L else {}),
                       **({'rot': L['rot']} if 'rot' in L else {})} for L in lines + labels],
            'blocks': blocks, 'tables': tables, 'pictures': pictures, 'frame': frame, 'shades': shades}


# ---------------------------------------------------------------- мелкая печать
# Реквизиты учреждения в шапке бланка набраны вдвое мельче текста листа. Со всей страницы
# распознаватель читает их обрывками («f acti)», «СЕНОСНОТАРНОВ СТУ») либо не видит вовсе, и они
# выходят рисунком. На вырезке, увеличенной в три раза, та же печать читается почти без ошибок.
# Поэтому полоса рисунка, похожая на текст (широкая, невысокая, вне таблиц и знаков подписи), читается
# заново — вместе со строками вплотную над ней и под ней: между прочтёнными строками шапки теряются
# ещё две; уверенные строки замещают рисунок и обрывки первого чтения, а чернило вне строк (печать,
# росчерк) остаётся рисунком.
SMALL_SCALE = 3.0        # во сколько раз увеличивается вырезка
SMALL_MAX_W = 2400       # пикселей: ширина увеличенной вырезки (шире вырезка — меньше масштаб)
SMALL_MIN_SCALE = 1.5    # во сколько раз вырезка ещё увеличивается: шире — это не мелкая печать
SMALL_CONF = 0.85        # уверенность строки повторного чтения (шкала 0–1)
SMALL_COVER = 0.8        # доля чернила полосы, объяснённая строками: меньше — рисунок с надписями
SMALL_REGIONS = 6        # вырезок на страницу
SMALL_GAP = 0.75          # доли высоты строки: строка не дальше от области — часть той же шапки
SMALL_MAX_H = 16          # высоты строки: выше области — уже текст листа, он прочитан и так
SMALL_INK = 0.85          # доли кегля текста листа: строка мельче — мелкая печать, каждая строка сама по себе


def _word_like(tok):
    """Токен похож на слово или число: не меньше двух букв либо цифра («51,», «16 а»)."""
    return len(re.findall(r'[^\W\d_]', tok)) >= 2 or any(ch.isdigit() for ch in tok)


def _tilt_fit(ys, angs):
    """Наклон строк (градусы) как функция высоты листа: (a, b), угол = a·y + b — линейная зависимость
    по прочтённым строкам с отбрасыванием ошибочных углов. None — надёжной зависимости не получилось."""
    import numpy as np
    if len(ys) < 3 or max(ys) - min(ys) < 60:
        return None
    try:
        a, b = (float(v) for v in np.polyfit(ys, angs, 1))
        if abs(a) > 0.03:                             # градус на пиксель: больше — подгонка по ошибочным углам
            return None
        keep = [i for i in range(len(ys)) if abs(a * ys[i] + b - angs[i]) <= 1.5]
        if len(keep) < 3 or len(keep) < 0.6 * len(ys):
            return None
        return tuple(float(v) for v in np.polyfit([ys[i] for i in keep], [angs[i] for i in keep], 1))
    except Exception:
        return None


def _angle_fit(near, fallback):
    """Наклон строк листа (градусы) как функция высоты: (a, b), угол = a·y + b. По трёх и более строкам —
    линейная зависимость (перспектива снимка: наклон меняется по высоте листа), иначе постоянный угол."""
    import numpy as np
    ys = [float(x['box'][1] + x['box'][3]) / 2 for x in near]
    angs = [float(x['ang']) for x in near]
    if not ys:
        return 0.0, float(fallback)
    fit = _tilt_fit(ys, angs)
    return fit if fit else (0.0, float(np.median(angs)))


# ---------------------------------------------------------------- выравнивание листа по строкам
# Лист снят под углом, и наклон строк меняется по его высоте (перспектива снимка: вверху −6°, внизу −2°).
# Детектор строк Indra на таком листе теряет строки — из пяти строк абзаца прочитаны три, — а мелкую
# печать сливает в высокие рамки. Страница выравнивается по углам уверенно прочитанных строк и
# распознаётся заново; результат заменяет первый, когда строк прочитано не меньше.
LEVEL_MIN_TURN = 1.5       # градусов: наклон строк меняется по высоте листа хотя бы на столько — либо
LEVEL_MIN_TILT = 1.5       # общий наклон не меньше: на ровном листе выравнивание лишь пересчитывает пиксели
LEVEL_MIN_GAIN = 10        # букв: повторное чтение должно прибавить столько (или две строки), иначе остаётся первое
LEVEL_MAX_LINES = 80       # строк, по которым измеряется наклон: больше не нужно, время


def _read_score(page):
    """(число уверенно прочитанных строк, число букв в них) — мера качества распознавания страницы."""
    n = letters = 0
    for l in (getattr(page, 'lines', None) or []):
        text = str(getattr(l, 'text', '') or '')
        k = len(re.findall(r'[^\W\d_]', text)) if float(getattr(l, 'conf', 0) or 0) >= 0.85 else 0
        if k >= 3:
            n += 1
            letters += k
    return n, letters


def _level_page(conv, img, page):
    """Выравнивание листа по строкам (см. выше): (page, выровненное изображение) либо None, если наклон
    строк не выражен либо повторное распознавание не удалось (вызывающий решает, чище ли оно первого)."""
    import cv2
    import numpy as np
    gray = _to_gray(img)
    H, W = gray.shape
    ys, angs = [], []
    cand = [l for l in (getattr(page, 'lines', None) or [])
            if len(_xywh(getattr(l, 'box', []))) == 4 and float(getattr(l, 'conf', 0) or 0) >= 0.85
            and len(re.findall(r'[^\W\d_]', str(getattr(l, 'text', '') or ''))) >= 6
            and (_xywh(getattr(l, 'box', []))[2] - _xywh(getattr(l, 'box', []))[0]) >= 3.0 * (_xywh(getattr(l, 'box', []))[3] - _xywh(getattr(l, 'box', []))[1])]
    step = max(1, -(-len(cand) // LEVEL_MAX_LINES))
    for l in cand[::step]:
        b = _xywh(getattr(l, 'box', []))
        ys.append((b[1] + b[3]) / 2)
        angs.append(_line_angle(gray, b))
    fit = _tilt_fit(ys, angs)
    if not fit or (abs(fit[0] * H) < LEVEL_MIN_TURN and abs(fit[0] * H / 2 + fit[1]) < LEVEL_MIN_TILT):
        return None
    a, b0 = fit
    rows = np.arange(H, dtype=np.float32)
    cols = np.arange(W, dtype=np.float32)
    tan = np.tan(np.radians(a * rows + b0))            # наклон строк текста на этой высоте листа
    # каждая строка пикселей поворачивается вокруг середины листа на угол строк текста в ней: линии текста
    # становятся горизонтальными по всему листу, а вертикальные края (поля, линейки) остаются вертикальными
    level = cv2.remap(img, np.tile(cols, (H, 1)), rows[:, None] + tan[:, None] * (cols[None, :] - W / 2),
                      cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    try:
        pg = conv.ocr(_to_gray(level))
    except Exception as e:                                  # выравнивание — только улучшение, его сбой не мешает распознаванию
        INDRA.setdefault('warnings', []).append(f'level: {type(e).__name__}: {e}'[:200])
        return None
    return pg, level


def _ink_rows(gray, box):
    """Число строк текста в рамке по профилю чернила выровненной полосы: детектор сливает соседние строки
    в одну рамку, и чтение тогда выдаёт обрывок одной из них."""
    import numpy as np
    try:
        ang = _line_angle(gray, box)
        canvas, m, _, by0, bw, bh = _level_strip(gray, box, ang)
    except Exception:
        return 0
    band = canvas[:, m:m + bw]
    h = int(round(box[3] - box[1]))
    if band.size < 16 or bh < 4 or h < 4:
        return 0
    prof = np.convolve((band < np.percentile(band, 60) * 0.8).sum(axis=1).astype(np.float32), np.ones(5) / 5, 'same')
    c0 = m + int(box[1]) - by0                      # верх рамки на полосе: у края вырезки полоса короче, и рамка не в её середине
    prof = prof[max(0, c0):max(0, c0) + h]
    on = prof > 0.12 * max(float(prof.max()), 1.0)
    runs, start = [], None
    for i, v in enumerate(on):
        if v and start is None:
            start = i
        elif not v and start is not None:
            runs.append(i - start)
            start = None
    if start is not None:
        runs.append(len(on) - start)
    return sum(1 for r in runs if r >= 0.18 * h)


def _line_em(gray, box, ang, text):
    """Кегль строки (пиксели изображения): высота плотной полосы чернила в выровненной полосе рамки — строки
    строчных букв, а для строки одних прописных и цифр — их высоты, — делённая на долю кегля. Высота всего чернила
    для этого не годится: она зависит от того, есть ли в строке выносные и подстрочные буквы."""
    import numpy as np
    try:
        canvas, m, _, by0, bw, bh = _level_strip(gray, box, _line_angle(gray, box) if ang is None else ang)
    except Exception:
        return 0.0
    band = canvas[:, m:m + bw]
    if band.size < 16 or bh < 4:
        return 0.0
    prof = np.convolve((band < np.percentile(band, 60) * 0.8).sum(axis=1).astype(np.float32), np.ones(5) / 5, 'same')
    c0 = max(0, m + int(box[1]) - by0)
    prof = prof[c0:c0 + max(4, int(box[3] - box[1]))]
    if prof.size == 0 or float(prof.max()) <= 0:
        return 0.0
    body = float(np.median(prof[prof >= 0.5 * prof.max()]))           # тело строчных букв
    on = (prof > 0.4 * body) & (prof < 2.0 * body)                     # подчёркивание и линейка плотнее тела вдвое — не буквы
    if not on.any():
        return 0.0
    top = bot = int(np.argmax(np.where(on, prof, 0)))
    while top > 0 and on[top - 1]:
        top -= 1
    while bot + 1 < len(on) and on[bot + 1]:
        bot += 1
    return float(bot - top + 1) / (0.48 if re.search(r'[а-яёa-z]', text) else 0.70)


def _plain_letter(ch):
    return 'A' <= ch <= 'Z' or 'a' <= ch <= 'z' or 0x0400 <= ord(ch) <= 0x04FF   # латиница и вся кириллица (і, ё, Ү — тоже)


def _read_boxes(conv, gray, boxes, margin=0.3):
    """Читает содержимое рамок напрямую, без детектора (одинокую цифру «1» в клетке детектор не находит): вырезки
    с полями цвета бумаги, сложенные в стопку. Возвращает [(текст, уверенность 0–1)] либо None."""
    import cv2
    import numpy as np
    rec = getattr(getattr(conv, 'ocr', None), '_univerter_recognize', None)
    if not callable(rec) or not boxes:
        return None
    H, W = gray.shape
    tiles, sel, top = [], [], 0
    for b in boxes:
        x0, y0, x1, y1 = [float(v) for v in b[:4]]
        m = margin * max(1.0, y1 - y0)
        xa, ya = int(max(0, x0 - m)), int(max(0, y0 - m))
        xb, yb = min(W, int(min(W, x1 + m)) + 1), min(H, int(min(H, y1 + m)) + 1)   # рамка у края листа: вырезка не выходит за картинку
        if xb - xa < 3 or yb - ya < 3:
            return None
        crop = gray[ya:yb, xa:xb]
        pad = int(0.8 * (yb - ya)) + 6
        tile = np.full((yb - ya + 2 * pad, xb - xa + 2 * pad), int(np.percentile(crop, 90)), np.uint8)
        tile[pad:pad + yb - ya, pad:pad + xb - xa] = crop
        tiles.append((tile, pad, xb - xa, yb - ya))
        top += tile.shape[0] + 40
    canvas = np.full((top, max(t[0].shape[1] for t in tiles)), 255, np.uint8)
    y = 0
    for tile, pad, w, h in tiles:
        canvas[y:y + tile.shape[0], :tile.shape[1]] = tile
        sel.append([pad, y + pad, pad + w, y + pad + h, 1.0])
        y += tile.shape[0] + 40
    try:
        out = list(rec(canvas, np.array(sel, np.float32), vertical=False))
    except Exception as e:                                  # прямое чтение — только улучшение
        INDRA.setdefault('warnings', []).append(f'cells read: {type(e).__name__}: {e}'[:200])
        return None
    return [(str(r[0]).strip(), float(r[1] or 0)) for r in out] if len(out) == len(boxes) else None


UNIT_HEAD = re.compile(r'ед\.?\s*изм|единиц\w*\s+изм|ед\.?\s*измерен', re.I)
UNITS = ('шт', 'кг', 'г', 'м', 'см', 'мм', 'км', 'л', 'мл', 'т', 'уп', 'рул', 'компл', 'пар', 'наб', 'ч', 'мин', 'с',
         'м2', 'м3', 'кв.м', 'пог.м', 'квт', 'ква', 'гкал', 'дул')
UNIT_LIKE = ('мMmМ1', 'шwWШuU', 'тTtТrR', '2Zz²', '3ЗзЭэ³', 'кKkКHh', 'гGg', 'лLlI|1', 'сCcCoO0оО', 'иИUuN',
             'нHhН', 'пNnП', 'вBbВ', 'аAaА', 'еEeЕ', 'рPpР', 'ч4hЧ', 'уYyУ')   # что с чем путает распознаватель по начертанию
LAT_CYR = str.maketrans('ABCEHKMOPTXabcehopxyW', 'АВСЕНКМОРТХабсенорхуШ')


def _unit_match(tok):
    """Известная единица измерения, с которой слово сходится по начертанию («WT», «ur» → шт; «M2», «12» → м2), или None."""
    t = str(tok or '').lower().replace('²', '2').replace('³', '3').strip(' .')
    if not t or len(t) > 5:
        return None
    hits = [u for u in UNITS if len(u) == len(t) and all(a == b or any(a in g and b in g for g in UNIT_LIKE) for a, b in zip(t, u))]
    return hits[0] if len(hits) == 1 else None


def _unit_columns(lines, tables):
    """Графы «Ед. изм.» таблиц: [[[(клетка, [номера строк]) …] …] и множество номеров строк в них."""
    cols, unit_lines = [], set()
    for t in tables:
        for c in range(len(t['cols'])):
            cells = []
            for row in t['rows']:
                q = next((q for q in row['cells'] if q['c'] <= c < q['c'] + q.get('span', 1)), None)
                if q is not None:
                    cells.append((q, [k for k in q.get('lines', []) if k < len(lines)]))
            texts = [' '.join(lines[k]['text'] for k in ks).strip() for q, ks in cells]
            filled = sum(1 for x in texts if x)
            if filled and (any(UNIT_HEAD.search(x) for x in texts[:2])
                           or sum(1 for x in texts if _unit_match(x) and re.search(r'[^\W\d_]', x)) >= max(2, 0.6 * filled)):
                cols.append(cells)
                unit_lines.update(k for q, ks in cells for k in ks)
    return cols, unit_lines


def _fix_units(lines, cols):
    """Графа «Ед. изм.»: распознаватель читает одинаково напечатанные «м2» и «шт» в каждой строке по-разному («M2»,
    «12», «WT»). Клетки приводятся к единицам по начертанию и пишутся той формой, которая в графе чаще всего."""
    for cells in cols:
        texts = [' '.join(lines[k]['text'] for k in ks).strip() for q, ks in cells]
        hits = [_unit_match(x) for x in texts]
        firm = [h for h, x in zip(hits, texts) if h and re.search(r'[^\W\d_]', x)]
        if not firm:
            continue
        top = max(set(firm), key=firm.count)
        forms = [x for h, x in zip(hits, texts) if h == top]
        canon = max(set(forms), key=forms.count).translate(LAT_CYR)    # напечатано чаще всего — и кириллицей
        for (q, ks), x, h in zip(cells, texts, hits):
            if len(ks) != 1 or not h or x == canon:
                continue
            if h == top:
                new = canon
            elif re.search(r'[^\W\d_]', x):
                new = h.upper() if canon[:1].isupper() else h
            else:
                continue                           # одни цифры единицей становятся, только совпав с главной единицей графы
            lines[ks[0]]['text'] = new


def _fix_cells(conv, gray, lines, pictures, text_h, tables):
    """Клетки расчерченных таблиц после перечитывания мелкой печати (lines и pictures меняются на месте):
    — строка, прочитанная знаками чужой азбуки («ய» вместо «шт»), читается заново напрямую; не читается — рисунком;
    — одинокий знак в клетке, вышедший рисунком (цифра «1» в графе «Кол-во»), читается и становится строкой клетки;
    — графа «Ед. изм.» приводится к единицам измерения по начертанию."""
    import numpy as np
    th = max(1.0, float(text_h))
    cols, unit_lines = _unit_columns(lines, tables)
    todo, items = [], []                                   # что читать: рамки и кому они принадлежат
    boxes = [x['box'] for x in lines if len(x.get('box') or []) == 4]
    for i, x in enumerate(lines):
        letters = [ch for ch in str(x.get('text') or '') if ch.isalpha()]      # только буквы: «м²» — не чужая азбука
        if len(x.get('box') or []) == 4 and letters and not all(_plain_letter(ch) for ch in letters):
            todo.append(x['box'])
            items.append(('line', x, i in unit_lines))

    def on_rule(t, cx, cy):                           # линейка проверяется только там, где она есть (без экстраполяции)
        rs = t['rules'] + t.get('trace', [])
        return any(r[0] - 4.0 <= cx <= r[2] + 4.0 and abs(_x_at(r, cy) - cx) <= 4.0 for r in rs if r[3] - r[1] > r[2] - r[0]) \
            or any(r[1] - 3.0 <= cy <= r[3] + 3.0 and abs(_y_at(r, cx) - cy) <= 3.0 for r in rs if r[3] - r[1] <= r[2] - r[0])

    used = False
    for p in pictures:                              # угол рамки таблицы от слабо пропечатанной линейки — не рисунок
        if len(p) < 5 or max(p[2] - p[0], p[3] - p[1]) > 5.0 * th:
            continue
        for t in tables:
            x0, y0, x1, y1 = t['bbox']
            if (len(t['rows']) < 2 and len(t['cols']) < 2) or not (
                    min(abs(p[0] - x0), abs(p[2] - x1)) <= 0.6 * th and min(abs(p[1] - y0), abs(p[3] - y1)) <= 0.6 * th) \
                    or any(b[0] - 0.15 * th < p[2] and p[0] < b[2] + 0.15 * th and b[1] - 0.15 * th < p[3] and p[1] < b[3] + 0.15 * th for b in boxes):
                continue
            p[:] = []
            used = True
    for p in pictures:                              # тонкая полоса вдоль линейки (по хорде или по её следу) — остаток
        if len(p) < 5 or p[4] != 'thin':            # изогнутой линейки либо тень серой строки, не рисунок
            continue
        w, h = p[2] - p[0], p[3] - p[1]
        if min(w, h) > 0.3 * th or max(w, h) < 1.5 * th:
            continue
        cx, cy, hor = (p[0] + p[2]) / 2, (p[1] + p[3]) / 2, w >= h
        for t in tables:
            hit = False
            for r in t['rules'] + t.get('trace', []):
                if (r[3] - r[1] <= r[2] - r[0]) != hor:
                    continue
                cover = min(p[2], r[2]) - max(p[0], r[0]) if hor else min(p[3], r[3]) - max(p[1], r[1])
                if cover > 0 and (abs(_y_at(r, cx) - cy) if hor else abs(_x_at(r, cy) - cx)) <= 0.6 * th:
                    hit = True
                    break
            if hit:
                p[:] = []
                used = True
                break
    for p in pictures:
        if len(p) < 5 or not (0.15 * th <= p[2] - p[0] <= 3.0 * th and 0.25 * th <= p[3] - p[1] <= 1.5 * th):
            continue
        cx, cy = (p[0] + p[2]) / 2, (p[1] + p[3]) / 2
        inside = next((t for t in tables if t['bbox'][0] <= cx <= t['bbox'][2] and t['bbox'][1] <= cy <= t['bbox'][3]), None)
        if inside is None or on_rule(inside, cx, cy) \
                or any(b[0] - 0.15 * th < p[2] and p[0] < b[2] + 0.15 * th and b[1] - 0.15 * th < p[3] and p[1] < b[3] + 0.15 * th for b in boxes) \
                or any(q is not p and len(q) >= 5 and min(p[2], q[2]) - max(p[0], q[0]) > 0.3 * (p[2] - p[0])
                       and min(p[3], q[3]) - max(p[1], q[1]) > 0.3 * (p[3] - p[1]) for q in pictures):
            continue                                   # не в клетке, на линейке, касается строки или части другого рисунка
        todo.append([float(v) for v in p[:4]])
        items.append(('pic', p, inside))
    read = _read_boxes(conv, gray, todo) if todo else None
    for b, (kind, obj, extra), r in zip(todo, items, read or []):
        text, conf = r
        # одинокий знак читается уверенно (целая цифра «1» даёт 0,85); скобка и точка — только наверняка
        clean = bool(re.fullmatch(r'[0-9A-Za-zА-Яа-яЁё№°%]{1,4}', text) and conf >= 0.8
                     or re.fullmatch(r'[()]{1,2}', text) and conf >= 0.9)
        if kind == 'line':
            # в графе единиц хватает уверенности 0,6 (прочтение всё равно сверяется с единицами), в тексте — только явное
            if re.fullmatch(r'[0-9A-Za-zА-Яа-яЁё№°%.,()\s]{1,60}', text) and re.search(r'[0-9A-Za-zА-Яа-яЁё]', text) \
                    and conf >= (0.6 if extra else 0.9):
                obj.update(text=text, conf=round(conf * 100.0, 1))
            else:
                obj['pic'] = 1                          # знак не читается: строка остаётся рисунком, ничего не теряется
        elif clean:
            cy = (b[1] + b[3]) / 2
            near = [x['ih'] for x in lines if len(x.get('box') or []) == 4 and x.get('ih') and abs((x['box'][1] + x['box'][3]) / 2 - cy) <= 0.3 * th]
            ih = float(np.median(near)) if near else b[3] - b[1]      # кегль строки — как у соседних строк таблицы, а не высота знака
            cx = (b[0] + b[2]) / 2
            x0, y0, x1, y1 = extra['bbox']
            acc, ri = y0, len(extra['rows']) - 1
            for i, row in enumerate(extra['rows']):  # строка клетки — по рамке таблицы и высотам строк…
                if acc <= cy < acc + row['h']:
                    ri = i
                    break
                acc += row['h']
            acc, c = 0.0, len(extra['cols']) - 1
            for i, share in enumerate(extra['cols']):  # …графа — по долям ширины
                if x0 + acc <= cx < x0 + acc + share * (x1 - x0):
                    c = i
                    break
                acc += share * (x1 - x0)
            k = len(lines)
            lines.append({'box': [b[0], round(cy - ih / 2, 1), b[2], round(cy + ih / 2, 1)], 'text': text,
                          'conf': round(conf * 100.0, 1), 'ang': 0.0, 'ih': round(ih, 1), 't': tables.index(extra)})
            cells = extra['rows'][ri]['cells']
            cell = next((q for q in cells if q['c'] <= c < q['c'] + q.get('span', 1)), None)
            if cell is None:
                cell = {'c': c, 'span': next((q['c'] for q in cells if q['c'] > c), len(extra['cols'])) - c, 'lines': []}
                cells.append(cell)
                cells.sort(key=lambda q: q['c'])
            cell.setdefault('lines', []).append(k)
            cell['lines'].sort(key=lambda j: (round((lines[j]['box'][1] + lines[j]['box'][3]) / (0.6 * th)), lines[j]['box'][0]))   # по строкам, слева направо
            obj[:] = []                                # рисунок прочитан — его место заняла строка
            used = True
    if used:
        pictures[:] = [p for p in pictures if p]
    _fix_units(lines, cols)


def _reread_small(conv, color, gray, lines, pictures, text_h, zones=(), tables=(), levelled=False):
    import difflib
    """Мелкая печать, вышедшая рисунком, читается заново на увеличенной вырезке (см. выше).
    zones — рамки, где рисунком остаётся всё (таблицы и их продолжение по высоте, знаки подписи);
    tables — их клетки ссылаются на строки по номерам, номера пересчитываются; levelled — лист уже выровнен по строкам.
    lines и pictures меняются на месте; возвращаются блоки [{'label', 'bbox', 'text'}] для новых строк."""
    import cv2
    import numpy as np
    H, W = gray.shape
    th = max(1.0, float(text_h))

    def free(cx, cy):                                   # рамки таблиц и знаков подписи: рисунком остаётся всё
        return not any(a - 0.5 * th <= cx <= c + 0.5 * th and b - 0.5 * th <= cy <= d + 0.5 * th for a, b, c, d in zones)

    edge = max(2.0, 0.01 * min(W, H))

    def off_frame(b):                                   # край кадра — окружение листа, а не печать документа
        return b[0] <= edge or b[1] <= edge or b[2] >= W - edge or b[3] >= H - edge

    cands = []
    for i, p in enumerate(pictures):                    # полоса рисунка, похожая на строку текста
        if len(p) >= 5 and p[4] == 'blob':
            x0, y0, x1, y1 = [float(v) for v in p[:4]]
            if x1 - x0 >= 1.2 * th and x1 - x0 >= 1.2 * (y1 - y0) and y1 - y0 <= 12 * th \
                    and not off_frame(p) and free((x0 + x1) / 2, (y0 + y1) / 2):
                cands.append([x0, y0, x1, y1, i])
    for x in lines:                                     # мелкая строка, прочитанная неуверенно, либо рамка, слившая две строки
        b = x['box']
        if len(b) == 4 and 45 <= x['conf'] < 80 and x['text'].strip() and not x.get('pic') \
                and (float(x.get('ih') or 0) < 0.7 * th or _ink_rows(gray, b) >= 2) \
                and not off_frame(b) and free((b[0] + b[2]) / 2, (b[1] + b[3]) / 2):
            cands.append([float(v) for v in b] + [None])
    parent = list(range(len(cands)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    reach = 2.0 * th                                   # строчки одной шапки с разрывами между ними читаются одной вырезкой
    for a in range(len(cands)):
        for b in range(a + 1, len(cands)):
            pa, pb = cands[a], cands[b]
            if pa[0] - reach < pb[2] and pb[0] - reach < pa[2] and pa[1] - reach < pb[3] and pb[1] - reach < pa[3]:
                parent[root(a)] = root(b)
    groups = {}
    for a in range(len(cands)):
        groups.setdefault(root(a), []).append(cands[a])

    firm = [x for x in lines if 'ang' in x and x['conf'] >= 85 and len(x['box']) == 4 and not x.get('pic')
            and len(re.findall(r'[^\W\d_]', x['text'])) >= 6] if cands else []
    step = max(1, -(-len(firm) // 40))
    weight = {}
    for x in firm[::step]:
        em = round(_line_em(gray, x['box'], x['ang'], x['text']) * 2) / 2
        weight[em] = weight.get(em, 0) + len(x['text'])              # кегль текста листа — тот, на котором напечатано больше всего букв
    body_em = max(weight, key=weight.get) if weight and max(weight) > 0 else 0.6 * th

    def overlaps(ba, bb):
        oy = min(ba[3], bb[3]) - max(ba[1], bb[1])
        ox = min(ba[2], bb[2]) - max(ba[0], bb[0])
        return oy >= 0.5 * min(ba[3] - ba[1], bb[3] - bb[1]) and ox >= 0.3 * min(ba[2] - ba[0], bb[2] - ba[0])

    def strong(x):
        """Строка первого чтения, которой верим и после повторного: текст обычного для листа кегля, прочитанный уверенно
        (высота чернила строки без выносных — 0,8 высоты строки листа; мелкая печать — не выше 0,65)."""
        return bool(x['text'].strip()) and x['conf'] >= 93 and float(x.get('ih') or 0) >= 0.7 * th \
            and not x.get('pic') and (x.get('t') is not None or _is_text(x))

    blocks, inserts, drop, residual, done = [], {}, set(), [], []

    def same(a, b):
        return re.sub(r'[^a-zа-яё0-9]', '', a.lower()) == re.sub(r'[^a-zа-яё0-9]', '', b.lower())

    items = [x['box'] for x in lines] + [[float(v) for v in p[:4]] for p in pictures if len(p) >= 5 and not off_frame(p)]
    for group in sorted(groups.values(), key=lambda m: (-len(m), min(c[1] for c in m)))[:SMALL_REGIONS]:
        members = [c[4] for c in group if c[4] is not None]
        rx0, ry0 = min(c[0] for c in group), min(c[1] for c in group)
        rx1, ry1 = max(c[2] for c in group), max(c[3] for c in group)
        for _ in range(80):                             # область растёт вдоль своей колонки: строка или остаток строки вплотную
            grown = False                              # над ней или под ней — часть той же шапки (между прочтёнными теряются ещё две)
            for b in items:
                if len(b) != 4 or not free((b[0] + b[2]) / 2, (b[1] + b[3]) / 2) \
                        or min(rx1, b[2]) - max(rx0, b[0]) < 0.3 * min(rx1 - rx0, b[2] - b[0]):
                    continue
                if not (b[1] < ry1 and b[3] > ry0 or ry0 - SMALL_GAP * th <= b[3] <= ry0 or ry1 <= b[1] <= ry1 + SMALL_GAP * th):
                    continue
                if max(ry1, b[3]) - min(ry0, b[1]) > SMALL_MAX_H * th or max(rx1, b[2]) - min(rx0, b[0]) > SMALL_MAX_W / SMALL_MIN_SCALE:
                    continue                           # длиннее — это текст листа, он прочитан и так
                rx0, ry0, rx1, ry1, grown = min(rx0, b[0]), min(ry0, b[1]), max(rx1, b[2]), max(ry1, b[3]), True
            if not grown:
                break
        area = (rx1 - rx0) * (ry1 - ry0)
        if area > 0 and any(max(0, min(rx1, d[2]) - max(rx0, d[0])) * max(0, min(ry1, d[3]) - max(ry0, d[1])) >= 0.5 * area for d in done):
            continue                                   # соседняя затравка выросла в ту же шапку: она уже прочитана
        m = 0.5 * th
        cx0, cy0 = max(0, int(rx0 - m)), max(0, int(ry0 - m))
        cx1, cy1 = min(W, int(rx1 + m) + 1), min(H, int(ry1 + m) + 1)
        for _ in range(3):                             # строка, которую вырезка режет, входит целиком: обрезок читается с ошибками
            grown = False
            for x in lines:
                b = x['box']
                if len(b) == 4 and b[0] < cx1 and b[2] > cx0 and b[1] < cy1 and b[3] > cy0 \
                        and rx0 - 2.0 * th <= b[0] and b[2] <= rx1 + 2.0 * th and ry0 - 2.0 * th <= b[1] and b[3] <= ry1 + 2.0 * th:
                    nx0, ny0 = max(0, min(cx0, int(b[0]))), max(0, min(cy0, int(b[1])))
                    nx1, ny1 = min(W, max(cx1, int(b[2]) + 1)), min(H, max(cy1, int(b[3]) + 1))
                    if (nx0, ny0, nx1, ny1) != (cx0, cy0, cx1, cy1):
                        cx0, cy0, cx1, cy1, grown = nx0, ny0, nx1, ny1, True
            if not grown:
                break
        crop = color[cy0:cy1, cx0:cx1]
        s = min(SMALL_SCALE, SMALL_MAX_W / max(1.0, cx1 - cx0))
        if s < SMALL_MIN_SCALE or crop.size == 0:
            continue
        base = cv2.resize(crop, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)
        # лист снят под углом, и наклон строк меняется по высоте (перспектива снимка): наклонные мелкие строки
        # детектор сливает в высокие рамки. Вырезка выравнивается по углам соседних строк листа — на ровной
        # печати рамки ложатся по строкам
        near = [x for x in lines if 'ang' in x and x['text'].strip() and x['conf'] >= 85 and len(x['box']) == 4
                and min(rx1, x['box'][2]) - max(rx0, x['box'][0]) >= 0.5 * (x['box'][2] - x['box'][0])
                and ry0 - 3.0 * th <= (x['box'][1] + x['box'][3]) / 2 <= ry1 + 3.0 * th]
        slope, shift = _angle_fit(near, float(_line_angle(gray, [rx0, ry0, rx1, ry1])))
        tilt = [float(x['ang']) for x in near]
        rough = len(near) < 2 or not levelled and max(tilt) - min(tilt) > 1.0 \
            or sum(1 for x in near if x['conf'] < 93 or x.get('pic')) >= 0.5 * len(near)
        if rough:                                      # лист изогнут (соседние строки наклонены по-разному или прочитаны плохо): координаты вырезки неточны
            near = near[:0]
        if rough and not any(pictures[c[4]][3] - pictures[c[4]][1] <= 0.8 * th for c in group if c[4] is not None):
            continue                                   # на изогнутом листе многострочный рисунок заново читается неточно: остаётся рисунком

        def theta(y):                                    # наклон строки (градусы) на высоте y листа
            return slope * y + shift
        ref = theta((ry0 + ry1) / 2)
        rows = np.arange(base.shape[0], dtype=np.float32)
        tan = np.tan(np.radians(theta(cy0 + rows / s))) - np.tan(np.radians(ref))
        shift_rows = np.concatenate([[0.0], np.cumsum(tan[:-1])])   # сдвиг каждой строки пикселей: линии текста становятся параллельными
        shift_rows -= shift_rows[len(shift_rows) // 2]
        level = cv2.remap(base, (np.arange(base.shape[1], dtype=np.float32)[None, :] + shift_rows[:, None]).astype(np.float32),
                          np.repeat(rows[:, None], base.shape[1], axis=1), cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        backs = []
        if abs(ref) >= 0.3:
            big, inv = _rotate_about(level, ref)
            backs.append(inv)
        else:
            big = level
        big_gray = _to_gray(big)

        def to_page(px, py):                             # точка выровненной вырезки → координаты страницы
            for inv in reversed(backs):
                px, py = inv[0, 0] * px + inv[0, 1] * py + inv[0, 2], inv[1, 0] * px + inv[1, 1] * py + inv[1, 2]
            return cx0 + (px + float(np.interp(py, rows, shift_rows))) / s, cy0 + py / s

        for _ in range(2):                               # наклон строк на высоте вырезки отличается от расчётного: по измеренному
            pg = conv.ocr(big_gray)                     # остаточному наклону вырезка поворачивается и читается снова
            left = []
            for l in (getattr(pg, 'lines', None) or []):
                b = _xywh(getattr(l, 'box', []))
                if len(b) == 4 and float(getattr(l, 'conf', 0) or 0) >= SMALL_CONF and b[2] - b[0] >= 0.4 * big.shape[1]:
                    left.append(_line_angle(big_gray, b))
            if len(left) < 2 or not 0.4 <= abs(float(np.median(left))) <= 3.0 or max(left) - min(left) > 0.5:
                break                                   # остаточный наклон строк одинаков — только тогда вырезка поворачивается целиком
            big, inv = _rotate_about(big, float(np.median(left)))
            backs.append(inv)
            big_gray = _to_gray(big)
        found = []
        for l in (getattr(pg, 'lines', None) or []):
            conf = float(getattr(l, 'conf', 0) or 0)
            text = str(getattr(l, 'text', '') or '').strip()
            b = _xywh(getattr(l, 'box', []))
            if len(b) != 4 or conf < SMALL_CONF or not text:
                continue
            if b[0] <= 1.5 or b[1] <= 1.5 or b[2] >= big.shape[1] - 1.5 or b[3] >= big.shape[0] - 1.5:
                continue                               # строка, срезанная краем вырезки, читается обрывком
            toks = text.split(' ')
            words = [t for t in toks if _word_like(t)]
            letters = sum(len(re.findall(r'[^\W\d_]', t)) for t in words)
            if len(words) < max(1, -(-len(toks) // 2)) or letters < 3 or len(toks) == 1 and len(re.findall(r'[^\W\d_]', text)) < 3:
                continue                               # подпись, росчерк: распознаватель уверенно выдаёт обрывок знаков
            if _ink_rows(big_gray, b) >= 2:
                continue                               # рамка в две строки: читается обрывок одной из них — рисунка она не лучше
            pts = [to_page(px, py) for px, py in ((b[0], b[1]), (b[2], b[1]), (b[0], b[3]), (b[2], b[3]))]
            em = _line_em(big_gray, b, None, text) / s
            found.append({'box': [min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)],
                          'ih': (b[3] - b[1]) / s, 'em': em, 'small': em < SMALL_INK * body_em,
                          'ang': theta(sum(p[1] for p in pts) / 4), 'text': text, 'conf': conf * 100.0})
        joint = ' '.join(f['text'] for f in found).upper()
        if not found or len(found) < 2 and len(found[0]['text'].split(' ')) < 2 or 'ЭЛЕКТРОННОЙ ПОДПИСЬЮ' in joint:
            continue                                   # знак подписи остаётся рисунком вместе со своей рамкой
        # чернило полосы: сколько его объяснено строками (повторного чтения и оставленными строками первого)
        ex = 0.3 * th
        ax0, ay0 = max(0, int(rx0 - ex)), max(0, int(ry0 - ex))
        ax1, ay1 = min(W, int(rx1 + ex) + 1), min(H, int(ry1 + ex) + 1)
        part = gray[ay0:ay1, ax0:ax1]
        paper = float(np.percentile(part, 90)) or 255.0
        ink = part < 0.6 * paper
        n_ink = int(np.count_nonzero(ink))
        if n_ink < 0.5 * th * th:
            continue
        gone, keep = [], []
        head = ry0 < 0.45 * H                          # шапка листа: мелкие строки в ней стоят каждая сами по себе, даже прочитанные
        for i, x in enumerate(lines):                  # строки вырезки: прочтённые уверенно остаются (повторное чтение их копии снимает),
            b = x['box']                               # обрывки внутри полосы уступают повторному чтению, по краям вырезки — нет
            if len(b) != 4 or not (cx0 <= (b[0] + b[2]) / 2 <= cx1 and cy0 <= (b[1] + b[3]) / 2 <= cy1):
                continue
            hit = [f for f in found if overlaps(b, f['box'])]
            inside = ax0 <= (b[0] + b[2]) / 2 <= ax1 and ay0 <= (b[1] + b[3]) / 2 <= ay1
            best = max(hit, key=lambda f: (same(f['text'], x['text']), min(b[3], f['box'][3]) - max(b[1], f['box'][1]))) if hit else None
            covered = sum(min(b[3], f['box'][3]) - max(b[1], f['box'][1]) for f in hit) >= 0.8 * (b[3] - b[1])
            scrap = bool(x.get('pic')) or not x['text'].strip() or x['conf'] < 60 or not _is_text(x) \
                or len(re.sub(r'[^a-zа-яё0-9]', '', x['text'].lower())) <= 2 and bool(hit)
            better = inside and best is not None and best['conf'] >= x['conf'] + 5 and not same(best['text'], x['text']) \
                and float(x.get('ih') or 0) >= 0.7 * th and x['conf'] >= 85 and not x.get('pic')   # строка листа — только явно лучшим чтением
            stack = head and best is not None and best['small']
            if strong(x) and not better and not stack:
                keep.append(i)
                if best is not None:                   # строка прочитана и так: остаётся рамка первого чтения, снимается одна её копия —
                    found.remove(best)                 # соседнюю строку шапки она лишь касается
            elif inside and (scrap or covered or better or stack):
                gone.append(i)                         # обрывок первого чтения замещён повторным (или не читается и заново)
                for f in hit:
                    f.setdefault('at', i)
            else:
                keep.append(i)
        norm = lambda t: re.sub(r'[^a-zа-яё0-9]', '', t.lower())
        firm = [(norm(lines[j]['text']), (lines[j]['box'][1] + lines[j]['box'][3]) / 2, lines[j]['box'][0], lines[j]['box'][2]) for j in keep
                if lines[j]['conf'] >= 85 and lines[j]['text'].strip()]
        found = [f for f in found if f['small'] or not rough and not any(
            (abs(jy - (f['box'][1] + f['box'][3]) / 2) < 0.6 * th and min(jx1, f['box'][2]) - max(jx0, f['box'][0]) >= 0.5 * min(jx1 - jx0, f['box'][2] - f['box'][0]))
            or len(jt) >= 8 and len(norm(f['text'])) >= 8 and difflib.SequenceMatcher(None, jt, norm(f['text'])).ratio() >= 0.7 for jt, jy, jx0, jx1 in firm)]
        if not found:                                  # строка текста листа, повторяющая прочитанную уверенно строку, ничего не добавляет
            continue
        cov = np.zeros(ink.shape, bool)
        for f in found + [lines[i] for i in keep]:
            b = f['box']
            xa, ya = int(max(ax0, b[0] - 0.08 * (b[2] - b[0]))), int(max(ay0, b[1] - 0.15 * (b[3] - b[1])))
            xb, yb = int(min(ax1, b[2] + 0.08 * (b[2] - b[0]))) + 1, int(min(ay1, b[3] + 0.15 * (b[3] - b[1]))) + 1
            cov[ya - ay0:max(ya - ay0 + 1, yb - ay0), xa - ax0:max(xa - ax0 + 1, xb - ax0)] = True
        if int(np.count_nonzero(ink & cov)) < SMALL_COVER * n_ink:
            continue                                   # это рисунок с надписями (печать, фото): остаётся рисунком
        for i in gone:                                 # обрывки первого чтения уступают место строкам повторного
            lines[i].update(text='', conf=0.0)
            lines[i].pop('pic', None)
        new = []
        for f in sorted(found, key=lambda f: (round((f['box'][1] + f['box'][3]) / (1.2 * th)), f['box'][0])):
            fx0, fy0, fx1, fy1 = [float(v) for v in f['box']]
            cy = (fy0 + fy1) / 2                         # рамка наклонной строки выше её чернила на спуск по диагонали: макету нужна
            ih = max(0.35 * th, min(1.3 * th, th * f['em'] / body_em)) if f['small'] else min(f['ih'], 1.2 * th)   # кегль мелкой строки — по её буквам
            item = {'box': [round(fx0, 1), round(cy - ih / 2, 1), round(fx1, 1), round(cy + ih / 2, 1)],   # строка (выровненная по своему углу), а не диагональ
                    'text': f['text'], 'conf': round(float(f['conf']), 1), 'ang': round(float(f['ang']), 2), 'ih': round(float(ih), 1)}
            if f['small']:
                item['rr'] = 1                          # мелкая печать: строка сама по себе, в макете её никто не приклеит
                new.append(item)
            else:                                       # строка текста листа встаёт на место той, что заменяет, — абзац не рвётся
                inserts.setdefault(f.get('at', next((i for i, x in enumerate(lines) if len(x['box']) == 4 and x['box'][3] > fy1), len(lines))), []).append(item)
        if new:
            at = min(gone) if gone else next((i for i, x in enumerate(lines) if len(x['box']) == 4 and x['box'][3] > ry0), len(lines))
            inserts.setdefault(at, [])[0:0] = new
            blocks.append({'label': 'Text', 'bbox': [min(x['box'][0] for x in new), min(x['box'][1] for x in new), max(x['box'][2] for x in new), max(x['box'][3] for x in new)],
                           'text': '\n'.join(x['text'] for x in new), 'rr': 1})
        drop.update(members)
        drop.update(i for i, p in enumerate(pictures) if i not in members and len(p) >= 5 and ax0 <= (p[0] + p[2]) / 2 <= ax1 and ay0 <= (p[1] + p[3]) / 2 <= ay1)
        done.append([ax0, ay0, ax1, ay1])
        # чернило полосы вне строк (печать поверх мелкой печати, росчерк) остаётся рисунком — своими кусками
        n, lab, st, _ = cv2.connectedComponentsWithStats((ink & ~cov).astype(np.uint8), connectivity=8)
        parts = []
        for c in range(1, n):
            x, y, pw, ph, a = (int(v) for v in st[c])
            if min(pw, ph) >= 0.4 * th and max(pw, ph) >= 0.5 * th and a >= 0.2 * th * th:
                parts.append([ax0 + x, ay0 + y, ax0 + x + pw, ay0 + y + ph])
        merged = []                                    # куски одного предмета (дуги печати) — один рисунок
        for p in sorted(parts, key=lambda p: (p[1], p[0])):
            near = next((q for q in merged if p[0] - 0.6 * th < q[2] and q[0] - 0.6 * th < p[2] and p[1] - 0.6 * th < q[3] and q[1] - 0.6 * th < p[3]), None)
            if near:
                near[:] = [min(near[0], p[0]), min(near[1], p[1]), max(near[2], p[2]), max(near[3], p[3])]
            else:
                merged.append(p)
        residual.extend([round(float(v), 1) for v in p] + ['blob' if min(p[2] - p[0], p[3] - p[1]) > 0.6 * th else 'thin'] for p in merged)
    if inserts:
        out = []
        for i, x in enumerate(lines):
            out.extend(inserts.get(i, []))
            out.append(x)
        out.extend(inserts.get(len(lines), []))
        lines[:] = out
        moved = lambda k: k + sum(len(new) for at, new in inserts.items() if at <= k)
        for t in tables:                              # клетки таблиц указывают номерами строк: номера сдвинулись
            for r in t['rows']:
                for c in r['cells']:
                    if c.get('lines'):
                        c['lines'] = [moved(k) for k in c['lines']]
    if drop or residual:
        pictures[:] = [p for i, p in enumerate(pictures) if i not in drop] + residual
        pictures.sort(key=lambda b: (b[1], b[0]))
    return blocks


def layout_image_bytes(data):
    """/layout: растр страницы текстового PDF и фрагменты её текстового слоя → макет (без распознавания)."""
    import base64 as _b64
    import cv2
    import numpy as np
    req = json.loads(data.decode('utf-8'))
    img_b64 = str(req.get('image') or '').split(',', 1)[-1]
    img = cv2.imdecode(np.frombuffer(_b64.b64decode(img_b64), np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError('Не удалось прочитать изображение')
    frags = [f for f in (req.get('frags') or []) if isinstance(f, (list, tuple)) and len(f) >= 4]
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    images = [list(im[:4]) for im in (req.get('images') or []) if isinstance(im, (list, tuple)) and len(im) >= 4 and all(num(v) for v in im[:4])]
    soft = [w for w in (req.get('soft') or []) if isinstance(w, str)]
    res = _text_layout(frags, _to_gray(img), img, images=images, soft=soft)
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
        page, final, rot, skew, levelled = align_and_ocr(conv, img)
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
    text_h = _text_height(lines)
    tables, pictures, frame, shades = [], [], None, []
    mark_boxes = []                                                   # рамки подписей-маркеров — таблицы из одной клетки
    if len(lines) >= 2 and text_h > 0:
        try:                                                         # расчерченные таблицы: структура с линеек
            found, marks, frames = _ruled_tables(gray, [x['box'] for x in lines], text_h)
            tables = found
            for k, t in marks.items():
                lines[k]['t'] = t
            frame = frames[0] if frames else None
            # рамка в одну клетку не больше пяти процентов листа — подпись-маркер («документ подписан электронной подписью»)
            mark_boxes = [[float(v) for v in t['bbox']] for t in tables if len(t['rows']) == 1 and len(t['rows'][0]['cells']) == 1
                          and (t['bbox'][2] - t['bbox'][0]) * (t['bbox'][3] - t['bbox'][1]) < 0.05 * gray.shape[0] * gray.shape[1]]
        except Exception as e:                                       # таблицы — только дополнение к строкам
            INDRA.setdefault('warnings', []).append(f'tables: {type(e).__name__}: {e}'[:200])

        def micro(x):
            """Микропечать внутри рамки-маркера (в полтора раза мельче строк листа): движок читает её обрывками
            («КУМЕНТ ПОД», «Владелен:»), текстом она не годится — остаётся рисунком вместе с рамкой."""
            return bool(x.get('ih')) and float(x['ih']) < 0.6 * text_h and \
                any(a <= x['box'][0] and x['box'][2] <= c and b <= x['box'][1] and x['box'][3] <= d for a, b, c, d in mark_boxes)

        try:                                                         # всё, что не текст и не линейки, — рисунок
            text_lines = [x for x in lines if _is_text(x) and not micro(x)]
            emitted = [{'box': x['box'], 'i': lines.index(x), 't': x.get('t')} for x in text_lines]
            pictures, embed, frame, shade_boxes = _page_graphics(gray, emitted, [r for t in tables for r in t['rules']], text_h, color=final, tables=tables,
                                                      protect=[x['box'] for x in lines])
            shades = shade_boxes
            for x in lines:                                          # обрывки, микропечать маркера и подпись внутри схемы/сетки — рисунок, не текст
                if x['text'].strip() and x['conf'] >= 45 and (not _is_text(x) or micro(x) or lines.index(x) in embed):
                    x['pic'] = 1
        except Exception as e:
            INDRA.setdefault('warnings', []).append(f'pictures: {type(e).__name__}: {e}'[:200])
        small = []
        try:                                                         # мелкая печать, вышедшая рисунком, читается заново
            zones = [[float(v) for v in t['bbox']] for t in tables] + mark_boxes
            zones += [[z[0], 0.0, z[2], float(gray.shape[0])] for z in zones if z[2] - z[0] >= 0.5 * gray.shape[1]]
            small = _reread_small(conv, final, gray, lines, pictures, text_h, zones, tables, levelled)
        except Exception as e:                                       # повторное чтение — только улучшение, его сбой не мешает распознаванию
            INDRA.setdefault('warnings', []).append(f'small: {type(e).__name__}: {e}'[:200])
        try:                                                         # знаки чужой азбуки, одинокий знак в клетке, графа «Ед. изм.»
            _fix_cells(conv, gray, lines, pictures, text_h, tables)
        except Exception as e:
            INDRA.setdefault('warnings', []).append(f'cells: {type(e).__name__}: {e}'[:200])
    blocks = []
    for b in (getattr(page, 'blocks', None) or []):
        get = (lambda k: b.get(k)) if isinstance(b, dict) else (lambda k: getattr(b, k, None))
        blocks.append({'label': str(get('label') or ''), 'bbox': _xywh(get('bbox') or []), 'text': str(get('text') or '')})
    for sb in small:                                     # блок перечитанной печати встаёт в порядок чтения — перед первым блоком ниже него
        at = next((i for i, b in enumerate(blocks) if len(b['bbox']) == 4 and b['bbox'][1] >= sb['bbox'][1] - 1), len(blocks))
        blocks.insert(at, sb)
    out = {'ok': True, 'engine': 'indra', 'width': int(final.shape[1]), 'height': int(final.shape[0]),
           'rotation': rot, 'deskew': skew, 'aligned': None, 'lines': lines, 'blocks': blocks, 'tables': tables,
           'pictures': pictures, 'frame': frame, 'shades': shades,
           'text': str(getattr(page, 'text', '') or ''), 'markdown': str(getattr(page, 'markdown', '') or '')}
    if rot or skew or levelled:                                      # клиент покажет/встроит уже выпрямленную картинку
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


PICK_MAX_BYTES = 160 * 1024 * 1024    # /pick несёт PDF и оба DOCX в base64; запрос больше — сравнивать нечем


def pdf_info_bytes(data):
    """/pdfinfo — о каждой странице то, чего не даёт pdf.js: слова текстового слоя с мягким дефисом (pdf.js его
    выбрасывает, а на странице это напечатанный дефис) и рамки картинок (светлые части фото чернила не дают).
    Координаты — показанной страницы (с её поворотом), в пунктах; рамки крупнее полстраницы (фон, скан с текстовым
    слоем) не возвращаются: страница — не рисунок."""
    import fitz  # PyMuPDF ставится вместе с pdf2docx
    if not data.startswith(b'%PDF-'):
        raise BadInput('это не PDF')

    def proper(r):                                      # поворот страницы даёт координаты в обратном порядке
        return fitz.Rect(min(r.x0, r.x1), min(r.y0, r.y1), max(r.x0, r.x1), max(r.y0, r.y1))

    pages = []
    with fitz.open(stream=data, filetype='pdf') as doc:
        for page in doc:
            w, h = page.rect.width, page.rect.height          # страница как её показывают (с её поворотом)
            shown = fitz.Rect(0, 0, w, h)
            images = []
            for info in page.get_image_info():                # рамка картинки дана в неповёрнутых координатах
                r = proper(fitz.Rect(info['bbox']) * page.rotation_matrix) & shown
                if r.is_valid and r.width > 2 and r.height > 2 and r.get_area() < 0.5 * w * h:
                    images.append([round(v, 1) for v in r])
            pages.append({'w': round(w, 1), 'h': round(h, 1), 'soft': [wd[4] for wd in page.get_text('words') if '\xad' in wd[4]],
                          'images': images})
    return {'ok': True, 'pages': pages}


def pick_best(body):
    """Запрос /pick: {pdf, variants: [{label, docx, readsScans}]} — файлы в base64. Здесь проверяются
    подписи файлов, сверяет варианты с PDF univerter_fidelity.pick_docx."""
    try:
        req = json.loads(body.decode('utf-8'))
        pdf = base64.b64decode(''.join(str(req['pdf']).split()), validate=True)
        variants = [{'label': str(v.get('label') or 'вариант'),
                     'data': base64.b64decode(''.join(str(v['docx']).split()), validate=True),
                     'readsScans': bool(v.get('readsScans', True))} for v in req['variants']]
    except Exception as e:
        raise BadInput(f'неверный запрос: {type(e).__name__}: {e}'[:300])
    if not pdf.startswith(b'%PDF-'):
        raise BadInput('в поле pdf не PDF')
    if not 1 <= len(variants) <= 4:
        raise BadInput('нужен хотя бы один вариант')
    for v in variants:
        if not v['data'].startswith(b'PK'):
            raise BadInput(f'вариант «{v["label"]}» — не DOCX')
    return fid.pick_docx(pdf, variants)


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
        if url.path not in ('/convert', '/ocr', '/layout', '/pick', '/pdfinfo'):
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
        limit = PICK_MAX_BYTES if url.path == '/pick' else MAX_BYTES
        if length > limit:
            self._drain_body(length)
            return self._json(413, {'error': f'запрос больше {limit // 1048576} МБ'})

        td = tempfile.mkdtemp(prefix='univerter_req_')
        try:
            src = Path(td) / ('input.json' if url.path in ('/layout', '/pick') else 'input.docx' if to == 'pdf' else 'input.pdf')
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

            if url.path == '/pick':                       # два DOCX одного PDF: какой сохранил содержание
                try:
                    return self._json(200, pick_best(src.read_bytes()))
                except BadInput as e:
                    return self._json(422, {'error': str(e)[:400], 'code': 'bad_input'})
                except Exception as e:
                    return self._json(500, {'error': f'{type(e).__name__}: {e}'[:400]})

            if url.path == '/pdfinfo':                   # слова с мягким дефисом и рамки картинок — по страницам PDF
                try:
                    return self._json(200, pdf_info_bytes(src.read_bytes()))
                except BadInput as e:
                    return self._json(422, {'error': str(e)[:400], 'code': 'bad_input'})
                except Exception as e:
                    return self._json(500, {'error': f'{type(e).__name__}: {e}'[:400]})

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
