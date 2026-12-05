// Univerter — главный процесс Electron.
const { app, BrowserWindow, Menu, shell, session, dialog, ipcMain } = require('electron');
const path = require('path');
const fs = require('fs');
const http = require('http');
const { spawn } = require('child_process');
const { startServer } = require('./lib/server');

const PREFERRED_PORT = 47821;
const ENGINE_PORT = 8765;
let win = null, srv = null, origin = '', engineProc = null;

// звуковой сигнал после конвертации должен играть без предварительного клика
app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required');

if (!app.requestSingleInstanceLock()) { app.quit(); }
else {
  app.on('second-instance', () => { if (win) { if (win.isMinimized()) win.restore(); win.focus(); } });
  // Внутри else: без этого второй экземпляр успевал поднять второй сервер, окно и движок до выхода.
  app.whenReady().then(async () => {
    startEngineIfNeeded().catch(() => {});       // окно открываем сразу; статус движка страница увидит при опросе /health
    await createWindow();
  }).catch(err => {
    dialog.showErrorBox('Univerter не запустился', String(err && err.stack || err));
    app.quit();
  });
}

/* ============================================================
   Локальный движок (Python: Indra OCR + точный DOCX ↔ PDF).
   В упакованном приложении движок лежит в resources/engine (extraResources),
   в репозитории — в соседней папке ../Univerter_HTML (режим npm start).
   Приложение само поднимает движок, если на 127.0.0.1:8765 ещё никто не отвечает;
   запущенный нами процесс завершаем при выходе. Чужой (запущенный вручную) — не трогаем.
   Недостающие pip-пакеты движок ставит сам при первом запуске, веса Indra качает тоже сам.
   ============================================================ */
function engineScriptPath() {
  const bundled = path.join(process.resourcesPath || '', 'engine', 'server', 'univerter_server.py');
  if (fs.existsSync(bundled)) return bundled;
  const repo = path.join(__dirname, '..', 'Univerter_HTML', 'server', 'univerter_server.py');
  return fs.existsSync(repo) ? repo : null;
}

function engineAlive() {
  return new Promise((resolve) => {
    const req = http.get({ host: '127.0.0.1', port: ENGINE_PORT, path: '/health', timeout: 1500 }, (res) => {
      res.resume();                                          // тело не читаем — важен только статус
      resolve(res.statusCode === 200);
    });
    req.on('timeout', () => { req.destroy(); resolve(false); });
    req.on('error', () => resolve(false));
  });
}

/* Спрашиваем у py-лаунчера путь к настоящему python.exe (именно -3: py без ключа
   может указать и Python 2, тогда движок молча умирает на первом же print).
   Это важно: py.exe порождает python.exe как ребёнка, и kill() по лаунчеру
   оставляет сервер-сироту на порту 8765. */
