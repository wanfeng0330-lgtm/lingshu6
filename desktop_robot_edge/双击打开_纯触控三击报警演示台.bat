@echo off
set "EDGE_DIR=%~dp0"
if "%EDGE_DIR:~-1%"=="\" set "EDGE_DIR=%EDGE_DIR:~0,-1%"
cd /d "%EDGE_DIR%"
start "" "%EDGE_DIR%\.venv\Scripts\pythonw.exe" "%EDGE_DIR%\scripts\demo_qring_touch_sos.py"
