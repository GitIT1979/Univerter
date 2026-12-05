// Преднастройка окна: страница изолирована, ей доступны только сведения о платформе,
// нативный выбор папки и запись результатов в выбранную папку (webkitdirectory и
// showDirectoryPicker в Electron ненадёжи — см. main.js).
const { contextBridge, ipcRenderer } = require('electron');
contextBridge.exposeInMainWorld('univerterDesktop', { platform: process.platform, versions: { electron: process.versions.electron, chrome: process.versions.chrome } });
contextBridge.exposeInMainWorld('univerterFolder', {
  pick: () => ipcRenderer.invoke('pick-folder'),              // открывает диалог, возвращает список файлов папки
  read: (i) => ipcRenderer.invoke('read-picked-file', i),     // содержимое i-го файла последней выбранной папки
  pickSave: () => ipcRenderer.invoke('save-pick'),            // папка для результатов: { canceled } или { name }
  saveDir: (name, create) => ipcRenderer.invoke('save-dir', name, create),
  saveHas: (name) => ipcRenderer.invoke('save-has', name),
  saveWrite: (name, bytes) => ipcRenderer.invoke('save-write', name, bytes)
});
