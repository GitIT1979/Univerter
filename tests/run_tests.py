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
