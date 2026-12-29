@echo off
setlocal enabledelayedexpansion
title Unleash-Agent Studio — One-Click Windows Setup
color 0B

cd /d "%~dp0"

echo =====================================================================
echo        Unleash-Agent Studio — First-Time Setup (Windows)
echo =====================================================================
echo.

:: 1. Verify Python 3.10+
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [ERROR] Python is not installed or not in PATH.
    echo Install Python 3.10+ from https://www.python.org/downloads/
    echo Make sure to check "Add python.exe to PATH".
    pause
    exit /b 1
)
for /f "tokens=*" %%v in ('python --version') do echo [OK] Found %%v

:: 2. Create venv if missing
if not exist "%~dp0venv\Scripts\python.exe" (
    echo [*] Creating isolated virtual environment in .\venv ...
    python -m venv "%~dp0venv"
    if %errorlevel% neq 0 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
) else (
    echo [OK] Existing virtual environment found.
)

set "VENV_PY=%~dp0venv\Scripts\python.exe"

:: 3. Install Python dependencies
echo [*] Upgrading pip and installing requirements.txt ...
"%VENV_PY%" -m pip install --upgrade pip --quiet
"%VENV_PY%" -m pip install -r "%~dp0requirements.txt"
if %errorlevel% neq 0 (
    echo [ERROR] Dependency installation failed. Check the output above.
    pause
    exit /b 1
)

:: 4. Install Playwright Chromium (for browser_pilot & verification)
echo [*] Installing Playwright Chromium browser ...
"%VENV_PY%" -m playwright install chromium

:: 5. Bootstrap .env from .env.example if missing
if not exist "%~dp0.env" (
    if exist "%~dp0.env.example" (
        copy /Y "%~dp0.env.example" "%~dp0.env" >nul
        echo [OK] Created .env from .env.example
    )
) else (
    echo [OK] .env already exists.
)

:: 6. Check Ollama
where ollama >nul 2>&1
if %errorlevel% neq 0 (
    echo.
    echo [!] Ollama is not installed (needed for offline local models).
    set /p INSTALL_OLLAMA="Install Ollama now via winget? [Y/n]: "
    if /I not "!INSTALL_OLLAMA!"=="n" (
        winget install --id Ollama.Ollama -e --accept-source-agreements --accept-package-agreements
    )
) else (
    echo [OK] Ollama is already installed.
)

:: 7. Optional: VRAM-aware Local Offline Image Generation (ComfyUI Portable)
echo.
echo [*] Checking GPU for optional offline image generation (ComfyUI)...
nvidia-smi --query-gpu=name,memory.total --format=csv,noheader >nul 2>&1
if %errorlevel% neq 0 (
    echo [INFO] No NVIDIA GPU detected. For image generation, use a Gemini or OpenAI API key in Settings (0 GB disk).
) else (
    for /f "tokens=*" %%g in ('nvidia-smi --query-gpu=name,memory.total --format=csv,noheader') do echo [INFO] GPU detected: %%g
    set /p INSTALL_IMG="Install optional local offline image gen (ComfyUI Portable, ~6-13 GB disk)? [y/N]: "
    if /I "!INSTALL_IMG!"=="y" (
        powershell -ExecutionPolicy Bypass -File "%~dp0scripts\setup_local_image_gen.ps1"
    )
)

:: 8. Optional: install Desktop shortcut
echo.
set /p ADD_SHORTCUT="Create Desktop shortcut + right-click menu entry? [Y/n]: "
if /I not "!ADD_SHORTCUT!"=="n" (
    if exist "%~dp0install_windows_shortcut.bat" (
        call "%~dp0install_windows_shortcut.bat"
    )
)

echo.
echo =====================================================================
echo  [DONE] Unleash-Agent Studio is ready!
echo  - Launch anytime with:  start_studio.bat  (or the Desktop icon)
echo  - Optional Cloud AI / Image Gen: paste Gemini or OpenAI key in Settings
echo  - Optional Local Image Gen: run ComfyUI (http://127.0.0.1:8188)
echo    or Automatic1111 (http://127.0.0.1:7860) — auto-detected!
echo =====================================================================
pause
