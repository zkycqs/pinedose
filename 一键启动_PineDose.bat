@echo off
chcp 65001 >nul
title PineDose v2.0 一键全自动启动（三端联调）
setlocal
set "ROOT_DIR=%~dp0"
if not defined RK_IP set "RK_IP=192.168.137.45"

echo ============================================================
echo   PineDose v2.0 「眼见为实」主动式服药与微健康督导官
echo   自动发现松果 CAM + 鲁班猫2 自动校时 + PC 中继桥（含飞书推送）
echo ============================================================
echo.

echo [1/2] 正在启动本机 PC 中继桥（自动发现松果 CAM、统一母带锁音、黑匣子与飞书卡片）...
start "PineDose PC Bridge" powershell -NoExit -Command "$env:MAP_API_KEY = [Environment]::GetEnvironmentVariable('MAP_API_KEY', 'User'); python -u '%ROOT_DIR%pc_bridge.py' 0.0.0.0"

echo [2/2] 等待中继桥完成自动发现与校时后打开控制台...
timeout /t 4 /nobreak >nul
start "" "http://%RK_IP%:8080/"
echo.
echo ✅ 启动完成！如需安全收工释放云台，请双击运行「一键收工_释放云台.bat」。
pause
