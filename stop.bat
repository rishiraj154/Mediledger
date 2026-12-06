@echo off
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$pf = Join-Path '%~dp0' 'logs\pids.json'; if (Test-Path $pf) { $pids = Get-Content $pf -Raw | ConvertFrom-Json; foreach ($p in @($pids.sensors, $pids.backend, $pids.hardhat)) { if ($p) { & taskkill /PID $p /T /F 2>$null | Out-Null } }; Remove-Item $pf -Force -ErrorAction SilentlyContinue; Write-Host '[OK] MediLedger IoT services stopped.' -ForegroundColor Green } else { Write-Host '[INFO] No running MediLedger PID file found.' -ForegroundColor Yellow }"
if /i not "%~1"=="--no-pause" pause
