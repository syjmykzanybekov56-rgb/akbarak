@echo off
REM АкБарак: запуск авто-печати с автоперезапуском при сбое
chcp 65001 >nul
cd /d "%~dp0"
set "SRV=https://akbarak-production.up.railway.app/terminal/file"
set "KEY="
if exist worker_key.txt set /p KEY=<worker_key.txt
:loop
REM Перед запуском скачиваем свежую версию воркера с сервера АкБарак (если нет интернета — работает старая)
curl -fsSL -H "X-Worker-Key: %KEY%" -o print_worker.new "%SRV%/print_worker.py" && findstr /c:"VERSION =" print_worker.new >nul && move /y print_worker.new print_worker.py >nul
curl -fsSL -H "X-Worker-Key: %KEY%" -o photo_sheet.new "%SRV%/photo_sheet.py" && findstr /c:"def make_sheet" photo_sheet.new >nul && move /y photo_sheet.new photo_sheet.py >nul
if exist photo_sheet.new del photo_sheet.new
if exist print_worker.new del print_worker.new
python print_worker.py
echo Воркер остановился, перезапуск через 10 секунд...
timeout /t 10 /nobreak >nul
goto loop
