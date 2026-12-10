@echo off
%SystemRoot%\System32\chcp.com 936 >nul
title 灵枢智护 V5.3 - 私有小智后端 + 边缘安全中枢 + 本地智控台
set "EDGE_DIR=%~dp0"
if "%EDGE_DIR:~-1%"=="\" set "EDGE_DIR=%EDGE_DIR:~0,-1%"
for %%I in ("%EDGE_DIR%\..") do set "REPO_DIR=%%~fI"
set "XIAOZHI_DIR=%REPO_DIR%\xiaozhi-esp32-server"

echo ============================================================================
echo   灵枢智护 V5.3 - 全私有化桌面机器人大脑一键启动台
echo   - 本地智控台 : http://127.0.0.1:8002/
echo   - 私有小智WS : 端口 8001 [SileroVAD + Sherpa离线ASR + 千问 + Qwen3-TTS]
echo   - 私有OTA/推 : 端口 8003 [OTA自动下发 + 主动播报 + 零重启热更新]
echo   - 指环采集   : ESP32-C3 独立指环微网关 [30分钟离线缓存同步 + 纯电容三击报警]
echo ============================================================================
echo.

%SystemRoot%\System32\netstat.exe -ano | %SystemRoot%\System32\findstr.exe /C:":8002 " | %SystemRoot%\System32\findstr.exe /C:"LISTENING" >nul 2>&1
if not errorlevel 1 goto EDGE_RUNNING
echo [1/2] 正在启动 灵枢边缘中枢 + 离线声纹 + 中医RAG + 本地智控台 [端口 8002]...
start "灵枢智控台与边缘中枢 :8002" cmd /k "%SystemRoot%\System32\chcp.com 65001 >nul && set PYTHONUTF8=1 && set PYTHONIOENCODING=utf-8 && cd /d ""%EDGE_DIR%"" && ""%EDGE_DIR%\.venv\Scripts\python.exe"" -m uvicorn lingshu_edge_hub.main:app --host 0.0.0.0 --port 8002"
%SystemRoot%\System32\timeout.exe /t 4 /nobreak >nul
goto CHECK_XIAOZHI

:EDGE_RUNNING
echo [1/2] 灵枢边缘中枢与智控台 [端口 8002] 已在运行，跳过重复启动。

:CHECK_XIAOZHI
%SystemRoot%\System32\netstat.exe -ano | %SystemRoot%\System32\findstr.exe /C:":8001 " | %SystemRoot%\System32\findstr.exe /C:"LISTENING" >nul 2>&1
if not errorlevel 1 goto XIAOZHI_RUNNING
echo [2/2] 正在启动 私有小智语音后端 [端口 8001 / 8003]...
start "灵枢小智语音后端 :8001/:8003" cmd /k "%SystemRoot%\System32\chcp.com 65001 >nul && set PYTHONUTF8=1 && set PYTHONIOENCODING=utf-8 && cd /d ""%XIAOZHI_DIR%"" && ""%XIAOZHI_DIR%\.venv\Scripts\python.exe"" app.py"
%SystemRoot%\System32\timeout.exe /t 3 /nobreak >nul
goto OPEN_CONSOLE

:XIAOZHI_RUNNING
echo [2/2] 私有小智语音后端 [端口 8001 / 8003] 已在运行，跳过重复启动。

:OPEN_CONSOLE
start "" "http://127.0.0.1:8002/"
echo.
echo [完成] 全套后端已就绪，并为您打开本地智控台：http://127.0.0.1:8002/
echo [提示] 如需连接开发板，请确认电脑已连上「与 ESP32-S3 / ESP32-C3 相同的局域网 Wi-Fi 或手机热点」。
echo.
pause
