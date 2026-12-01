@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === Univerter: полный запуск ===
echo.

rem --- Точка входа со полным функционалом: движок (Python: OCR, точный DOCX-PDF) + приложение.
rem     1) Если собран packaged-вариант (dist\win-unpacked\Univerter.exe) — запускаем его:
rem        он сам поднимает движок из resources\engine при старте и завершает его при выходе.
rem     2) Иначе — dev-режим: движок из Univerter_HTML + Electron из Univerter_desktop (npm).
rem     Python 3.10+ нужен в обоих случаях (без него — работа без OCR и точного DOCX-PDF).
rem     Порядок остановки: закройте окно Univerter — движок завершится сам; либо Ctrl+C в этом окне.

where py >nul 2>nul || (echo [!] Python не найден — приложение запустится без OCR и точного DOCX-PDF. & echo     Установите Python 3.10+ с python.org, поставьте галочку "Add python.exe to PATH". & echo.)

if exist "Univerter_desktop\dist\win-unpacked\Univerter.exe" (
    echo Запускаю собранное приложение ^(движок поднимется сам^)...
    start "" "Univerter_desktop\dist\win-unpacked\Univerter.exe"
    echo Готово. Окно этого файла можно закрыть.
    exit /b 0
)

echo Собранного приложения нет — dev-режим ^(нужны Node.js и npm^).
where npm >nul 2>nul || (echo [!] npm не найден. Установите Node.js 20+ с https://nodejs.org & pause & exit /b 1)

rem --- Движок: если ещё не работает, поднимаем свёрнутым окном ---
netstat -ano | findstr /R /C:":8765 .*LISTENING" >nul 2>nul
if errorlevel 1 (
    if exist "Univerter_HTML\server\univerter_server.py" (
        where py >nul 2>nul && (
            echo Запускаю локальный движок...
            start "Univerter engine (Python)" /D "Univerter_HTML" /MIN cmd /c "py server\univerter_server.py"
            ping -n 3 127.0.0.1 >nul
        ) || echo [!] Движок не запущен: Python не найден.
    ) || echo [i] Рядом нет Univerter_HTML с движком — интерфейс запустится без OCR.
) else (
    echo Локальный движок уже запущен — использую его.
)

rem --- Electron в dev-режиме ---
cd Univerter_desktop
if not exist "node_modules\electron" (
    echo Первая установка зависимостей — npm install...
    call npm install || (echo [!] Не удалось установить зависимости. Проверьте интернет и запустите файл снова & pause & exit /b 1)
)
echo Запускаю Univerter...
call npm start || (echo [!] Приложение завершилось с ошибкой. Запустите npm install и попробуйте снова & pause & exit /b 1)
