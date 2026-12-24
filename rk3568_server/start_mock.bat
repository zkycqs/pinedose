@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PINESENTRY_DRIVER=mock
start "" http://127.0.0.1:8090
python server.py 8090
pause
