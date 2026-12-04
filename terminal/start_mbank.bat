@echo off
chcp 65001 >nul
cd /d "%~dp0"
title AkBarak - kanal MBank
where python >nul 2>nul || (echo Python ne naiden. Ustanovite Python s python.org & pause & exit /b)
python -c "import requests" 2>nul || python -m pip install requests
set "SRV=https://akbarak-production.up.railway.app/terminal/file"
set "KEY="
if exist worker_key.txt set /p KEY=<worker_key.txt
:loop
curl -fsSL -H "X-Worker-Key: %KEY%" -o mkassa_relay.new "%SRV%/mkassa_relay.py" && findstr /c:"VERSION =" mkassa_relay.new >nul && move /y mkassa_relay.new mkassa_relay.py >nul
if exist mkassa_relay.new del mkassa_relay.new
python mkassa_relay.py
echo Perezapusk cherez 10 sekund...
timeout /t 10 /nobreak >nul
goto loop
