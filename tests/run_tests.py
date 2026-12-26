#!/usr/bin/env python3
"""
Регрессионные тесты Univerter (работают в настоящем браузере, без интернета).

Запуск (из любой папки):
    pip install playwright
    playwright install chromium
    python tests/run_tests.py

Нужны только Python и Playwright. Необязательно: утилиты qpdf и pdftotext (poppler) —
если они есть, дополнительно проверяется текстовый слой PDF; если нет — эти проверки пропускаются.
Библиотеки с CDN (Tesseract, pdf.js, jsPDF …) не нужны: проверяется то, что работает без них.
"""
import base64
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sys.exit('Не установлен Playwright: pip install playwright && playwright install chromium')

ROOT = Path(__file__).resolve().parent.parent
URL = (ROOT / 'Univerter_HTML' / 'web' / 'Univerter.html').as_uri()
SERVER_PY = ROOT / 'Univerter_HTML' / 'server' / 'univerter_server.py'
passed = failed = skipped = 0


def make_png(w, h):                                        # белый PNG без внешних библиотек
    import struct, zlib
    raw = b''.join(b'\x00' + b'\xff\xff\xff' * w for _ in range(h))
    def chunk(tag, data): return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')


def check(label, ok, detail=''):
    global passed, failed
    if ok:
        passed += 1
        print(f'  ✓ {label}')
    else:
        failed += 1
        print(f'  ✗ {label}  {detail}')


def skip(label, why):
    global skipped
    skipped += 1
    print(f'  – {label}  (пропущено: {why})')


def section(title):
    print(f'\n{title}')


def wait_idle(pg, timeout=30000):
    """Ждём конца конвертации. Одного состояния кнопок мало: обработчик кнопки сначала опрашивает движок
    и лишь потом их блокирует, и проверка срабатывала в этом окне — до начала конвертации. Флаг
    isProcessing ставится синхронно, ещё до первого await, поэтому к моменту возврата click() он уже поднят."""
    pg.wait_for_function("isProcessing === false && document.getElementById('stopBtn').disabled && !document.getElementById('convertBtn').disabled", timeout=timeout)


# ----------------------------------------------------------------------------- данные
AUTO = ["IMG_1234.jpg", "scan001.pdf", "Скан 2.pdf", "Снимок экрана 2024-01-01 в 12.00.00.png", "Документ1.docx",
        "photo_2024-01-01_12-00-00.jpg", "Новый документ.docx", "IMG-20240101-WA0001.jpg", "Книга1.xlsx", "123.pdf"]
MEANINGFUL = ["Скан договора аренды.pdf", "Фото с отпуска.jpg", "Договор аренды.docx", "report_final.pdf", "Книга рецептов.pdf",
              "Презентация проекта.pdf", "Копия договора.pdf", "Invoice.pdf"]

CORPUS = [  # (метка, текст, ожидаемое имя)
    ("Договор аренды (стороны прописью)",
     "ДОГОВОР АРЕНДЫ № 15\nнежилого помещения\nг. Москва                                   12 марта 2024 г.\nОбщество с ограниченной ответственностью «Ромашка», именуемое в дальнейшем «Арендодатель», и ООО «Лютик», именуемое в дальнейшем «Арендатор», заключили настоящий договор.\n1. Предмет договора. Срок аренды до 31.12.2025.\nПодписи сторон",
     "2024-03-12 Договор аренды № 15 нежилого помещения — Ромашка, Лютик"),
    ("Счёт на фирменном бланке",
     "ООО «Ромашка»\n125009, г. Москва, ул. Тверская, д. 1\nИНН 7701234567  КПП 770101001  БИК 044525225\nСчёт на оплату № 45 от 12.03.2024\nПоставщик: ООО «Ромашка»\nПокупатель: ИП Иванов Иван\nИтого к оплате: 5 000 руб. Срок оплаты до 20.03.2024.",
     "2024-03-12 Счёт на оплату № 45 — Ромашка, Иванов Иван"),
    ("Акт сверки за квартал",
     "АКТ СВЕРКИ\nвзаиморасчётов за период с 01.01.2024 по 31.03.2024\nмежду ООО «Альфа» и ООО «Бета»\nМы, нижеподписавшиеся, составили настоящий акт.",
     "2024-Q1 Акт сверки взаиморасчётов — Альфа, Бета"),
    ("Кассовый чек (дата с двузначным годом и временем)",
     "ООО \"МАГНИТ\"\nКАССОВЫЙ ЧЕК\nПРИХОД\nИТОГО 1 234,50\nФН 9999078900001234 ФД 12345 ФПД 123456789\n12.03.24 14:35",
     "2024-03-12 Кассовый чек — Магнит"),
    ("Резюме (дата рождения — не дата документа)",
     "Иванов Иван Иванович\nРезюме\nОпыт работы: 2019–2024 ООО «Ромашка», инженер\nОбразование: МГУ\nНавыки: Python, SQL\nДата рождения: 01.01.1990",
     "Резюме — Иванов Иван"),
    ("Заголовок не про тип → имя по содержанию",
     "Спецификация поставки\nКоличество и цены указаны ниже.\n" + "\n".join(f"{i} | Позиция {i} | {i*100}" for i in range(1, 9)) +
     "\nИтого к оплате: 15 000 руб. Назначение платежа: оплата по счёту на оплату № 77 от 02.04.2024. Счёт на оплату выставлен ООО «Альфа».",
     "2024-04-02 Счёт на оплату № 77 — Альфа"),
    ("Только срок — даты нет", "Памятка по оплате\nОплатить необходимо до 31.12.2024. Срок оплаты до 20.03.2025.", "Памятка по оплате"),
    ("ЛОЖНАЯ ДАТА: номер пункта «5.12.10»",
     "ПРОТОКОЛ СОВЕЩАНИЯ\n5.12.10 Порядок расчётов между сторонами.\n5.12.11 Ответственность сторон.\nСлушали: Иванова. Постановили: принять.",
     "Протокол совещания"),
    ("ЛОЖНАЯ ДАТА: версия «2.10.24»",
     "Руководство пользователя\nВерсия 2.10.24 программы Альфа.\nИнструкция по установке и настройке.",
     "Руководство пользователя"),
    ("Контроль: настоящая дата рядом со словом «от»",
     "ПРОТОКОЛ СОВЕЩАНИЯ\nот 05.12.24\nСлушали: Иванова. Постановили: принять.",
     "2024-12-05 Протокол совещания"),
    ("Мусор OCR", "12 34 56 ... --- 7 8 9", None),
]

TXT_CONTRACT = ("ДОГОВОР АРЕНДЫ № 15\nнежилого помещения\nг. Москва 12 марта 2024 г.\n"
                "ООО «Ромашка», именуемое в дальнейшем «Арендодатель», и ООО «Лютик». Предмет договора.")

