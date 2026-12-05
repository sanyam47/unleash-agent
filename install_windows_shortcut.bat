@echo off
setlocal
title Unleash-Agent Windows Shortcut ^& Context Menu Installer

set "REPO_DIR=%~dp0"
if "%REPO_DIR:~-1%"=="\" set "REPO_DIR=%REPO_DIR:~0,-1%"

set "PYW_BIN="
for /f "delims=" %%P in ('where pythonw.exe 2^>nul') do (
    echo %%P | findstr /I "WindowsApps" >nul
    if errorlevel 1 (
        set "PYW_BIN=%%P"
        goto :found_pyw
    )
)
if exist "%REPO_DIR%\venv\Scripts\pythonw.exe" (
    set "PYW_BIN=%REPO_DIR%\venv\Scripts\pythonw.exe"
) else (
    set "PYW_BIN=pythonw.exe"
)
:found_pyw

set "LAUNCHER=%REPO_DIR%\backend\scripts\launch_app_silent.py"
set "ICON_FILE=%REPO_DIR%\frontend\assets\favicon.ico"

echo [*] Creating Desktop shortcut: Unleash Agent.lnk ...
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$sh = New-Object -ComObject WScript.Shell; " ^
  "$desktop = [Environment]::GetFolderPath('Desktop'); " ^
  "$lnk = $sh.CreateShortcut((Join-Path $desktop 'Unleash Agent.lnk')); " ^
  "$lnk.TargetPath = '%PYW_BIN%'; " ^
  "$lnk.Arguments = '\"%LAUNCHER%\"'; " ^
  "$lnk.WorkingDirectory = '%REPO_DIR%'; " ^
  "$lnk.IconLocation = '%ICON_FILE%,0'; " ^
  "$lnk.Description = 'Unleash-Agent Studio & Floating Gyro Sphere (Ctrl+Shift+Space)'; " ^
  "$lnk.Save()"

if %errorlevel% neq 0 (
    echo [ERROR] Failed to create Desktop shortcut.
    pause
    exit /b 1
)

echo [*] Registering right-click "Open Unleash" context menu (Desktop ^& Folders)...
reg add "HKCU\Software\Classes\DesktopBackground\Shell\OpenUnleash" /ve /d "Open Unleash" /f >nul
reg add "HKCU\Software\Classes\DesktopBackground\Shell\OpenUnleash" /v "Icon" /d "\"%ICON_FILE%\"" /f >nul
reg add "HKCU\Software\Classes\DesktopBackground\Shell\OpenUnleash\command" /ve /d "\"%PYW_BIN%\" \"%LAUNCHER%\"" /f >nul

reg add "HKCU\Software\Classes\Directory\Background\shell\OpenUnleash" /ve /d "Open Unleash" /f >nul
reg add "HKCU\Software\Classes\Directory\Background\shell\OpenUnleash" /v "Icon" /d "\"%ICON_FILE%\"" /f >nul
reg add "HKCU\Software\Classes\Directory\Background\shell\OpenUnleash\command" /ve /d "\"%PYW_BIN%\" \"%LAUNCHER%\"" /f >nul

echo.
echo [OK] Installed:
echo      1. Desktop shortcut: "Unleash Agent"
echo      2. Right-click Desktop / Folder menu: "Open Unleash"
echo      (Run uninstall_windows_shortcut.bat anytime to remove both.)
echo.
pause
