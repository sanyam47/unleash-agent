@echo off
title Unleash Silent Browser (CDP Port 9222)
echo Launching browser with CDP remote debugging on 127.0.0.1:9222...
echo (Your mouse cursor stays completely free during Unleash browser tasks.)

set "BROWSER_EXE="
if exist "C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe" (
    set "BROWSER_EXE=C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"
) else if exist "C:\Program Files\Google\Chrome\Application\chrome.exe" (
    set "BROWSER_EXE=C:\Program Files\Google\Chrome\Application\chrome.exe"
) else if exist "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" (
    set "BROWSER_EXE=C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
)

if "%BROWSER_EXE%"=="" (
    echo [ERROR] Could not find Brave, Chrome, or Edge.
    pause
    exit /b 1
)

echo [OK] Starting: %BROWSER_EXE%
start "" "%BROWSER_EXE%" --remote-debugging-port=9222 --remote-allow-origins=http://127.0.0.1
exit /b 0
