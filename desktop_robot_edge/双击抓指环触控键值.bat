@echo off
%SystemRoot%\System32\chcp.com 936 >nul
title 灵枢智护 - 抓取指环触控 Raw HID 键值
%SystemRoot%\System32\chcp.com 65001 >nul
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set "EDGE_DIR=%~dp0"
if "%EDGE_DIR:~-1%"=="\" set "EDGE_DIR=%EDGE_DIR:~0,-1%"
cd /d "%EDGE_DIR%"
"%EDGE_DIR%\.venv\Scripts\python.exe" "%EDGE_DIR%\scripts\sniff_r08_raw_hid.py"
echo.
pause
