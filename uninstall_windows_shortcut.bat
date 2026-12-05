@echo off
setlocal
title Unleash-Agent Windows Shortcut Uninstaller

echo [*] Removing Desktop shortcut: Unleash Agent.lnk ...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$desktop = [Environment]::GetFolderPath('Desktop'); " ^
  "$p = Join-Path $desktop 'Unleash Agent.lnk'; " ^
  "if (Test-Path $p) { Remove-Item $p -Force }"

echo [*] Removing right-click "Open Unleash" context menu entries...
reg delete "HKCU\Software\Classes\DesktopBackground\Shell\OpenUnleash" /f >nul 2>&1
reg delete "HKCU\Software\Classes\Directory\Background\shell\OpenUnleash" /f >nul 2>&1

echo [OK] Unleash-Agent Desktop shortcut and context menu removed.
pause