function resolvePython() {
  return new Promise((resolve) => {
    let q;
    try { q = spawn('py', ['-3', '-c', 'import sys; print(sys.executable)'], { windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'] }); }
    catch (e) { return resolve(null); }
    let out = '', settled = false;
    const done = (r) => { if (!settled) { settled = true; clearTimeout(to); resolve(r); } };
    const to = setTimeout(() => { try { q.kill(); } catch (e) {} done(null); }, 4000);
    q.stdout.on('data', (d) => { out += d; });
    q.once('error', () => done(null));
    q.once('exit', () => {
      const exe = out.trim().split(/\r?\n/).pop() || '';
      done(exe.toLowerCase().endsWith('.exe') ? exe : null);
    });
  });
}

/* outcome: 'running' — за 3 с не умер; 'exited' — интерпретатор есть, но движок завершился;
   'no-such-command' — интерпретатора нет (пробуем следующий).
   engineProc присваиваем СРАЗУ после spawn: если приложение закроют в первые секунды,
   will-quit всё равно убьёт запускающийся движок (иначе — сирота на порту 8765). */
function trySpawnEngine(cmd, dir, log) {
  return new Promise((resolve) => {
    let p;
    try { p = spawn(cmd, ['univerter_server.py'], { cwd: dir, stdio: ['ignore', log, log], windowsHide: true }); }
    catch (e) { return resolve({ outcome: 'no-such-command' }); }
    engineProc = p;
    p.once('exit', () => { if (engineProc === p) engineProc = null; });  // не держим мёртвый PID: taskkill по переполненному PID убил бы чужой процесс
    let settled = false;
    const to = setTimeout(() => { if (!settled) { settled = true; resolve({ outcome: 'running' }); } }, 3000);
    p.once('error', () => { if (!settled) { settled = true; clearTimeout(to); if (engineProc === p) engineProc = null; resolve({ outcome: 'no-such-command' }); } });
    p.once('exit', () => { if (!settled) { settled = true; clearTimeout(to); if (engineProc === p) engineProc = null; resolve({ outcome: 'exited' }); } });
  });
}

async function startEngineIfNeeded() {
  if (await engineAlive()) return;
  const script = engineScriptPath();
  if (!script) return;                                       // движка рядом нет — интерфейс работает без OCR
  const dir = path.dirname(script);
  const logPath = path.join(app.getPath('userData'), 'engine.log');
  try { const st = fs.statSync(logPath); if (st.size > 1024 * 1024) fs.writeFileSync(logPath, ''); } catch (e) {}
  try { fs.appendFileSync(logPath, `\n=== ${new Date().toISOString()} движок: ${script} ===\n`); } catch (e) {}
  let log;
  try { log = fs.openSync(logPath, 'a'); } catch (e) { log = 'ignore'; }
  const pyExe = await resolvePython();
  for (const cmd of [pyExe, 'python'].filter(Boolean)) {
    const { outcome } = await trySpawnEngine(cmd, dir, log);
    if (outcome === 'running') return;
    if (outcome === 'exited') break;                         // интерпретатор есть, но движок упал — другой не поможет
  }
}

/* ============================================================
   Выбор папки в десктопе. <input webkitdirectory> в Electron ненадёжен —
   диалог может молча не открываться, поэтому кнопка «Добавить папку»
   идёт через нативный dialog.showOpenDialog, а файлы читает main-процесс.
   Пути наружу не передаются: рендер обращается к файлу по индексу последней
   выбранной папки. Браузерная версия продолжает пользоваться webkitdirectory.
   ============================================================ */
let pickedFolder = null;                     // { dir, files: [{name, abs, relPath, size, mtimeMs}] }
const FOLDER_PICK_LIMIT = 5000;              // защита от безумно больших деревьев
const FOLDER_FILE_MAX = 300 * 1024 * 1024;   // как MAX_BYTES на сервере: больше он всё равно не примет
const FOLDER_TOTAL_MAX = 1024 * 1024 * 1024; // содержимое попадает в память рендера — больше не обещаем

async function walkPickedDir(root) {
  const out = [];
  let total = 0, skippedBig = 0, truncated = false;
  const stack = [root];
  while (stack.length && out.length < FOLDER_PICK_LIMIT) {
    const dir = stack.pop();
    let entries;
    try { entries = fs.readdirSync(dir, { withFileTypes: true }); }
    catch (e) { continue; }                                  // недоступная подпапка — пропускаем
    for (const ent of entries) {
      const full = path.join(dir, ent.name);
      if (ent.isDirectory()) { stack.push(full); continue; }
      if (!ent.isFile()) continue;
      let size = 0, mtimeMs = 0;
      try { const st = fs.statSync(full); size = Number(st.size); mtimeMs = Number(st.mtimeMs); } catch (e) {}
      if (size > FOLDER_FILE_MAX) { skippedBig++; continue; }
      if (total + size > FOLDER_TOTAL_MAX) { truncated = true; break; }
      // relPath начинается с имени выбранной папки — как webkitRelativePath в браузере:
      // иначе превью считает корнем каждый верхнеуровневый файл («Содержимое папок (3)»)
      const rootName = path.basename(root);
      const inner = path.relative(root, full).split(path.sep).join('/');
      out.push({ name: ent.name, abs: full, size, mtimeMs,
                 relPath: rootName ? `${rootName}/${inner}` : inner });
      total += size;
      if (out.length >= FOLDER_PICK_LIMIT) { truncated = true; break; }
    }
    if (truncated) break;
  }
  return { files: out, skippedBig, truncated };
}

ipcMain.handle('pick-folder', async (e) => {
  const win = BrowserWindow.fromWebContents(e.sender);
  const logPick = (msg) => {                                   // любой исход диалога — в лог, иначе «пустая очередь» не от diagnosтировать
    try { fs.appendFileSync(path.join(app.getPath('userData'), 'engine.log'),
      `${new Date().toISOString()} pick-folder: ${msg}\n`); } catch (err) {}
  };
  let res;
  try {
    if (process.env.UNIVERTER_TEST_FOLDER) {     // тестовый шов для e2e: диалог подменяется переменной окружения
      res = { canceled: false, filePaths: [process.env.UNIVERTER_TEST_FOLDER] };
    } else {
      if (win) {                                 // поднимаем окно: за полноэкранной игрой модальный диалог
        if (win.isMinimized()) win.restore();    // невидим и закрывается, не дожидаясь выбора
        win.show();
        win.focus();
      }
      res = await dialog.showOpenDialog(win, { title: 'Выберите папку', properties: ['openDirectory'] });
    }
  } catch (err) {
    logPick(`ОШИБКА ДИАЛОГА: ${err && err.message || err}`);
    return null;
  }
  if (res.canceled || !res.filePaths.length) {
    logPick('диалог закрыт без выбора');
    return { canceled: true };
  }
  const dir = res.filePaths[0];
  const walk = await walkPickedDir(dir);
  pickedFolder = { dir, files: walk.files };
  logPick(`${dir} — файлов: ${walk.files.length}` +
          `${walk.skippedBig ? `, пропущено больших: ${walk.skippedBig}` : ''}${walk.truncated ? ', усечено' : ''}`);
  return { v: 2, dir: path.basename(dir), count: walk.files.length, truncated: walk.truncated, skippedBig: walk.skippedBig,
           files: walk.files.map(({ name, relPath, size, mtimeMs }) => ({ name, relPath, size, mtimeMs })) };
});

ipcMain.handle('read-picked-file', async (e, index) => {
  const i = Number(index);
  if (!pickedFolder || !Number.isInteger(i) || i < 0 || i >= pickedFolder.files.length) return null;
  try { return await fs.promises.readFile(pickedFolder.files[i].abs); }
  catch (err) { return null; }
});

/* ============================================================
   Сохранение результатов в папку (кнопка «В папку»). Браузерного showDirectoryPicker
   в Electron нет, поэтому папку выбирает нативный диалог, а файлы пишет main-процесс.
   Как и в pick-folder, путь наружу не передаётся: рендер знает только имя папки и
   обращается к файлам по именам. Писать можно только внутрь выбранной папки и одной
   её подпапки (Univerter_results рендер создаёт через save-dir), имена — без разделителей путей.
   ============================================================ */
let saveRoot = null, saveTarget = null;        // выбранная папка и папка, в которую идёт запись
const SAFE_NAME = n => typeof n === 'string' && n.length > 0 && n.length < 255 &&
  path.basename(n) === n && n !== '.' && n !== '..' && !/[\\/:*?"<>|\u0000]/.test(n);
const logSave = (msg) => {                     // любой исход диалога — в лог, как у pick-folder
  try { fs.appendFileSync(path.join(app.getPath('userData'), 'engine.log'), `${new Date().toISOString()} save-pick: ${msg}\n`); } catch (err) {}
};

ipcMain.handle('save-pick', async (e) => {
  const win = BrowserWindow.fromWebContents(e.sender);
  saveRoot = saveTarget = null;                 // новый выбор — прежняя папка забывается
  let res;
  try {
    if (process.env.UNIVERTER_TEST_SAVE_FOLDER) {   // тестовый шов для e2e: диалог подменяется переменной окружения
      res = { canceled: false, filePaths: [process.env.UNIVERTER_TEST_SAVE_FOLDER] };
    } else {
      if (win) {                                 // поднимаем окно: за полноэкранной игрой модальный диалог невидим
        if (win.isMinimized()) win.restore();
        win.show();
        win.focus();
      }
      res = await dialog.showOpenDialog(win, { title: 'Куда сохранить результаты', defaultPath: app.getPath('downloads'),
                                               properties: ['openDirectory', 'createDirectory'] });
    }
  } catch (err) {
    logSave(`ОШИБКА ДИАЛОГА: ${err && err.message || err}`);
    return { canceled: true };
  }
  if (res.canceled || !res.filePaths.length) {
    logSave('диалог закрыт без выбора');
    return { canceled: true };
  }
  saveRoot = saveTarget = res.filePaths[0];
  logSave(saveRoot);
  return { name: path.basename(saveRoot) };
});

ipcMain.handle('save-dir', async (e, name, create) => {      // подпапка выбранной папки — ровно один уровень
  if (!saveRoot || !SAFE_NAME(name)) return { ok: false, error: 'недопустимое имя папки' };
  const dir = path.join(saveRoot, name);
  try {
    if (create) await fs.promises.mkdir(dir, { recursive: true });
    else if (!(await fs.promises.stat(dir)).isDirectory()) return { ok: false, error: 'это не папка' };
  } catch (err) { return { ok: false, error: err.message }; }
  saveTarget = dir;
  return { ok: true };
});

ipcMain.handle('save-has', async (e, name) => !!(saveRoot && saveTarget && SAFE_NAME(name) && fs.existsSync(path.join(saveTarget, name))));

ipcMain.handle('save-write', async (e, name, bytes) => {
  if (!saveRoot || !saveTarget || !SAFE_NAME(name) || bytes == null) return { ok: false, error: 'недопустимое имя файла' };
  try {
    await fs.promises.writeFile(path.join(saveTarget, name), Buffer.from(bytes));   // перезапись — как createWritable в браузере
    return { ok: true };
  } catch (err) { return { ok: false, error: err.message }; }
});

function buildMenu() {
  const isMac = process.platform === 'darwin';
  const t = [
    ...(isMac ? [{ role: 'appMenu' }] : []),
    { label: 'Файл', submenu: [isMac ? { role: 'close', label: 'Закрыть' } : { role: 'quit', label: 'Выход' }] },
    { label: 'Правка', submenu: [
      { role: 'undo', label: 'Отменить' }, { role: 'redo', label: 'Повторить' }, { type: 'separator' },
      { role: 'cut', label: 'Вырезать' }, { role: 'copy', label: 'Копировать' }, { role: 'paste', label: 'Вставить' }, { role: 'selectAll', label: 'Выделить всё' }] },
    { label: 'Вид', submenu: [
      { role: 'reload', label: 'Перезагрузить' }, { role: 'togglefullscreen', label: 'Во весь экран' }, { type: 'separator' },
      { role: 'zoomIn', label: 'Увеличить' }, { role: 'zoomOut', label: 'Уменьшить' }, { role: 'resetZoom', label: 'Масштаб 100%' }, { type: 'separator' },
      { role: 'toggleDevTools', label: 'Инструменты разработчика' }] },
    { label: 'Справка', submenu: [{
      label: 'О программе', click: () => dialog.showMessageBox(win, {
        type: 'info', title: 'Univerter', message: 'Univerter ' + app.getVersion(),
        detail: 'Универсальный конвертер документов. Интерфейс работает без интернета; при первом запуске движок сам докачает недостающие пакеты и веса OCR.'
      }) }] }
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(t));
}

async function createWindow() {
  if (!srv) {                                  // при повторном открытии окна на macOS сервер уже работает
    const started = await startServer(path.join(__dirname, 'src'), PREFERRED_PORT);
    srv = started.server; origin = `http://127.0.0.1:${started.port}`;
  }

  win = new BrowserWindow({
    width: 1280, height: 900, minWidth: 900, minHeight: 640, title: 'Univerter', backgroundColor: '#e8f7d4',
    icon: path.join(__dirname, 'build', 'icon.png'),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true, nodeIntegration: false, sandbox: true, spellcheck: false,
      backgroundThrottling: false // конвертация не должна замедляться, когда окно свёрнуто
    }
  });

  // страница не должна уходить на другие адреса; внешние ссылки открываются в браузере системы
  win.webContents.on('will-navigate', (e, url) => { if (!url.startsWith(origin)) { e.preventDefault(); if (/^https?:/i.test(url)) shell.openExternal(url); } });
  win.webContents.setWindowOpenHandler(({ url }) => { if (/^https?:/i.test(url) && !url.startsWith(origin)) shell.openExternal(url); return { action: 'deny' }; });

  session.defaultSession.setPermissionRequestHandler((wc, permission, cb) => {
    cb(['clipboard-read', 'clipboard-sanitized-write', 'fileSystem'].includes(permission));
  });
  // сохранение результата: стандартный диалог «Сохранить как…» показывает сама Электрон

  buildMenu();
  await win.loadURL(origin + '/');
  win.on('closed', () => { win = null; });
}

app.on('window-all-closed', () => {
  // на macOS приложение принято оставлять в доке; сервер при этом продолжает работать
  if (process.platform !== 'darwin') { if (srv) srv.close(); app.quit(); }
});
app.on('will-quit', () => {
  if (!engineProc) return;                                   // чужой движок не трогаем — только свой
  try {
    if (process.platform === 'win32')                        // tree-kill: python и его дочерние (soffice и пр.)
      spawn('taskkill', ['/PID', String(engineProc.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' });
    else engineProc.kill();
  } catch (e) {}
});
app.on('activate', () => { if (!BrowserWindow.getAllWindows().length) createWindow(); });
