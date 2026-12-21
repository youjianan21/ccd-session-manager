@echo off
chcp 65001 >nul
cd /d "%~dp0"
python "restore_sessions.py" %*
pause
