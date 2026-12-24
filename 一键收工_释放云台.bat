@echo off
chcp 65001 >nul
title PineDose 一键安全收工（释放云台卸力）
echo ============================================================
echo   正在安全释放双轴舵机 PWM 卸力，防止长时间通电发烫...
echo ============================================================
powershell -NoProfile -Command "try { Invoke-RestMethod -Uri 'http://192.168.137.45:8080/api/gimbal/release' -Method Post -ContentType 'application/json' -Body '{}' -TimeoutSec 3 | Out-Null; Write-Host '✅ 双轴云台已安全断开 PWM 卸力！' -ForegroundColor Green } catch { Write-Host '⚠️ 鲁班猫2 当前未在线，跳过云台释放。' -ForegroundColor Yellow }"

echo 正在关闭本机 PC 中继桥进程...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*pc_bridge.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
echo ✅ 已安全收工！
timeout /t 2 /nobreak >nul