with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
    tmp = Path(tmp)
    browser = pw.chromium.launch()
    page = browser.new_page(viewport={'width': 1600, 'height': 1000})
    page_errors = []
    page.on('pageerror', lambda e: page_errors.append(str(e)[:140]))
    page.on('dialog', lambda d: (page_errors.append('DIALOG: ' + d.message[:80]), d.dismiss()))
    page.goto(URL, wait_until='load')
    page.wait_for_timeout(800)

    # ------------------------------------------------------------------ 1
    section('1. Страница')
    check('галочка «Умное переименование» включена по умолчанию', page.is_checked('#renameFiles'))
    check('встроенный шрифт на месте', page.evaluate("(getEmbeddedFontBytes() || []).length") > 20000)
    ids = page.evaluate("[...document.querySelectorAll('[id]')].map(e => e.id)")
    check('нет повторяющихся id', len(ids) == len(set(ids)))
    page.click('.mode-option:has(.mode-title:text-is("PDF → DOCX"))')
    check('клик по режиму сразу меняет «Выбран режим»', 'PDF → DOCX' in page.inner_text('#currentMode'))
    check('колонки режимов выровнены по верху и низу', page.evaluate(
        "()=>{const L=[...document.querySelectorAll('.modes.stack .mode-option')].map(e=>e.getBoundingClientRect()),"
        "G=[...document.querySelectorAll('.modes.grid9 .mode-option')].map(e=>e.getBoundingClientRect());"
        "return Math.abs(L[0].top-G[0].top)<1&&Math.abs(L[2].bottom-G[8].bottom)<1}"))

    # ------------------------------------------------------------------ 2
    section('2. Правила автоимён (что переименовывать, а что оставлять)')
    res = page.evaluate("n => n.map(x => [x, hasMeaningfulName(x)])", AUTO + MEANINGFUL)
    bad = [n for n, g in res if (n in AUTO and g) or (n in MEANINGFUL and not g)]
    check(f'{len(res)} имён классифицированы верно', not bad, str(bad))

    # ------------------------------------------------------------------ 3
    section('3. Имя по содержимому (тип, дата, номер, стороны)')
    for label, text, exp in CORPUS:
        r = page.evaluate("t => analyzeDocument(t, {})", text)
        got = r['name'] if r else None
        check(label, got == exp, f'получено {got!r}, ожидалось {exp!r}')

    # ------------------------------------------------------------------ 4
    section('4. Имена файлов (Windows)')
    cases = {'CON.md': '_CON.md', 'nul': '_nul', 'Com1.txt': '_Com1.txt', 'имя .md': 'имя.md', 'a..md': 'a.md',
             'Договор: «тест» / проверка?.md': 'Договор_ «тест» _ проверка_.md', 'Controller.md': 'Controller.md'}
    for src, exp in cases.items():
        got = page.evaluate("s => sanitizeFileName(s)", src)
        check(f'{src!r} → {exp!r}', got == exp, f'получено {got!r}')
    today = page.evaluate("(()=>{const d=new Date();return `${d.getFullYear()}${String(d.getMonth()+1).padStart(2,'0')}${String(d.getDate()).padStart(2,'0')}`})()")
    page.click('.mode-option:has(.mode-title:text-is("Все в MD"))')
    page.set_input_files('#fileInput', [{'name': 'IMG_1.txt', 'mimeType': 'text/plain', 'buffer': b'12 34 56'}])
    page.wait_for_timeout(700)
    shown = page.evaluate("document.querySelector('#fileList .file-new-name').textContent")
    check('{дата} в шаблоне — местная дата', today in shown, f'{shown!r} / {today}')

    # ------------------------------------------------------------------ 4a
    section('4a. ZIP: время файлов в архиве')
    zt = page.evaluate("""async () => {
        const d = new Date(2026, 0, 15, 10, 30, 0);
        const z = new JSZip(); z.file('a.txt', 'x', { date: zipLocalDate(d) });
        const back = await JSZip.loadAsync(await z.generateAsync({ type: 'blob' })).then(z2 => z2.file('a.txt').date);
        return { got: [back.getUTCDate(), back.getUTCHours(), back.getUTCMinutes()], want: [d.getDate(), d.getHours(), d.getMinutes()] };
    }""")
    check('JSZip по умолчанию пишет UTC — в архиве должно лежать местное время', zt['got'] == zt['want'], str(zt))

    # ------------------------------------------------------------------ 5
    section('5. Fallback возвращает массив страниц (PDF → Картинка)')
    r = page.evaluate("""async () => {
        filesToProcess.length = 0; fileList.innerHTML = '';
        const item = { file: new File([new Uint8Array([1])], 'a.pdf'), action: 'convert', targetExt: 'png', newName: 'a.png', namingMethod: 'kept', result: null };
        filesToProcess.push(item);
        const li = document.createElement('li'); li.dataset.index = 0; li.innerHTML = '<div class="file-name">a</div><div class="file-new-name">x</div>'; fileList.appendChild(li);
        window.createFallbackResult = async () => [{ name: 'a_стр1.png', blob: new Blob(['1']), fallbackReason: 'p1' }, { name: 'a_стр2.png', blob: new Blob(['2']), fallbackReason: 'p2' }];
        const out = await applyFallbackOrError(0, item, { title: 't', message: 'm', attempts: [], type: 'unknown' });
        window.createFallbackResult = async () => ({ name: 'x.md' });      // без blob — должно быть ошибкой
        const bad = await applyFallbackOrError(0, { ...item, result: null }, { title: 't', message: 'm', attempts: [], type: 'unknown' });
        return { out, names: (item.result || []).map(x => x.name), bad };
    }""")
    check('массив страниц принят как успех', r['out'] == 'fallback' and r['names'] == ['a_стр1.png', 'a_стр2.png'], str(r))
    check('результат без blob по-прежнему считается ошибкой', r['bad'] == 'error')

    # ------------------------------------------------------------------ 6
    section('6. Сквозной прогон: реальные TXT → MD с переименованием по содержимому')
    page.reload(wait_until='load'); page.wait_for_timeout(700)
    files = [("scan001.txt", TXT_CONTRACT.encode('utf-8')),
             ("IMG_5.txt", "Счёт на оплату № 45 от 12.03.2024\nПоставщик: ООО «Альфа»\nИтого к оплате: 5000 руб.".encode('utf-8')),
             ("Договор аренды.txt", TXT_CONTRACT.encode('utf-8')),
             ("scan002.txt", TXT_CONTRACT.encode('cp1251')),
             ("IMG_6.txt", b"12 34 56\n---")]
    page.set_input_files('#fileInput', [{'name': n, 'mimeType': 'text/plain', 'buffer': d} for n, d in files])
    page.wait_for_timeout(900)
    page.click('#convertBtn')
    wait_idle(page)
    names = page.evaluate("convertedFiles.map(f => f.name)")
    check('файл с автоименем получил имя по договору', '2024-03-12 Договор аренды № 15 нежилого помещения — Ромашка, Лютик.md' in names, str(names))
    check('счёт: дата и номер в имени', '2024-03-12 Счёт на оплату № 45 — Альфа.md' in names)
    check('Windows-1251 прочитан верно (совпадение → _2)', '2024-03-12 Договор аренды № 15 нежилого помещения — Ромашка, Лютик_2.md' in names)
    check('осмысленное имя не тронуто', 'Договор аренды.md' in names)
    check('нет текста → остаётся имя по шаблону', any(n.endswith('_MD_005.md') or '_MD_' in n for n in names))

    # ------------------------------------------------------------------ 7
    section('7. Безопасность: враждебное имя и содержимое не превращаются в HTML')
    page.reload(wait_until='load'); page.wait_for_timeout(600)
    page.set_input_files('#fileInput', [{'name': '"><img src=x onerror=alert(1)><b>x</b>.txt', 'mimeType': 'text/plain',
                                          'buffer': 'ДОГОВОР № 5\nПредмет договора. именуемое в дальнейшем "<script>alert(2)</script>"'.encode()}])
    page.wait_for_timeout(800); page.click('#convertBtn'); page.wait_for_timeout(2500)
    injected = page.evaluate("document.querySelectorAll('#fileList img, #fileList script, #fileList b').length")
    check('в списке нет внедрённых элементов, диалоги не открывались', injected == 0 and not [e for e in page_errors if e.startswith('DIALOG')])

    # ------------------------------------------------------------------ 8
    section('8. PDF из картинки: невидимый текстовый слой')
    JS = """async ({W, H, rows}) => {
        const c = document.createElement('canvas'); c.width = W; c.height = H;
        const x = c.getContext('2d'); x.fillStyle = '#fff'; x.fillRect(0, 0, W, H); x.fillStyle = '#000'; x.font = '34px sans-serif';
        const wordLines = [];
        rows.forEach((txt, r) => { const y = 70 + r * 80; let px = 60; const line = [];
            for (const w of txt.split(' ')) { const wd = x.measureText(w).width; x.fillText(w, px, y);
                line.push({ text: w, bbox: { x0: px, y0: y - 30, x1: px + wd, y1: y + 10 } }); px += wd + x.measureText(' ').width; }
            wordLines.push(line); });
        const res = await createPdfWithTextLayer(null, { canvas: c, wordLines, text: rows.join('\\n') }, 't');
        const buf = new Uint8Array(await res.blob.arrayBuffer()); let bin = '';
        for (let i = 0; i < buf.length; i += 8192) bin += String.fromCharCode.apply(null, buf.subarray(i, i + 8192));
        return { b64: btoa(bin), words: res.textLayerLines };
    }"""
    rows = ["СЧЁТ НА ОПЛАТУ № 45 от 12.03.2024", "Поставщик: ООО «Ромашка»", "Invoice total 5000 EUR", "Україна: Їжак, Єнот, Ґанок"]
    out = page.evaluate(JS, {'W': 900, 'H': 600, 'rows': rows})
    pdf = tmp / 'layer.pdf'
    pdf.write_bytes(base64.b64decode(out['b64']))
    check('слой построен без jsPDF и без сети', out['words'] == sum(len(r.split(' ')) for r in rows), f"слов: {out['words']}")
    if shutil.which('qpdf'):
        r = subprocess.run(['qpdf', '--check', str(pdf)], capture_output=True, text=True)
        check('qpdf: PDF структурно корректен', 'No syntax or stream encoding errors' in (r.stdout + r.stderr))
    else:
        skip('qpdf --check', 'qpdf не установлен')
    if shutil.which('pdftotext'):
        txt = subprocess.run(['pdftotext', '-layout', str(pdf), '-'], capture_output=True, text=True).stdout
        check('pdftotext извлекает весь текст (рус., англ., укр.)', ' '.join(txt.split()) == ' '.join(' '.join(rows).split()), repr(' '.join(txt.split())))
    else:
        skip('pdftotext', 'poppler не установлен')

    # ------------------------------------------------------------------ 9
    section('9. Сторож загрузки: страница без своих скриптов сообщает причину')
    check('при нормальном запуске предупреждение скрыто и страница помечена как готовая',
          page.evaluate("document.getElementById('loadBanner').hidden && window.__univerterReady === true"))
    lonely = tmp / 'lonely'; lonely.mkdir()
    shutil.copy(ROOT / 'Univerter_HTML' / 'web' / 'Univerter.html', lonely / 'Univerter.html')   # .js-файлов рядом нет (как при открытии из ZIP)
    p2 = browser.new_page(); p2.goto((lonely / 'Univerter.html').as_uri(), wait_until='load'); p2.wait_for_timeout(1200)
    shown = p2.evaluate("(() => { const b = document.getElementById('loadBanner'); return { visible: !b.hidden, text: b.innerText }; })()")
    check('без .js-файлов видна красная плашка с именами файлов и советом', shown['visible'] and 'Univerter-core.js' in shown['text'] and 'Univerter-convert.js' in shown['text'] and 'ZIP' in shown['text'], shown['text'][:80])
    p2.close()

    # ------------------------------------------------------------------ 10
    section('10. Пробелы между буквами и осмысленность текста')
    spacing = {'С у м м ы  п р о п и с ь ю  з а  к а ж д ы й  д е н ь': 'Суммы прописью за каждый день',
               'Д О Г О В О Р': 'ДОГОВОР', '2 0 2 4': '2024', 'в т.ч. 5 шт': 'в т.ч. 5 шт', 'обычный   текст  с  пробелами': 'обычный текст с пробелами'}
    for src, exp in spacing.items():
        got = page.evaluate("s => normalizeSpacing(s)", src)
        check(f'{src!r} → {exp!r}', got == exp, f'получено {got!r}')

    LINE = lambda box, text, conf: {'box': box, 'text': text, 'conf': conf}
    RES = {'lines': [LINE([40, 30, 700, 70], 'ПРОТОКОЛ ОСМОТРА МЕСТА ПРОИСШЕСТВИЯ', 96), LINE([40, 90, 700, 120], 'Фиксация обстановки при входе в пом. № 25 (ООО «Наш Двор»)', 93),
                     LINE([40, 130, 700, 160], 'С у м м ы  п р о п и с ь ю', 88), LINE([40, 300, 300, 330], '¢d pre LC gasp?', 31),
                     LINE([40, 340, 700, 370], 'i (подпись понятого) Kel Fotecns 5 с easy Epa cer died adr pel ne CLR rel? LAC id REA £ REN LE pe', 33),
                     LINE([40, 380, 300, 410], '7 М rgoxnmy АД. 9-9, 9)', 29), LINE([40, 420, 300, 450], 'Ea бан,', 40), LINE([40, 560, 200, 580], 'стр. 3', 90)],
           'blocks': [{'label': 'Section-Header', 'bbox': [40, 30, 700, 70]}, {'label': 'Text', 'bbox': [40, 90, 700, 160]}, {'label': 'Page-Footer', 'bbox': [40, 555, 200, 585]}]}
    f = page.evaluate("r => formatIndraResult(r)", RES)
    NOISE = ['¢', 'gasp', 'rgoxnmy', 'Fotecns', 'Epa', 'стр. 3', 'REA', '£']
    check('мусор и колонтитул «стр. 3» убраны из текста', not [n for n in NOISE if n in f['text']], f['text'][:80])
    check('заголовок по разметке страницы найден и отмечен «##»', f['headings'] == ['ПРОТОКОЛ ОСМОТРА МЕСТА ПРОИСШЕСТВИЯ'] and f['text'].startswith('## ПРОТОКОЛ'))
    check('разряженный текст склеен по словам', 'Суммы прописью' in f['text'])
    check('картинка с полезным текстом признана полезной', f['quality']['useful'])
    junk = page.evaluate("r => formatIndraResult(r)", {'lines': RES['lines'][3:7], 'blocks': []})
    check('картинка из одного мусора: «полезной информации нет»', not junk['quality']['useful'] and junk['text'] == '')

    section('10a. Языковая проверка распознавания (псевдослова, чужой алфавит, обрезок фото)')
    # строки на разных высотах (на одной они считаются частями одной строки); строка — текст (уверенность 95),
    # (текст, x0, x1) — строка у края, (текст, x0, x1, уверенность) — строка с иной уверенностью
    FORM = lambda rows, width=800: {'lines': [{'box': [r[1], 40 + i * 40, r[2], 70 + i * 40], 'text': r[0], 'conf': r[3]}
                                              for i, r in enumerate((t, 40, 700, 95) if isinstance(t, str) else (tuple(t) + (95,))[:4] for t in rows)],
                                    'blocks': [], 'width': width, 'height': 40 + len(rows) * 40}
    fr = lambda rows, width=800: page.evaluate("r => formatIndraResult(r)", FORM(rows, width))
    g = fr(['Дознаватель отдела надзорной деятельности Тосненского района', 'старший лейтенант внутренней службы Требушков А.С.'])
    check('печатный русский текст надёжен', g['quality']['reliable'] and g['quality']['mode'] == 'ru', str(g['quality']))
    h = fr(['Бланк 1.8. 47 J.A.', '(подпись понятого) (подпись понятого)', '6 luge bunnis quoreet omen, rapis dono nons',
            'hooga noten suo bemportas nog man', ('Варени озаних кодена гаеникио вопранона', 40, 700, 86),   # почерк: уверенность ниже 93
            'Лица, участвующие в следственном действии, были заранее предупреждены'])
    check('латиница на русском бланке — шум', 'luge' not in h['text'] and 'hooga' not in h['text'], h['text'][:90])
    check('строка из одних псевдослов отброшена', 'озаних' not in h['text'], h['text'][:90])
    # словарь мал: уверенно прочитанная строка из незнакомых ему слов (фамилии, термины) — настоящая
    names = fr(['Заключение экспертизы: исследование оборудования', 'Проведение измерений сопротивления изоляции',
                'Замятин Александр Юрьевич', 'дефектоскопии в ФГБУ СЭУ ФПС ИПЛ по г. Санкт-Петербургу.',
                'компьютер и обрабатывается специализированным рентгеновским излучением', 'Адрес: 187000, г. Тосно, пр. Ленина, д. 16а'])
    check('уверенные строки с незнакомыми словарю словами (фамилии, термины, адрес) сохранены',
          all(w in names['text'] for w in ['Замятин', 'дефектоскопии', 'специализированным', 'Ленина']) and names['quality']['reliable'], names['text'])
    check('настоящие строки сохранены', '(подпись понятого)' in h['text'] and 'Лица, участвующие' in h['text'], h['text'][:90])
    check('доля текста, пережившего проверку, посчитана', 0.2 < h['quality']['keptShare'] < 0.7 and h['quality']['detectedLines'] == 6, str(h['quality']))
    lat = fr(['valmonda sondoras 5 andradi renterea omanoa oper', 'morni odontine namentar this mounterigo',
              'condanos nordo mara meta enotenth orono mangarus', 'erors notre odendu commanizza agenadne moniug',
              'propolith monoming thados imammon ing toge'])
    check('страница из латинских псевдослов: тексту не верим', not lat['quality']['reliable'] and lat['text'] == '', str(lat['quality']) + lat['text'][:60])
    en = fr(['This agreement is entered into by and between the parties.', 'The total amount due under this contract is specified below.'])
    check('английская страница надёжна', en['quality']['reliable'] and en['quality']['mode'] == 'en', str(en['quality']))
    f = fr(['Le présent contrat est conclu entre les deux parties.', 'Les obligations du contrat sont définies ci-dessous.',
            'Le montant total est fixé à douze mille euros.'])
    check('французскую страницу русский и английский словари не судят', f['quality']['mode'] == 'other' and f['quality']['reliable'] and 'obligations' in f['text'], str(f['quality']) + f['text'][:60])
    uk = fr(['Цей договір укладено між двома сторонами.', "Зобов'язання сторін визначені нижче.", 'Загальна сума становить дванадцять тисяч гривень.'])
    check('украинскую страницу русский словарь не судит', uk['quality']['mode'] == 'other' and uk['quality']['reliable'] and 'Зобов' in uk['text'], str(uk['quality']) + uk['text'][:60])
    crop = fr([('итанки, д.59 00', 0, 290), ('Ленинградской', 0, 200), ('Всеволожский', 0, 250), ('филактической', 0, 260),
               ('се – «Общество»),', 0, 280), ('нградская область,', 0, 290)], width=300)
    check('обрезок фото: строки упираются в край — тексту не верим', crop['quality']['cropped'] and not crop['quality']['reliable'], str(crop['quality']))
    beyond = fr(['ПРОТОКОЛ', 'осмотра места происшествия'], width=302)
    check('рамки шире картинки — не обрезок', not beyond['quality']['cropped'] and beyond['quality']['edgeShare'] == 0, str(beyond['quality']))
    flush = fr([('Официальный представитель по федеральному округу', 0, 600), ('Юридический адрес: г. Санкт-Петербург', 0, 700),
                ('Главное управление МЧС России по области', 0, 500), ('Адрес: 187000, г. Тосно', 0, 480)])
    check('скан, обрезанный вплотную к тексту, — не обрезок', not flush['quality']['cropped'] and flush['quality']['reliable'] and flush['quality']['edgeShare'] == 1, str(flush['quality']))

    section('11. Смысл названия: проверка заголовка и собственный анализ')
    SEM = [
        ("служебные строки до заголовка на двух строках",
         "Рег. № 45/2024\nУтверждаю\nПРОТОКОЛ\nосмотра места происшествия\nг. Москва 21.01.2026\nСледователь Петров П.П. в присутствии понятых произвёл осмотр помещения № 25 ООО «Наш Двор». Изъяты предметы.", {},
         "2026-01-21 Протокол осмотра места происшествия № 45-2024 — Наш Двор"),
        ("заголовок — обрывок фразы, имя по содержанию (счёт)",
         "обнаруженный на втором этаже здания\nСчёт на оплату № 91 от 03.04.2025\nПоставщик ООО «Альфа». Итого к оплате 12 000 руб. Назначение платежа: оплата по счёту.", {},
         "2025-04-03 Счёт на оплату № 91 — Альфа"),
        ("заголовок «Благодарность» не про документ — это договор",
         "Благодарность\nДОГОВОР ПОДРЯДА № 3 от 02.02.2025\nПодрядчик ООО «Строй» обязуется выполнить ремонт. Предмет договора. Подписи сторон.", {},
         "2025-02-02 Договор подряда № 3 — Строй"),
        ("нет типа и заголовка — главная тема текста (падежи не мешают)",
         "Склад оборудования находится на втором этаже. Оборудование склада проверено комиссией. Проверка оборудования склада показала замечания. Замечания по оборудованию склада устранены.", {},
         "Оборудование склада"),
        ("заголовок из разметки страницы (Indra)",
         "Согласие на обработку персональных данных\nЯ, Иванов Иван Иванович, даю согласие на обработку персональных данных.", {'headings': ['СОГЛАСИЕ НА ОБРАБОТКУ ПЕРСОНАЛЬНЫХ ДАННЫХ']},
         "Согласие на обработку персональных данных"),
        ("мусорная первая строка, заголовок — первое предложение абзаца",
         "¢d pre LC gasp?\nПротокол осмотра помещения № 25. Осмотр проведён в присутствии понятых. Протокол составлен 21.01.2026.", {},
         "2026-01-21 Протокол осмотра помещения № 25"),
        ("только обрывки фраз — осмысленного имени нет",
         "2, обнаруженный на 2-м этаже\nкоторый указал на дверь\n9) как следует из показаний", {}, None),
    ]
    for label, text, meta, exp in SEM:
        r = page.evaluate("([t, m]) => analyzeDocument(t, m)", [text, meta])
        got = r['name'] if r else None
        check(label, got == exp, f'получено {got!r}, ожидалось {exp!r}')

    section('11a. Имя по распознанному тексту: названию верим только подтверждённому, иначе — тип документа')
    OCR = [
        ("тексту нельзя верить — имя только по надёжному типу документа", "ПРОТОКОЛ осмотра места происшествия\nОсмотр произведён 21.01.2026.", {'ocr': True, 'reliable': False}, "Протокол"),
        ("тексту нельзя верить, ни одного знакомого слова — имя по шаблону", "Уканиц релепомотно\nВареник озаних кодена.", {'ocr': True, 'reliable': False}, None),
        ("подпись поля бланка — не название", "(подпись понятого) (подпись понятого)\nБланк 1.8.", {'ocr': True, 'reliable': True}, None),
        ("непарная скобка в начале — названия не остаётся", "(подпись специалиста (эксперта)\nОсмотр производился в условиях пасмурной погоды.", {'ocr': True, 'reliable': True}, None),
        ("обрывок предложения в скобках — не название", "(помещение раздевалки), расположенной в западной части помещения № 25 (ООО «Наш Двор»).", {'ocr': True, 'reliable': True}, None),
        ("первая попавшаяся строка — не название", "Во внутреннем объёме помещения выгорел каркас. Весь внутренний объём выгорел полностью.", {'ocr': True, 'reliable': True}, None),
        ("псевдослова — не название", "Помациий уканич релепомотно\nВарени озаних кодена гаеникио", {'ocr': True, 'reliable': True}, None),
        ("тип внутри предложения — не заголовок", "Настоящий протокол составлен в соответствии со ст. 166 УПК РФ.\nПротокол предъявлен для ознакомления.", {'ocr': True, 'reliable': True}, "Протокол"),
        ("подтверждённый заголовок: тип в начале, настоящие слова",
         "ПРОТОКОЛ\nосмотра места происшествия\ng. Тосно 21.01.2026\nСледователь произвёл осмотр помещения.", {'ocr': True, 'reliable': True}, "2026-01-21 Протокол осмотра места происшествия"),
        ("номер помещения «№ 25» не приписывается документу",
         "СООБЩЕНИЕ\nо чрезвычайном происшествии\nИсх. № 004 от 21.01.2026\nПожар в помещении № 25.", {'ocr': True, 'reliable': True}, "2026-01-21 Сообщение о чрезвычайном происшествии"),
        ("номер на строке после заголовка",
         "ДОГОВОР АРЕНДЫ\n№ 15\nг. Москва 12 марта 2024 г.\nПредмет договора.", {'ocr': True, 'reliable': True}, "2024-03-12 Договор аренды № 15"),
        ("испорченный номер отрезается вместе с хвостом", "Донесение о пожаре №ь9 2\nДонесение о пожаре.", {'ocr': True, 'reliable': True}, "Донесение о пожаре"),
        ("название организации — не название документа",
         "ТЕХНОЛОГИИ ГОРОДА общество с ограниченной ответственностью\nНастоящим уведомляем о пожаре, произошедшем 21.01.2026 в помещении.\nУведомление направляется в отдел надзорной деятельности.",
         {'ocr': True, 'reliable': True}, "2026-01-21 Уведомление"),
    ]
    for label, text, meta, exp in OCR:
        r = page.evaluate("([t, m]) => analyzeDocument(t, m)", [text, meta])
        got = r['name'] if r else None
        check(label, got == exp, f'получено {got!r}, ожидалось {exp!r}')
    plain = page.evaluate("t => analyzeDocument(t, {})", "Склад оборудования находится на втором этаже. Оборудование склада проверено комиссией. Проверка оборудования склада показала замечания.")
    check('контроль: без признака OCR слабые ветки имени работают как раньше', plain and plain['name'] == 'Оборудование склада', str(plain))

    section('12. Распознавание через Indra: сервер + страница (подставная Indra, настоящий API)')
    try:
        import numpy as np, cv2, socket, time, urllib.request
        have_cv = True
    except ImportError:
        have_cv = False
    if not have_cv:
        skip('сквозной прогон с сервером', 'нужны numpy и opencv-python (они ставятся вместе с Indra)')
    else:
        FAKE = ROOT / 'tests' / 'fake_indra'
        D = lambda lines, blocks: {'lines': [[l['box'], l['text'], l['conf']] for l in lines], 'blocks': blocks}
        GOODL = [LINE([40, 30, 700, 70], 'ПРОТОКОЛ ОСМОТРА МЕСТА ПРОИСШЕСТВИЯ', 96), LINE([40, 90, 700, 120], 'Фиксация обстановки при входе в пом. № 25 (ООО «Наш Двор»)', 93),
                 LINE([40, 130, 700, 160], 'С у м м ы  п р о п и с ь ю  з а  к а ж д ы й  д е н ь', 88), LINE([40, 560, 200, 580], 'стр. 3', 90)]
        JUNKL = RES['lines'][3:7]
        BLK = [{'label': 'Section-Header', 'bbox': [40, 30, 700, 70], 'text': ''}, {'label': 'Text', 'bbox': [40, 90, 700, 160], 'text': ''}, {'label': 'Page-Footer', 'bbox': [40, 555, 200, 585], 'text': ''}]
        data = {'301': D(JUNKL, []), '302': D(GOODL, BLK), '303': D(GOODL[:3] + JUNKL + GOODL[3:], BLK), '800': D(GOODL[:2], BLK)}
        # Страница-бланк с почерком: подписи бланка читаются, рукописные строки — псевдослова
        PSEUDO = [LINE([40, 30 + i * 40, 700, 70 + i * 40], t, 93) for i, t in enumerate([
            'Бланк 1.8. л.д.', '(подпись специалиста (эксперта)', '6 luge bunnis quoreet omen, rapis dono nons', 'hooga noten suo bemportas nog man',
            'Недочное и релепомотно зво дирариировинна', 'Варени озаних кодена гаеникио вопранона', 'dempireni nodars Rou mous upalos dennan quy'])]
        data['304'] = D(PSEUDO, [])
        dpath = tmp / 'fake.json'; dpath.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        s = socket.socket(); s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]; s.close()
        # Подставную Indra подкладываем через sys.path в launcher'е: PYTHONPATH игнорируют
        # некоторые сборки Python (в т.ч. встроенные), и тогда тест молча работал бы с настоящей моделью.
        launcher = tmp / 'fake_server.py'
        launcher.write_text(
            'import sys, runpy\n'
            f'sys.path.insert(0, r"{FAKE}")\n'
            'sys.argv = ["univerter_server.py", "--port", sys.argv[1]]\n'
            f'runpy.run_path(r"{SERVER_PY}", run_name="__main__")\n',
            encoding='utf-8')
        env = dict(**__import__('os').environ, UNIVERTER_FAKE_INDRA_DATA=str(dpath),
                   UNIVERTER_NO_AUTOINSTALL='1')          # подставная Indra на sys.path — pip не нужен
        srv = subprocess.Popen([sys.executable, str(launcher), str(port)], env=env, cwd=str(tmp),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            base = f'http://127.0.0.1:{port}'
            for _ in range(40):
                try: urllib.request.urlopen(base + '/health', timeout=1); break
                except Exception: time.sleep(0.25)
            health = json.loads(urllib.request.urlopen(base + '/health').read())
            check('сервер видит Indra и модель загружена', health.get('indra') and health.get('indra_state') in ('ready', 'loading', 'idle'), str(health))

            def post_ocr(img):
                req = urllib.request.Request(base + '/ocr', data=cv2.imencode('.png', img)[1].tobytes(), method='POST')
                return json.loads(urllib.request.urlopen(req, timeout=20).read())
            up = np.full((600, 800, 3), 255, np.uint8); up[:12, :12] = 0
            r0 = post_ocr(up)
            check('прямая страница: поворот не нужен, строки и блоки получены', r0['rotation'] == 0 and r0['aligned'] is None and len(r0['lines']) == 2 and len(r0['blocks']) == 3)
            for name, rot, exp in [('повёрнута на 90°', cv2.ROTATE_90_CLOCKWISE, {90, 270}), ('вверх ногами', cv2.ROTATE_180, {180})]:
                rr = post_ocr(cv2.rotate(up, rot))
                al = cv2.imdecode(np.frombuffer(base64.b64decode(rr['aligned'] or ''), np.uint8), cv2.IMREAD_GRAYSCALE) if rr['aligned'] else None
                check(f'страница {name}: сервер сам нашёл верное направление и вернул выпрямленное изображение',
                      rr['rotation'] in exp and al is not None and al[:12, :12].mean() < 80, f"rotation={rr['rotation']}")
            try:
                urllib.request.urlopen(urllib.request.Request(base + '/ocr', data=b'not an image', method='POST'), timeout=10)
                check('не-картинка даёт ошибку, а не пустой результат', False)
            except urllib.error.HTTPError as e:
                check('не-картинка даёт понятную ошибку (HTTP 500)', e.code == 500)

            # Макет текстового слоя PDF: растр с расчерченной таблицей + фрагменты текста, без распознавания
            lay_img = np.full((600, 800, 3), 255, np.uint8)
            for y in (100, 130, 160, 190, 220): cv2.line(lay_img, (100, y), (700, y), (0, 0, 0), 2)
            for x in (100, 300, 500, 700): cv2.line(lay_img, (x, 100), (x, 220), (0, 0, 0), 2)
            FR = lambda x0, x1, yb, em, fl, t: [x0, x1, yb, em, fl, t]
            frags = [FR(100, 340, 60, 20, 1, 'Счёт на оплату № 15')]
            for (a, b, c), yb in zip([('№', 'Наименование', 'Сумма'), ('1', 'Услуги', '100'), ('2', 'Товары', '200'), ('3', 'Доставка', '50')], (121, 151, 181, 211)):
                frags += [FR(x0, x0 + len(t) * 6, yb, 12, 0, t) for t, x0 in zip((a, b, c), (110, 310, 510))]
            frags += [FR(480, 492, 211, 12, 0, 'а'), FR(506, 518, 211, 12, 0, 'б')]        # строка, перешагивающая внутреннюю линейку
            frags += [FR(100, 100 + len(t) * 6, 270 + i * 20, 12, 0, t) for i, t in enumerate(
                ['Поставщик: ООО «Альфа» в лице директора Иванова И.И.', 'действующего на основании устава, поставил товар, а', 'покупатель принял его в полном объёме.'])]
            lay_req = urllib.request.Request(base + '/layout', method='POST',
                                             data=json.dumps({'image': 'data:image/png;base64,' + base64.b64encode(cv2.imencode('.png', lay_img)[1].tobytes()).decode(),
                                                              'frags': frags}).encode('utf-8'))
            lay = json.loads(urllib.request.urlopen(lay_req, timeout=20).read())
            cells = [' '.join(lay['lines'][k]['text'] for k in c['lines']) for t in lay['tables'] for r in t['rows'] for c in r['cells']]
            check('/layout: расчерченная таблица на растре — 4 строки × 3 колонки, текст по клеткам',
                  len(lay['tables']) == 1 and len(lay['tables'][0]['rows']) == 4 and len(lay['tables'][0]['cols']) == 3 and lay['tables'][0]['boxed']
                  and cells == ['№', 'Наименование', 'Сумма', '1', 'Услуги', '100', '2', 'Товары', '200', '3', 'Доставка а', 'б 50'], str(cells))
            check('/layout: заголовок, таблица и абзац из трёх строк — блоки в порядке чтения',
                  [b['label'] for b in lay['blocks']] == ['Section-Header', 'Table', ''] and len(lay['blocks'][2]['lines']) == 3,
                  str([(b['label'], len(b['lines'])) for b in lay['blocks']]))

            p4 = browser.new_page(viewport={'width': 1600, 'height': 1000}); p4_errors = []
            p4.on('pageerror', lambda e: p4_errors.append(str(e)[:120]))
            p4.goto(base + '/', wait_until='load'); p4.wait_for_timeout(1500)
            check('страница показывает «OCR (Indra) ✓»', 'OCR (Indra)' in p4.inner_text('#helperStatus') and '✓' in p4.inner_text('#helperStatus'), p4.inner_text('#helperStatus'))
            built = p4.evaluate(r'''async (res) => {
                const c = document.createElement('canvas'); c.width = 800; c.height = 600;
                const flow = buildPageFlow(layoutFromTextLayer(res, c));
                if (!flow) return { error: 'no flow' };
                const blob = await createLayoutDocx([{ flow }]);
                const z = await JSZip.loadAsync(await blob.arrayBuffer());
                const xml = await z.file('word/document.xml').async('string');
                return { media: Object.values(z.files).filter(x => !x.dir && x.name.startsWith('word/media/')).length,
                         tables: (xml.match(/<w:tbl>/g) || []).length, rows: (xml.match(/<w:tr>/g) || []).length,
                         heading: /w:pStyle w:val="Heading2"/.test(xml),
                         parts: (xml.match(/<w:t[^>]*>([^<]*)<\/w:t>/g) || []).map(s => s.replace(/<[^>]+>/g, '')) };
            }''', lay)
            check('DOCX по макету: таблица Word на 4 строки, заголовок стилем, абзац склеен из строк, без картинок',
                  built.get('media') == 0 and built['tables'] == 1 and built['rows'] == 4 and built['heading']
                  and built['parts'][0] == 'Счёт на оплату № 15' and built['parts'][-1] == 'Поставщик: ООО «Альфа» в лице директора Иванова И.И. действующего на основании устава, поставил товар, а покупатель принял его в полном объёме.',
                  str(built)[:400])
            check('галочка «Пропускать изображения без полезной информации» включена', p4.is_checked('#skipUseless'))
            p4.click('.mode-option:has(.mode-title:text-is("Картинка → MD"))')
            p4.set_input_files('#fileInput', [{'name': f'IMG_000{i}.png', 'mimeType': 'image/png', 'buffer': make_png(w, 200)} for i, w in enumerate([301, 302, 303], 1)])
            p4.wait_for_timeout(1200); p4.click('#convertBtn')
            wait_idle(p4); p4.wait_for_timeout(700)
            rows = p4.evaluate("[...document.querySelectorAll('#fileList li')].map(li => li.querySelector('.status-badge').textContent)")
            done = p4.evaluate("Promise.all(convertedFiles.map(async f => [f.name, await f.blob.text()]))")
            check('картинка из одного мусора: «Пропущен»', rows[0].startswith('⏭'), str(rows))
            check('пропущенный файл НЕ попал в список готовых (готово 2 из 3)', len(done) == 2, str([n for n, _ in done]))
            # «№ 25» в тексте — номер помещения: протоколу он не приписывается
            check('имена по содержимому осмысленные (без чужого номера помещения)',
                  [n for n, _ in done] == ['Протокол осмотра места происшествия.md', 'Протокол осмотра места происшествия_2.md'], str([n for n, _ in done]))
            alltext = ' '.join(t for _, t in done)
            check('в готовых файлах нет мусора и колонтитула', not [n for n in NOISE if n in alltext])
            check('слова не разорваны пробелами: «Суммы прописью за каждый день»', 'Суммы прописью за каждый день' in alltext)
            # В выводе сначала идёт «# <имя файла>», поэтому заголовок страницы — не первая строка;
            # проверяем, что он всё равно оформлен как заголовок второго уровня.
            check('заголовок страницы оформлен как заголовок («## …»)', all('## ПРОТОКОЛ' in t for _, t in done))
            p4.uncheck('#skipUseless'); p4.click('#convertBtn')
            wait_idle(p4); p4.wait_for_timeout(600)
            check('при выключенной галочке конвертируются все 3 файла', p4.evaluate("convertedFiles.length") == 3)

            # Картинка → PDF: слой строится из строк Indra, фразы ищутся целиком
            p4.reload(wait_until='load'); p4.wait_for_timeout(1200)
            p4.click('.mode-option:has(.mode-title:text-is("Картинка → PDF"))')
            p4.set_input_files('#fileInput', [{'name': 'IMG_0100.png', 'mimeType': 'image/png', 'buffer': make_png(800, 600)}])
            p4.wait_for_timeout(1000); p4.click('#convertBtn')
            wait_idle(p4); p4.wait_for_timeout(700)
            pdfb64 = p4.evaluate("Promise.all(convertedFiles.map(async f => { const b = new Uint8Array(await f.blob.arrayBuffer()); let s=''; for (let i=0;i<b.length;i+=8192) s+=String.fromCharCode.apply(null,b.subarray(i,i+8192)); return btoa(s); }))")
            check('Картинка → PDF: получен один файл', len(pdfb64) == 1)
            if pdfb64 and shutil.which('pdftotext'):
                pp = tmp / 'indra_layer.pdf'; pp.write_bytes(base64.b64decode(pdfb64[0]))
                txt = ' '.join(subprocess.run(['pdftotext', '-layout', str(pp), '-'], capture_output=True, text=True).stdout.split())
                check('в текстовом слое PDF есть текст Indra (поиск по фразе)', 'Фиксация обстановки при входе' in txt, txt[:100])
            else:
                skip('проверка текстового слоя PDF', 'pdftotext не установлен')

            # Картинка → DOCX: воссозданный макет (текст на своих местах, без исходной картинки страницы);
            # странице с почерком, которому нельзя верить, отвечают вырезки из страницы — псевдослов в тексте нет
            p4.reload(wait_until='load'); p4.wait_for_timeout(1200)
            p4.click('.mode-option:has(.mode-title:text-is("Картинка → DOCX"))')
            p4.set_input_files('#fileInput', [{'name': 'IMG_0002.png', 'mimeType': 'image/png', 'buffer': make_png(302, 200)},
                                              {'name': 'IMG_0004.png', 'mimeType': 'image/png', 'buffer': make_png(304, 200)}])
            p4.wait_for_timeout(1000); p4.click('#convertBtn')
            wait_idle(p4); p4.wait_for_timeout(700)
            dx = p4.evaluate(r"""async () => Promise.all(convertedFiles.map(async f => {
                const z = await JSZip.loadAsync(await f.blob.arrayBuffer());
                const xml = await z.file('word/document.xml').async('string');
                return { name: f.name, media: Object.values(z.files).filter(x => !x.dir && x.name.startsWith('word/media/')).length,
                         text: (xml.match(/<w:t[^>]*>([^<]*)<\/w:t>/g) || []).map(s => s.replace(/<[^>]+>/g, '')).join('|') };
            }))""")
            by = {d['name']: d for d in dx}
            good = by.get('Протокол осмотра места происшествия.docx')
            check('Картинка → DOCX: макет страницы — распознанный текст документом, без исходной картинки',
                  bool(good) and 'ПРОТОКОЛ ОСМОТРА' in good['text'] and 'Суммы прописью' in good['text'] and good['media'] == 0, str(good))
            pseudo = next((d for n, d in by.items() if '_DOCX_' in n), None)
            check('страница с почерком: сохранена картинкой, без псевдослов, имя по шаблону',
                  bool(pseudo) and pseudo['media'] == 1 and pseudo['text'] == '', str(pseudo))
            check('непрочитанная страница не пропущена (готово 2 из 2)', len(dx) == 2, str([d['name'] for d in dx]))
            check('ошибок JavaScript в этих прогонах не было', not p4_errors, str(p4_errors))
            p4.close()
        finally:
            srv.terminate()
            try:
                srv.wait(timeout=5)
            except Exception:
                srv.kill()

    # ------------------------------------------------------------------ 12a
    section('12a. PDF → DOCX — выбор лучшего варианта: /pdfinfo, /pick, мягкие дефисы, рамки картинок')
    try:
        import importlib, io, zipfile
        try:
            import pymupdf as fitz
        except ImportError:
            import fitz                      # старые сборки PyMuPDF
        have_fitz = True
    except ImportError:
        have_fitz = False
    if not have_fitz:
        skip('выбор лучшего варианта', 'нужен PyMuPDF (ставится вместе с pdf2docx)')
    else:
        from collections import Counter
        import socket, time, urllib.error, urllib.request
        sys.path.insert(0, str(SERVER_PY.parent))
        srvmod = importlib.import_module('univerter_server')
        fid = importlib.import_module('univerter_fidelity')
        # мягкий дефис (U+00AD) pdf.js выбрасывает: слово выходит слитым, а на странице это напечатанный дефис
        L = lambda t: {'text': t}
        lines = [L('подписывает мастерэксперт. По окончании'), L('СанктПетербурге. Заявка'), L('тел. (812) 0000000'),
                 L('Результаты подписывает кото'), L('рый был здесь')]
        srvmod._restore_hyphens(lines, ['мастер\xadэксперт.', 'Санкт\xadПетербурге.', '000\xad00\xad00', 'кото\xadрый'])
        got = [l['text'] for l in lines]
        check('мягкий дефис: дефис возвращён в слово внутри строки (заглавные на месте) и на конец строки перед переносом',
              got == ['подписывает мастер-эксперт. По окончании', 'Санкт-Петербурге. Заявка', 'тел. (812) 000-00-00',
                      'Результаты подписывает кото-', 'рый был здесь'], str(got))

        # сверка DOCX с PDF: минимальный документ собирается в памяти
        def mkdocx(paras=(), cells=(), pics=()):
            body = ''.join(f'<w:p><w:r><w:t>{t}</w:t></w:r></w:p>' for t in paras)
            if cells:
                body += '<w:tbl><w:tr>' + ''.join(f'<w:tc><w:p><w:r><w:t>{c}</w:t></w:r></w:p></w:tc>' for c in cells) + '</w:tr></w:tbl>'
            body += ''.join(f'<w:r><w:drawing><wp:extent cx="{int(w * 12700)}" cy="{int(h * 12700)}"/></w:drawing></w:r>' for w, h in pics)
            body += '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/></w:sectPr>'          # A4, как у PDF
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
                z.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
                             'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"><w:body>' + body + '</w:body></w:document>')
            return buf.getvalue()
        line1, line2 = 'подписывает мастер\xadэксперт. По окончании', 'Санкт\xadПетербурге. тел. 000\xad00\xad00'
        words = ['поступили', 'материалы', 'на', 'склад', 'кол-во'] + [f'слово{i}' for i in range(1, 18)]
        text = ' '.join(words)
        good_paras = [line1.replace('\xad', '-'), line2.replace('\xad', '-'), text]
        CELLS = ['наименование', 'услуги', 'доставка']
        facts = {'tokens': Counter(fid._pick_tokens(' '.join(good_paras))), 'adjacent': {'поступилиматериалы'},
                 'pairs': {ab for p in good_paras for ab in zip(fid._pick_tokens(p), fid._pick_tokens(p)[1:])},
                 'cells': [[c] for c in CELLS], 'images': [(146.7, 110.0, 595.0, 842.0)], 'scans': 0}
        whole = mkdocx(good_paras, CELLS, [(146.7, 110)])
        check('сверка: текст, клетки таблицы и рисунок на месте — замечаний нет', fid.check_docx(whole, facts) == [], str(fid.check_docx(whole, facts)))
        small = mkdocx(good_paras, CELLS, [(80, 60)])                        # рисунок в узкой колонке уменьшен вдвое
        check('сверка: уменьшенный рисунок — не потеря', fid.check_docx(small, facts) == [], str(fid.check_docx(small, facts)))
        r = ' '.join(fid.check_docx(mkdocx([p.replace('поступили материалы', 'поступилиматериалы').replace('кол-во', 'колво') for p in good_paras],
                                          CELLS[:1], [(13, 110)]), facts))
        check('сверка: склеенные слова, слово без дефиса, потерянные клетки и срезанное до полосы фото замечены',
              all(k in r for k in ('склеены слова', 'слов без дефиса', 'клетки таблицы не на месте: 2 из 3', 'рисунки не на месте')), r)
        r = ' '.join(fid.check_docx(mkdocx([p.replace(' склад', ' скла') for p in good_paras], CELLS, [(146.7, 110)]), facts))
        check('сверка: потерянное слово замечено, лишних претензий нет', r == f"потеряно {round(100 / sum(facts['tokens'].values()))} % слов", r)
        chopped = ['слово1 слово2 слово3 поступили', 'материалы на склад слово5 окончании', 'слово7 слово8 слово9 подписывает.'] + [f'слово{i} слово{i + 1}.' for i in range(10, 17, 2)]
        r = ' '.join(fid.check_docx(mkdocx(chopped + good_paras, CELLS, [(146.7, 110)]), facts))
        check('сверка: абзац, разбитый по строкам, замечен', r == 'абзацы разбиты по строкам: 2', r)
        r = ' '.join(fid.check_docx(mkdocx([' '.join(reversed(fid._pick_tokens(p))) for p in good_paras], CELLS, [(146.7, 110)]), facts))
        check('сверка: все слова на месте, но вразнобой (повёрнутая страница) — замечено', r == 'перепутан порядок слов: 0 % соседних слов на месте', r)
        check('сверка: страницы-сканы, оставленные картинками, замечены (а читающему сканы варианту не вменяются)',
              fid.check_docx(whole, dict(facts, scans=1), reads_scans=False) == ['страницы-сканы остались картинками: 1']
              and fid.check_docx(whole, dict(facts, scans=1)) == [])
        bad = mkdocx([p.replace('поступили материалы', 'поступилиматериалы') for p in good_paras], CELLS, [(146.7, 110)])
        real_facts = fid.pdf_facts
        fid.pdf_facts = lambda data: facts
        try:
            v = lambda *vs: fid.pick_docx(b'%PDF-1.4', [{'label': 'в', 'data': a, 'readsScans': False} for a in vs])['winner']
            check('выбор: годится один — он и побеждает, в каком бы порядке ни шёл', v(whole, bad) == 0 and v(bad, whole) == 1)
            check('выбор: годятся оба — остаётся вариант движка (первый)', v(whole, whole) == 0)
            check('выбор: не годятся оба — сохраняются оба', v(bad, bad) == -1)
        finally:
            fid.pdf_facts = real_facts
        if have_cv:
            import numpy as np
            gray = np.full((200, 300), 255, np.uint8)
            gray[100:200, 50:250] = 230
            gray[100:200, 50:60] = 40                                               # светлое фото с тёмной полосой слева
            strip, full = [[50, 100, 60, 200, 'blob']], [[50, 100, 250, 200, 'blob']]
            check('рамка картинки: рисунок по чернилу расширен до всей фотографии', srvmod._expand_pictures(strip, [[50, 100, 250, 200]], [[10, 10, 90, 20]], set(), gray) == full)
            check('рамка картинки: текст, заходящий на неё краем, расширению мешает', srvmod._expand_pictures(strip, [[50, 100, 250, 200]], [[240, 120, 290, 130]], set(), gray) == strip)
            check('рамка картинки: фото вовсе без чернала становится рисунком', srvmod._expand_pictures([], [[50, 100, 250, 200]], [[10, 10, 90, 20]], set(), gray) == full)
            check('рамка картинки: невидимая картинка (белая маска) рисунком не становится', srvmod._expand_pictures([], [[50, 100, 250, 200]], [], set(), np.full((200, 300), 255, np.uint8)) == [])

        # движок: тестовый PDF с мягкими дефисами, картинкой и поворотом
        font = Path(__import__('os').environ.get('WINDIR', r'C:\Windows')) / 'Fonts' / 'arial.ttf'
        if not font.exists():
            skip('движок: /pdfinfo и /pick', 'нужен шрифт с кириллицей (Windows Fonts arial.ttf)')
        else:
            doc = fitz.open()
            pg = doc.new_page(width=595, height=842)
            pg.insert_font(fontname='F', fontfile=str(font))
            pg.insert_text((40, 60), line1, fontname='F', fontsize=11)
            pg.insert_text((40, 80), line2, fontname='F', fontsize=11)
            pg.insert_text((40, 100), ' '.join(words[:11]), fontname='F', fontsize=10)   # в две строки: за край листа текст не выносится
            pg.insert_text((40, 114), ' '.join(words[11:]), fontname='F', fontsize=10)
            pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 40, 30))
            pix.clear_with(200)
            pg.insert_image(fitz.Rect(380, 485, 540, 595), pixmap=pix)
            pdfb = doc.tobytes()
            pg.set_rotation(90)
            rotb = doc.tobytes()
            doc.close()
            doc = fitz.open(); doc.insert_pdf(fitz.open('pdf', pdfb))
            pg2 = doc.new_page(width=595, height=842); pg2.set_rotation(90)     # вторая страница — пустая и повёрнутая
            twob = doc.tobytes()
            doc.close()
            doc = fitz.open(); pg3 = doc.new_page(width=595, height=842); pg3.insert_font(fontname='F', fontfile=str(font))
            pg3.insert_text((40, 80), 'Поставщик принял товар в полном объёме', fontname='F', fontsize=11)
            pg3.insert_text((40, 100), 'Претензий не имеет.', fontname='F', fontsize=11)
            pg3.insert_text((560, 400), 'Образец № 12', fontname='F', fontsize=10, rotate=90)     # вертикальная надпись у правого края
            lab = doc.tobytes()
            doc.close()

            # повёрнутая страница: рамки рисунков — на показанном листе; текст набран стоймя — лист читают повёрнутым
            dims = lambda f: [(round(w), round(h), round(pw), round(ph)) for w, h, pw, ph in f['images']]
            fa, fb = fid.pdf_facts(pdfb), fid.pdf_facts(rotb)
            sideways = mkdocx(good_paras, CELLS, [(110, 146.7)])          # рисунок как на повёрнутом листе: стоймя
            check('сверка: рамка рисунка дана на показанном листе; страница, набранная стоймя, отмечена',
                  dims(fa) == [(147, 110, 595, 842)] and dims(fb) == [(110, 147, 842, 595)] and fa['side'] == set() and fb['side'] == {0},
                  f'{dims(fa)} {fa["side"]} / {dims(fb)} {fb["side"]}')
            check('сверка: рисунок страницы, читаемой стоймя, годится и как на листе, и развёрнутым к чтению; на прямой странице стоймя — брак',
                  fid.check_docx(sideways, fb) == [] and fid.check_docx(whole, fb) == []
                  and fid.check_docx(sideways, fa) == ['рисунки не на месте: 1 из 1'],
                  str((fid.check_docx(sideways, fb), fid.check_docx(whole, fb), fid.check_docx(sideways, fa))))
            FAKE = ROOT / 'tests' / 'fake_indra'
            launcher = tmp / 'fake_server2.py'
            launcher.write_text('import sys, runpy\n'
                                f'sys.path.insert(0, r"{FAKE}")\n'
                                'sys.argv = ["univerter_server.py", "--port", sys.argv[1]]\n'
                                f'runpy.run_path(r"{SERVER_PY}", run_name="__main__")\n', encoding='utf-8')
            s = socket.socket(); s.bind(('127.0.0.1', 0)); port2 = s.getsockname()[1]; s.close()
            env = dict(**__import__('os').environ, UNIVERTER_NO_AUTOINSTALL='1')
            srv2 = subprocess.Popen([sys.executable, str(launcher), str(port2)], env=env, cwd=str(tmp),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                base = f'http://127.0.0.1:{port2}'
                for _ in range(40):
                    try: urllib.request.urlopen(base + '/health', timeout=1); break
                    except Exception: time.sleep(0.25)

                def post(path, data, ctype='application/octet-stream'):
                    req = urllib.request.Request(base + path, data=data, method='POST', headers={'Content-Type': ctype})
                    try:
                        with urllib.request.urlopen(req, timeout=60) as r:
                            return r.status, json.loads(r.read())
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read())
                code, info = post('/pdfinfo', pdfb)
                p = info['pages'][0] if code == 200 and info.get('pages') else {}
                check('/pdfinfo: слова с мягким дефисом и рамка картинки (в пунктах показанной страницы)',
                      code == 200 and info.get('ok') and p.get('w') == 595 and p.get('h') == 842
                      and p.get('soft') == ['мастер\xadэксперт.', 'Санкт\xadПетербурге.', '000\xad00\xad00', 'кол\xadво']
                      and len(p.get('images', [])) == 1 and abs(p['images'][0][3] - 595) < 1, str(info)[:300])
                code, info = post('/pdfinfo', rotb)
                p = info['pages'][0] if code == 200 and info.get('pages') else {}
                check('/pdfinfo: повёрнутая страница — размеры и рамка картинки в показанных координатах',
                      p.get('w') == 842 and p.get('h') == 595 and len(p.get('images', [])) == 1
                      and p['images'][0][3] - p['images'][0][1] > p['images'][0][2] - p['images'][0][0], str(info)[:300])
                code, info = post('/pdfinfo', b'not a pdf')
                check('/pdfinfo: не-PDF даёт 422', code == 422, f'{code} {str(info)[:100]}')
                b64 = lambda b: base64.b64encode(b).decode()
                pick = lambda *vs: post('/pick', json.dumps({'pdf': b64(pdfb), 'variants': [{'label': 'v', 'docx': b64(v)} for v in vs]}).encode(), 'application/json')
                code, info = pick(bad, whole)
                check('/pick: вариант со склеенными словами против полного — побеждает полный',
                      code == 200 and info.get('winner') == 1 and any('склеены' in f for f in info['variants'][0]['failed']) and info['variants'][1]['failed'] == [], str(info)[:300])
                code, info = pick(whole, bad)
                check('/pick: порядок вариантов учтён (побеждает первый)', code == 200 and info.get('winner') == 0, str(info)[:200])
                code, info = pick(bad, bad)
                check('/pick: не годится ни один — winner = -1 и перечень недостатков у каждого',
                      code == 200 and info.get('winner') == -1 and all(v['failed'] for v in info['variants']), str(info)[:300])
                code, info = post('/pick', b'{not json', 'application/json')
                check('/pick: неверный запрос даёт 422', code == 422, f'{code} {str(info)[:100]}')
                code, info = post('/pick', json.dumps({'pdf': b64(b'x'), 'variants': []}).encode(), 'application/json')
                check('/pick: не-PDF и вариант без файла даёт 422', code == 422, f'{code} {str(info)[:100]}')
                code, info = post('/pick', json.dumps({'pdf': b64(rotb), 'variants': [{'label': 'v', 'docx': b64(whole)}]}).encode(), 'application/json')
                check('/pick: повёрнутая на 90° страница — вариант с рисунком в ориентации чтения годится',
                      code == 200 and info.get('winner') == 0 and info['variants'][0]['failed'] == [], str(info)[:300])
                if have_cv:
                    import cv2
                    img = np.full((300, 400, 3), 255, np.uint8)
                    img[100:200, 50:250] = 230
                    img[100:200, 50:60] = 40
                    lay_req = {'image': 'data:image/png;base64,' + b64(cv2.imencode('.png', img)[1].tobytes()),
                               'frags': [[60, 250, 60, 12, 0, 'подписывает мастерэксперт. По'], [60, 250, 262, 12, 0, 'слово1 слово2 слово3 поступили'], [60, 200, 276, 12, 0, 'материалы на склад']],
                               'images': [[50, 100, 250, 200]], 'soft': ['мастер\xadэксперт.', 'поступили\xadматериалы']}
                    code, lay = post('/layout', json.dumps(lay_req).encode(), 'application/json')
                    check('/layout: мягкие дефисы возвращены в строки (в слове и на переносе), светлая картинка — рисунком',
                          code == 200 and lay.get('ok') and [l['text'] for l in lay['lines']] == ['подписывает мастер-эксперт. По', 'слово1 слово2 слово3 поступили-', 'материалы на склад']
                          and lay['pictures'] == [[50, 100, 250, 200, 'blob']], str(lay)[:400])
                    # пробелы выключки шире кегля: просвет, закрытый текстом сверху и снизу, — не межа колонок
                    white = np.full((300, 400, 3), 255, np.uint8)
                    lay_req2 = {'image': 'data:image/png;base64,' + b64(cv2.imencode('.png', white)[1].tobytes()), 'images': [], 'soft': [],
                                'frags': [[60, 360, 64, 12, 0, 'строка над просветом написана целиком'],
                                          [60, 120, 80, 12, 0, 'Результаты'], [150, 230, 80, 12, 0, 'заносятся в'], [260, 350, 80, 12, 0, 'протокол,'],
                                          [60, 360, 96, 12, 0, 'строка под просветом написана целиком'],
                                          [40, 170, 140, 12, 0, 'левая колонка'], [200, 330, 140, 12, 0, 'правая колонка'],
                                          [40, 170, 156, 12, 0, 'вторая слева'], [200, 330, 156, 12, 0, 'вторая справа'],
                                          [370, 382, 150, 12, 0, 'Образец', 1, 150, 200], [370, 382, 100, 12, 0, '№ 12', 1, 100, 145],
                                          [20, 32, 60, 12, 0, 'Копия', -1, 60, 90], [20, 32, 60, 12, 0, 'верна', -1, 95, 130]]}
                    code, lay2 = post('/layout', json.dumps(lay_req2).encode(), 'application/json')
                    rows = [l for l in lay2.get('lines', []) if not l.get('rot')] if code == 200 else []
                    check('/layout: растянутые пробелы строку не рвут (просвет закрыт текстом сверху и снизу), межу колонок не склеивают',
                          [l['text'] for l in rows] == ['строка над просветом написана целиком', 'Результаты заносятся в протокол,', 'строка под просветом написана целиком',
                                                        'левая колонка', 'правая колонка', 'вторая слева', 'вторая справа'],
                          str([(l['text'], l.get('rot')) for l in lay2.get('lines', [])]))
                    check('/layout: вертикальные надписи собраны из кусков по порядку чтения и вынесены в конец строк',
                          [(l['text'], l['rot']) for l in lay2.get('lines', []) if l.get('rot')] == [('Копия верна', -1), ('Образец № 12', 1)],
                          str([(l['text'], l.get('rot')) for l in lay2.get('lines', [])]))
                # страница приложения: те же правила в клиенте и порядок «движок → макет → сверка»
                p4 = browser.new_page(viewport={'width': 1600, 'height': 1000}); p4_errors = []
                p4.on('pageerror', lambda e: p4_errors.append(str(e)[:120]))
                p4.goto(base + '/', wait_until='load'); p4.wait_for_timeout(1200)
                r = p4.evaluate(r"""async ([b64, rotb64, sideb64, labelb64]) => {
                    const load = s => { const bin = atob(s), u = new Uint8Array(bin.length); for (let i = 0; i < u.length; i++) u[i] = bin.charCodeAt(i); return u; };
                    const out = {};
                    out.hyph = softHyphenText(['подписывает ' + 'мастер' + 'эксперт. По', 'тел. (812) ' + '000' + '00' + '00',
                        'Результаты подписывает ' + 'кото', 'рый был здесь'].join('\n'), ['мастер\xadэксперт.', '000\xad00\xad00', 'кото\xadрый']);
                    out.pages = normalizeResults([{ name: 'a_стр1.png', blob: new Blob(['1']) }, { name: 'a_стр2.png', blob: new Blob(['2']) }], { newName: 'a.png', targetExt: 'png' }).map(x => x.name);
                    out.variants = normalizeResults([{ name: 'a.docx', blob: new Blob(['1']), tag: 'движок' }, { name: 'a.docx', blob: new Blob(['2']), tag: 'макет' }], { newName: 'a.docx', targetExt: 'docx' }).map(x => x.name);
                    out.kinds = await pdfPageKinds(new File([load(rotb64)], 'a.pdf'));
                    helperInfo = { url: location.origin, pdf2docx: true, soffice: true };
                    const log = []; let mode = {}, verdict = null;
                    window.convertViaHelper = async () => { log.push('движок'); if (mode.engineFails) throw new Error('движок сломался'); return { name: 'a.docx', blob: new Blob(['E']) }; };
                    window.convertPdf = async () => { log.push('макет'); if (mode.layoutFails) throw new Error('макет не собрался'); return { name: 'a.docx', blob: new Blob(['L']) }; };
                    window.pdfPageKinds = async () => ({ text: 1, scan: mode.scan ? 1 : 0, rot: 0 });
                    window.pickDocxVariant = async () => { log.push('сверка'); return verdict; };
                    const run = async (label, m, v) => {
                        mode = m; verdict = v; log.length = 0;
                        filesToProcess.length = 0; fileList.innerHTML = '';
                        filesToProcess.push({ file: new File([load(b64)], 'a.pdf'), action: 'convert', targetExt: 'docx', newName: 'a.docx', namingMethod: 'template', result: null });
                        const li = document.createElement('li'); li.dataset.index = 0; li.innerHTML = '<div class="file-name">a</div>'; fileList.appendChild(li);
                        try {
                            const res = await convertFile(filesToProcess[0].file, 'docx', 0);
                            const list = Array.isArray(res) ? res : [res];
                            out[label] = { order: log.join(','), blobs: await Promise.all(list.map(r => r.blob.text())), tags: list.map(r => r.tag || ''), note: filesToProcess[0].pickNote || '' };
                        } catch (e) { out[label] = { order: log.join(','), error: e.message }; }
                    };
                    await run('both', {}, { ok: true, winner: 0, variants: [{ failed: [] }, { failed: [] }] });
                    await run('layoutWins', {}, { ok: true, winner: 1, variants: [{ failed: ['склеены слова: 2'] }, { failed: [] }] });
                    await run('none', {}, { ok: true, winner: -1, variants: [{ failed: ['склеены слова: 2'] }, { failed: ['рисунки не на месте: 1 из 1'] }] });
                    await run('engineFails', { engineFails: true }, null);
                    await run('layoutFails', { layoutFails: true }, null);
                    await run('noCompare', {}, null);
                    await run('noCompareScan', { scan: true }, null);
                    // повёрнутая страница: ориентация чтения задаёт направление текста; растр, слой и рамки — в одной ориентации
                    const open = async s => pdfjsLib.getDocument({ data: load(s) }).promise;
                    const info = async (s, name) => (await pdfInfo(new File([load(s)], name))).pages[0];
                    const p0 = await (await open(b64)).getPage(1), p1 = await (await open(sideb64)).getPage(1);
                    out.turn = [await readingRotation(p0, await p0.getTextContent()), await readingRotation(p1, await p1.getTextContent())];
                    const a = await pdfPageLayout(p0, await info(b64, 'a.pdf')), b = await pdfPageLayout(p1, await info(sideb64, 'r.pdf'));
                    const brief = pl => ({ size: [pl.layout.width, pl.layout.height], lines: (pl.layout.items || []).map(i => i.text), rot: (pl.layout.items || []).filter(i => i.rot).length,
                                          pics: (pl.layout.pictures || []).map(p => p.box.map(Math.round).join(',')) });
                    out.plain = brief(a); out.turned = brief(b);
                    releaseCanvas(a.canvas); releaseCanvas(b.canvas);
                    // вертикальная надпись: отдельный элемент потока; в DOCX — клетка с вертикальным текстом (высота — длина, ширина — кегль)
                    const ll = await pdfPageLayout(await (await open(labelb64)).getPage(1), await info(labelb64, 'l.pdf'));
                    out.label = (ll.layout.items || []).filter(i => i.rot).map(i => [i.text, i.rot]);
                    const fl = buildPageFlow(ll.layout, { linesAsPics: false });
                    out.rotFlow = (fl.flow || []).filter(e => e.kind === 'rot').map(e => [e.text, e.dir, e.top | 0, e.bottom | 0]);
                    const z = await JSZip.loadAsync(await (await createLayoutDocx([{ flow: fl, canvas: ll.canvas }])).arrayBuffer());
                    const m = /<w:tr><w:trPr><w:trHeight w:val="(\d+)"[^>]*\/><w:cantSplit\/><\/w:trPr>(?:<w:tc>.*?<\/w:tc>)?<w:tc><w:tcPr><w:tcW w:w="(\d+)"[^>]*\/><w:textDirection w:val="(\w+)"\/>(.*?)<\/w:tc>/.exec(await z.file('word/document.xml').async('string'));
                    out.rotCell = m ? { h: +m[1], w: +m[2], dir: m[3], text: m[4].replace(/<[^>]+>/g, '') } : null;
                    releaseCanvas(ll.canvas);
                    return out;
                }""", [b64(pdfb), b64(twob), b64(rotb), b64(lab)])
                H = '\u002d'                                     # дефис — явно: в исходнике его не отличить от мягкого
                check('клиент: мягкие дефисы в тексте страницы (Markdown)', r['hyph'] == 'подписывает мастер' + H + 'эксперт. По' + chr(10) + 'тел. (812) 000' + H + '00' + H + '00' + chr(10)
                      + 'Результаты подписывает кото' + H + chr(10) + 'рый был здесь', repr(r['hyph']))
                check('клиент: страницы по-прежнему нумеруются, варианты получают имена «Имя (движок)» и «Имя (макет)»',
                      r['pages'] == ['a_стр1.png', 'a_стр2.png'] and r['variants'] == ['a (движок).docx', 'a (макет).docx'], str(r))
                check('клиент: страницы PDF классифицированы — текстовая и пустая (скан)', r['kinds'] == {'text': 1, 'scan': 1}, str(r['kinds']))
                both = r['both']
                check('PDF → DOCX: движок, затем макет, сверка; годны оба — сохранён вариант движка, молча',
                      both.get('order') == 'движок,макет,сверка' and both.get('blobs') == ['E'] and not both.get('note'), str(both))
                lw = r['layoutWins']
                check('PDF → DOCX: движок не прошёл сверку — сохранён макет', lw.get('order') == 'движок,макет,сверка' and lw.get('blobs') == ['L'], str(lw))
                none = r['none']
                check('PDF → DOCX: не годятся оба — два файла с пометками и пояснением недостатков',
                      none.get('blobs') == ['E', 'L'] and none.get('tags') == ['движок', 'макет'] and 'склеены слова: 2' in none.get('note') and 'рисунки не на месте: 1 из 1' in none.get('note'), str(none))
                check('PDF → DOCX: движок не справился — макет и без сверки', r['engineFails'].get('order') == 'движок,макет' and r['engineFails'].get('blobs') == ['L'], str(r['engineFails']))
                check('PDF → DOCX: макет не собрался — сохранён вариант движка', r['layoutFails'].get('order') == 'движок,макет' and r['layoutFails'].get('blobs') == ['E'], str(r['layoutFails']))
                check('PDF → DOCX: сверить не удалось (старый движок, велик файл) — как раньше: текстовый ведёт движок, со сканом — макет',
                      r['noCompare'].get('blobs') == ['E'] and r['noCompareScan'].get('blobs') == ['L'], str(r))
                check('клиент: повёрнутая на 90° страница развёрнута к чтению — тот же растр, строки и рисунки, что у прямой',
                      r['turn'] == [0, 270] and r['plain'] == r['turned'] and r['plain']['rot'] == 0 and r['plain']['pics'] and r['plain']['size'][1] > r['plain']['size'][0],
                      str(r['plain'])[:260] + ' / ' + str(r['turned'])[:260])
                check('клиент: вертикальная надпись — отдельный элемент потока, читается снизу вверх',
                      r['label'] == [['Образец № 12', 1]] and len(r['rotFlow']) == 1 and r['rotFlow'][0][:2] == ['Образец № 12', 1], str(r['label']) + ' ' + str(r['rotFlow']))
                rc = r['rotCell'] or {}
                check('DOCX: надпись — клетка с вертикальным текстом (снизу вверх): высота — длина надписи, ширина — кегль, не выше листа',
                      rc.get('dir') == 'btLr' and rc.get('text') == 'Образец № 12' and rc.get('h', 0) > 4 * rc.get('w', 9999) and rc.get('h', 99999) < 14570, str(rc))
                check('ошибок JavaScript в этом прогоне не было', not p4_errors, str(p4_errors))
                p4.close()
            finally:
                srv2.terminate()
                try:
                    srv2.wait(timeout=5)
                except Exception:
                    srv2.kill()

    # ------------------------------------------------------------------ 13
    section('13. Превью содержимого выбранной папки')
    page.evaluate("clearAll()")
    page.click('.mode-option:has(.mode-title:text-is("Все в MD"))')
    fdir = tmp / 'Папка теста'; (fdir / 'sub').mkdir(parents=True)
    (fdir / 'note.md').write_text('# привет', encoding='utf-8')
    (fdir / 'pic.png').write_bytes(make_png(4, 4))
    (fdir / 'sub' / 'doc.pdf').write_bytes(b'%PDF-1.4\n1 0 obj\n%%EOF\n')
    (fdir / 'мусор.xyz').write_bytes(b'??')
    page.set_input_files('#folderInput', str(fdir))
    page.wait_for_timeout(600)
    pv = page.inner_text('#folderPreview')
    shown = not page.evaluate("document.getElementById('folderPreview').hidden")
    check('после выбора папки видно её содержимое', shown and 'Папка теста' in pv and 'файлов: 4' in pv, pv[:150])
    check('в превью пути внутри папки (включая подпапки)',
          all(x in pv for x in ['note.md', 'sub/doc.pdf', 'pic.png', 'мусор.xyz']), pv[:300])
    check('сводка по действиям: 2 в конвертацию, 1 копия, 1 без расширения',
          'в конвертацию: 2' in pv and 'копирование: 1' in pv and 'расширение проверится по содержимому: 1' in pv, pv[:300])
    page.evaluate("clearAll()")
    check('очистка скрывает превью', page.evaluate("document.getElementById('folderPreview').hidden"))

    # ------------------------------------------------------------------ 14
    section('14. Выборка строк и ручной пропуск (клик / Ctrl / Shift)')
    page.evaluate("clearAll()")
    page.set_input_files('#fileInput', [{'name': f'doc{i}.txt', 'mimeType': 'text/plain', 'buffer': 'тест строка'.encode('utf-8')} for i in (1, 2, 3)])
    page.wait_for_timeout(500)
    page.click('#fileList li[data-index="0"] .file-name')
    page.click('#fileList li[data-index="2"] .file-name', modifiers=['Shift'])
    sel = page.evaluate("[...document.querySelectorAll('#fileList li.row-selected')].map(li => li.dataset.index)")
    check('Shift+клик выделяет диапазон 0–2', sel == ['0', '1', '2'], str(sel))
    page.click('#fileList li[data-index="1"] .file-name', modifiers=['Control'])
    sel = page.evaluate("[...document.querySelectorAll('#fileList li.row-selected')].map(li => li.dataset.index)")
    check('Ctrl+клик снимает выделение с середины', sel == ['0', '2'], str(sel))
    page.click('#skipSelectedBtn')
    badges = page.evaluate("[...document.querySelectorAll('#fileList li .status-badge')].map(b => b.textContent)")
    check('выбранные помечены «Пропущен»', all('⏭' in b for i, b in enumerate(badges) if i in (0, 2)) and '⏭' not in badges[1], str(badges))
    check('оставшийся активный файл держит конвертацию доступной', not page.evaluate("document.getElementById('convertBtn').disabled"))
    page.click('#fileList li[data-index="1"] .file-name')
    page.click('#skipSelectedBtn')
    check('все пропущены — конвертация недоступна', page.evaluate("document.getElementById('convertBtn').disabled"))
    page.click('#fileList li[data-index="1"] .file-name')
    page.click('#restoreSelectedBtn')
    badges = page.evaluate("[...document.querySelectorAll('#fileList li .status-badge')].map(b => b.textContent)")
    check('«Вернуть» восстанавливает бейдж обработки', '→ MD' in badges[1] and '⏭' in badges[0], str(badges))
    check('конвертация снова доступна', not page.evaluate("document.getElementById('convertBtn').disabled"))
    page.click('#convertBtn')
    wait_idle(page)
    page.wait_for_timeout(500)
    done = page.evaluate("convertedFiles.map(f => f.name)")
    badges = page.evaluate("[...document.querySelectorAll('#fileList li .status-badge')].map(b => b.textContent)")
    check('конвертируется только не-пропущенный файл', len(done) == 1, str(done))
    check('после конвертации пропущенные остались «Пропущен»', '✓ Готово' in badges[1] and all('⏭' in b for i, b in enumerate(badges) if i in (0, 2)), str(badges))
    page.evaluate("clearAll()")
    check('после очистки кнопки пропуска неактивны', page.evaluate("document.getElementById('skipSelectedBtn').disabled && document.getElementById('restoreSelectedBtn').disabled"))

    # ------------------------------------------------------------------ 15
    section('15. «В папку»: результаты — в подпапку Univerter_results выбранной папки')
    # OPFS (виртуальная файловая система, которой подменяем диалог) недоступна с file:// — отдаём страницу по http
    import functools, http.server, threading
    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a): pass
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(QuietHandler, directory=str(ROOT / 'Univerter_HTML' / 'web')))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    page.goto(f'http://127.0.0.1:{httpd.server_address[1]}/Univerter.html', wait_until='load'); page.wait_for_timeout(700)
    page.evaluate("clearAll()")
    page.click('.mode-option:has(.mode-title:text-is("Все в MD"))')
    page.set_input_files('#fileInput', [{'name': 'Заметка один.txt', 'mimeType': 'text/plain', 'buffer': 'Первый документ'.encode('utf-8')},
                                        {'name': 'Заметка два.txt', 'mimeType': 'text/plain', 'buffer': 'Второй документ'.encode('utf-8')}])
    page.wait_for_timeout(900); page.click('#convertBtn')
    wait_idle(page)
    saved_msgs = []
    page.on('dialog', lambda d: saved_msgs.append(d.message))
    # Диалог выбора папки подменяем папкой в OPFS (виртуальная файловая система Chromium):
    # это настоящие FileSystemDirectoryHandle — запись идёт тем же кодом, что и у пользователя.
    page.evaluate("""async () => {
        await (await navigator.storage.getDirectory()).getDirectoryHandle('picked', { create: true });
        window.__target = await (await navigator.storage.getDirectory()).getDirectoryHandle('picked', { create: true });
        window.showDirectoryPicker = () => Promise.resolve(window.__target);
    }""")
    ls = """async (self) => {                                     // self: выбранная папка — сама Univerter_results
        const res = self ? window.__target : await window.__target.getDirectoryHandle('Univerter_results'); const names = [];
        for await (const [n, h] of res.entries()) if (h.kind === 'file') names.push(n);
        return { names: names.sort(), nested: await res.getDirectoryHandle('Univerter_results').then(() => true, () => false),
                 text: await (await (await res.getFileHandle('Заметка один.md')).getFile()).text() };
    }"""
    page.evaluate("saveAll()")
    r = page.evaluate(ls, False)
    check('в выбранной папке создана подпапка Univerter_results с обоими файлами', r['names'] == ['Заметка два.md', 'Заметка один.md'], str(r))
    check('содержимое записано целиком', 'Первый документ' in r['text'], r['text'][:60])
    check('в сообщении — папка и подпапка', any('Папка: picked/Univerter_results' in m for m in saved_msgs), str(saved_msgs))
    page.evaluate("saveAll()")                                  # файлы уже есть, диалог о перезаписи закрыт → имена с _2
    r = page.evaluate(ls, False)
    check('повторное сохранение не перезаписывает, а добавляет _2',
          r['names'] == ['Заметка два.md', 'Заметка два_2.md', 'Заметка один.md', 'Заметка один_2.md'], str(r))
    page.evaluate("async () => { window.__target = await window.__target.getDirectoryHandle('Univerter_results'); }")   # выбрали саму Univerter_results
    page.evaluate("saveAll()")
    r = page.evaluate(ls, True)
    check('если выбрали саму Univerter_results — пишем прямо в неё, без вложенной одноимённой',
          not r['nested'] and len(r['names']) == 6 and 'Папка: Univerter_results' in saved_msgs[-1] and 'Univerter_results/Univerter_results' not in saved_msgs[-1], str(r['names']) + saved_msgs[-1][-60:])
    # Electron: showDirectoryPicker там нет — та же запись через мост в основной процесс
    calls = page.evaluate("""async () => {
        const calls = [];
        window.univerterFolder = {
            pickSave: async () => ({ name: 'Documents' }),
            saveDir: async (n, c) => { calls.push(['dir', n, c]); return { ok: true }; },
            saveHas: async n => { calls.push(['has', n]); return false; },
            saveWrite: async (n, b) => { calls.push(['write', n, b.byteLength]); return { ok: true }; },
        };
        try { await saveAll(); } finally { delete window.univerterFolder; }
        return calls;
    }""")
    writes = [c for c in calls if c[0] == 'write']
    check('Electron-обёртка: сначала создаётся подпапка Univerter_results', calls[0] == ['dir', 'Univerter_results', True], str(calls))
    check('Electron-обёртка: каждый файл уходит в основной процесс со своим содержимым',
          sorted(w[1] for w in writes) == ['Заметка два.md', 'Заметка один.md'] and all(w[2] > 0 for w in writes), str(writes))
    check('Electron-обёртка: в сообщении имя папки и подпапка', 'Папка: Documents/Univerter_results' in saved_msgs[-1], saved_msgs[-1])
    touched = page.evaluate("""async () => {
        let n = 0;
        window.univerterFolder = { pickSave: async () => ({ canceled: true }), saveDir: async () => { n++; return { ok: true }; },
                                   saveHas: async () => false, saveWrite: async () => { n++; return { ok: true }; } };
        try { await saveAll(); } finally { delete window.univerterFolder; }
        return n;
    }""")
    check('Electron-обёртка: закрытый диалог ничего не пишет', touched == 0, str(touched))
    httpd.shutdown()

    # ------------------------------------------------------------------ 16
    section('16. Desktop (Electron): «В папку» пишет основной процесс в Univerter_results')
    # Python-Playwright не умеет запускать Electron (это есть только в Node-версии), поэтому
    # запускаем приложение сами с --remote-debugging-port и подключаемся к нему по CDP.
    import os, socket, subprocess, time, urllib.request
    APP_DIR = ROOT / 'Univerter_desktop'
    ELECTRON = APP_DIR / 'node_modules' / 'electron' / 'dist' / 'electron.exe'
    app_proc = cdp = None
    if not ELECTRON.exists():
        skip('сквозной прогон в Electron', 'нет node_modules/electron (npm install в Univerter_desktop)')
    else:
        ud = tmp / 'electron-user-data'; dest = tmp / 'Куда сохранить'; dest.mkdir()
        s = socket.socket(); s.bind(('127.0.0.1', 0)); dbg_port = s.getsockname()[1]; s.close()
        # отдельный профиль: не мешать работающему приложению (single instance, порт, engine.log);
        # диалог выбора папки подменяется папкой dest
        env = dict(os.environ, UNIVERTER_TEST_SAVE_FOLDER=str(dest), UNIVERTER_NO_AUTOINSTALL='1')
        app_proc = subprocess.Popen([str(ELECTRON), f'--remote-debugging-port={dbg_port}', f'--user-data-dir={ud}', str(APP_DIR)],
                                    env=env, cwd=str(APP_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(120):                                     # ждём отладочный порт приложения
            try:
                urllib.request.urlopen(f'http://127.0.0.1:{dbg_port}/json/version', timeout=1)
                cdp = f'http://127.0.0.1:{dbg_port}'
                break
            except Exception:
                time.sleep(0.5)
        if not cdp:
            skip('сквозной прогон в Electron', 'приложение не открыло отладочный порт')
    if cdp:
        e_errors = []
        cdp_browser = pw.chromium.connect_over_cdp(cdp)
        try:
            ctx = cdp_browser.contexts[0]
            page_e = None
            for _ in range(60):
                if ctx.pages:
                    page_e = ctx.pages[0]
                    break
                time.sleep(0.5)
            page_e.on('pageerror', lambda e: e_errors.append(str(e)[:140]))
            page_e.on('dialog', lambda d: d.dismiss())
            page_e.wait_for_function("window.__univerterReady === true && window.univerterFolder && typeof window.univerterFolder.pickSave === 'function'", timeout=30000)
            r = page_e.evaluate("""async () => {
                const f = window.univerterFolder, out = {};
                out.pick = await f.pickSave();
                out.dir = await f.saveDir('Univerter_results', true);
                out.before = await f.saveHas('x.txt');
                out.write = await f.saveWrite('x.txt', new Uint8Array([104, 105]));
                out.after = await f.saveHas('x.txt');
                out.bad = [await f.saveWrite('../evil.txt', new Uint8Array([1])), await f.saveWrite('sub/evil.txt', new Uint8Array([1])),
                           await f.saveDir('..', true), await f.saveDir('..\\\\evil', true)];
                return out;
            }""")
            check('выбор папки возвращает только имя, без пути', r['pick'] == {'name': 'Куда сохранить'}, str(r['pick']))
            check('подпапка Univerter_results создана', r['dir'] == {'ok': True} and (dest / 'Univerter_results').is_dir(), str(r['dir']))
            check('файл записан основным процессом',
                  r['before'] is False and r['write'] == {'ok': True} and r['after'] is True and (dest / 'Univerter_results' / 'x.txt').read_bytes() == b'hi', str(r))
            check('выйти за пределы выбранной папки нельзя',
                  all(not b.get('ok') for b in r['bad']) and not (tmp / 'evil.txt').exists() and not (dest / 'evil.txt').exists()
                  and not (dest / 'Univerter_results' / 'sub').exists(), str(r['bad']))
            # как у пользователя: конвертация → кнопка «В папку» → файлы на диске
            page_e.click('.mode-option:has(.mode-title:text-is("Все в MD"))')
            page_e.set_input_files('#fileInput', [{'name': 'Заметка один.txt', 'mimeType': 'text/plain', 'buffer': 'Первый документ'.encode('utf-8')},
                                                  {'name': 'Заметка два.txt', 'mimeType': 'text/plain', 'buffer': 'Второй документ'.encode('utf-8')}])
            page_e.wait_for_timeout(900); page_e.click('#convertBtn')
            wait_idle(page_e)
            page_e.evaluate("saveAll()")
            made = sorted(p.name for p in (dest / 'Univerter_results').iterdir())
            check('кнопка «В папку» в приложении кладёт файлы в Univerter_results',
                  made == ['x.txt', 'Заметка два.md', 'Заметка один.md'] and 'Первый документ' in (dest / 'Univerter_results' / 'Заметка один.md').read_text(encoding='utf-8'), str(made))
            check('ошибок JavaScript в приложении не было', not e_errors, str(e_errors))
        finally:
            # закрыть окно — приложение завершится само (window-all-closed → app.quit → движок остановлен),
            # иначе останется сирота python.exe на порту 8765
            for p in list(cdp_browser.contexts[0].pages) if cdp_browser.contexts else []:
                try: p.close()
                except Exception: pass
            try: cdp_browser.close()
            except Exception: pass
            try: app_proc.wait(timeout=15)
            except Exception: app_proc.kill()

    check('ошибок JavaScript на странице не было', not [e for e in page_errors if not e.startswith('DIALOG')], str(page_errors))
    browser.close()

print(f'\nИтого: пройдено {passed}, не пройдено {failed}, пропущено {skipped}')
sys.exit(1 if failed else 0)
