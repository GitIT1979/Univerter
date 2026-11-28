// Преднастройка окна: страница изолирована, ей доступны только сведения о платформе
// и нативный выбор папки (webkitdirectory в Electron ненадёжен — см. main.js).
const { contextBridge, ipcRenderer } = require('electron');
contextBridge.exposeInMainWorld('univerterDesktop', { platform: process.platform, versions: { electron: process.versions.electron, chrome: process.versions.chrome } });
contextBridge.exposeInMainWorld('univerterFolder', {
  pick: () => ipcRenderer.invoke('pick-folder'),              // открывает диалог, возвращает список файлов папки
  read: (i) => ipcRenderer.invoke('read-picked-file', i)      // содержимое i-го файла последней выбранной папки
});
