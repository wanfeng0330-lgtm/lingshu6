@echo off
%SystemRoot%\System32\chcp.com 936 >nul
title 灵枢智护 - 放行防火墙端口 TCP 8001-8003 / UDP 9002-9003
echo 正在为灵枢智护放行 Windows 防火墙入站端口 TCP 8001/8002/8003 与 UDP 9002/9003...
%SystemRoot%\System32\netsh.exe advfirewall firewall delete rule name="Lingshu_Desktop_Robot_Ports" >nul 2>&1
%SystemRoot%\System32\netsh.exe advfirewall firewall delete rule name="Lingshu_Desktop_Robot_UDP_Ports" >nul 2>&1
%SystemRoot%\System32\netsh.exe advfirewall firewall add rule name="Lingshu_Desktop_Robot_Ports" dir=in action=allow protocol=TCP localport=8001,8002,8003
%SystemRoot%\System32\netsh.exe advfirewall firewall add rule name="Lingshu_Desktop_Robot_UDP_Ports" dir=in action=allow protocol=UDP localport=9002,9003
if not errorlevel 1 goto FW_OK
echo [失败] 请右键本文件，选择「以管理员身份运行」！
goto FW_END
:FW_OK
echo [成功] 已放行 TCP 8001/8002/8003 与 UDP 9002/9003（热点重开自动发现）！
:FW_END
pause
