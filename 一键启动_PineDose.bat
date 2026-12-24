@echo off
chcp 65001 >nul
title PineDose 一键全自动启动（三端联调）
echo ============================================================
echo   PineDose 「眼见为实」老年人主动式服药与微健康督导官
echo   正在一键检测并拉起三端服务（鲁班猫2 + 松果CAM + PC中继桥）
echo ============================================================
echo.

set PINEACAM_IP=10.232.11.200
set PC_WLAN_IP=10.232.11.110
set RK_IP=192.168.137.45

for /f "usebackq delims=" %%i in (`powershell -NoProfile -Command "(Get-NetIPAddress -AddressFamily IPv4 -InterfaceAlias WLAN -ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress"`) do set PC_WLAN_IP=%%i
echo [1/4] 检测到电脑当前 WLAN IP: %PC_WLAN_IP% (松果 CAM 目标 IP: %PINEACAM_IP%)

echo [2/4] 正在校准鲁班猫2 (%RK_IP%) 时间并拉起后端服务...
for /f "usebackq delims=" %%t in (`powershell -NoProfile -Command "Get-Date -Format 'yyyy-MM-dd HH:mm:ss'"`) do set NOW_TIME=%%t
ssh -n -o ConnectTimeout=5 lubancat "sudo -n date -s '%NOW_TIME%' >/dev/null 2>&1; systemctl is-active pinedose-server.service >/dev/null 2>&1 || (sudo -n systemd-run --no-block --unit=pinedose-server --property=Restart=always --property=RestartSec=2 --property=WorkingDirectory=/home/cat/pinesentry_server /usr/bin/python3 /home/cat/pinesentry_server/server.py)"
echo       鲁班猫2 后端已就绪。

echo [3/4] 正在拉起松果 CAM (%PINEACAM_IP%) 追踪与播音服务...
ssh -n -b %PC_WLAN_IP% -o ConnectTimeout=5 root@%PINEACAM_IP% "systemctl is-active pinedose-speaker.service >/dev/null 2>&1 || systemd-run --no-block --unit=pinedose-speaker --property=Restart=always --property=RestartSec=2 /bin/bash -lc 'exec python3 -u /maixapp/apps/pinedose_tracker/speaker_srv.py'; systemctl stop pinedose-tracker.service 2>/dev/null || true; systemctl reset-failed pinedose-tracker.service 2>/dev/null || true; systemd-run --no-block --unit=pinedose-tracker --property=Restart=always --property=RestartSec=2 /bin/bash -lc 'export PINEDOSE_GIMBAL_HOST=%PC_WLAN_IP%; export PINEDOSE_GIMBAL_UDP_PORT=8081; export PINEDOSE_VLM_URL=http://%PC_WLAN_IP%:18081/api/vlm_verify; exec python3 -u /maixapp/apps/pinedose_tracker/main.py'"
echo       松果 CAM 服务已就绪。

echo [4/4] 正在启动本机 PC 中继桥（语音缓存 + 视觉核验 + 黑匣子）...
start "PineDose PC Bridge" powershell -NoExit -Command "$env:MAP_API_KEY = [Environment]::GetEnvironmentVariable('MAP_API_KEY', 'User'); $env:PINEACAM_HOST = '%PINEACAM_IP%'; python 'D:\work\pinesentry\pc_bridge.py' 0.0.0.0"

timeout /t 3 /nobreak >nul
start "" "http://%RK_IP%:8080/"
echo.
echo ✅ 三端服务已全部拉起，控制台已在浏览器打开！
echo    如需安全下班卸力，请双击运行「一键收工_释放云台.bat」。
pause
