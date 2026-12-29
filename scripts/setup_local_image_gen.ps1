<#
.SYNOPSIS
  Hardware/VRAM-aware installer for optional offline local image generation
  (ComfyUI Windows Portable + recommended checkpoint).

.DESCRIPTION
  - Never modifies or breaks Unleash's own Python/venv environment.
  - Checks NVIDIA GPU VRAM via `nvidia-smi`:
      * No GPU / < 4 GB VRAM -> warns strongly and recommends Gemini/OpenAI API key instead.
      * 4-11 GB VRAM (e.g. RTX 3050 6 GB) -> recommends `sd15` (DreamShaper 8, ~2 GB).
      * 12 GB+ VRAM -> recommends `sdxl-turbo` (SDXL-Turbo FP16, ~6.9 GB).
  - Downloads official ComfyUI Windows Portable (NVIDIA CUDA) from GitHub Releases
    and extracts it to `-InstallDir` (default: `C:\ComfyUI_windows_portable`).
  - Downloads the chosen checkpoint into `ComfyUI\models\checkpoints\`.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\setup_local_image_gen.ps1
  powershell -ExecutionPolicy Bypass -File scripts\setup_local_image_gen.ps1 -ModelProfile sd15 -InstallDir C:\ComfyUI_windows_portable -NonInteractive
#>

param(
    [ValidateSet("auto", "sd15", "sdxl-turbo")]
    [string]$ModelProfile = "auto",
    [string]$InstallDir = "C:\ComfyUI_windows_portable",
    [switch]$NonInteractive
)

$ErrorActionPreference = "Stop"

Write-Host "=====================================================================" -ForegroundColor Cyan
Write-Host "   Unleash-Agent — Local Offline Image Generation Setup (ComfyUI)" -ForegroundColor Cyan
Write-Host "=====================================================================" -ForegroundColor Cyan
Write-Host ""

# 1. Detect GPU & VRAM
$gpuName = ""
$vramGB = 0.0
try {
    $smi = & nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>$null
    if ($LASTEXITCODE -eq 0 -and $smi) {
        $first = ($smi | Select-Object -First 1).ToString().Trim()
        $parts = $first -split ","
        $gpuName = $parts[0].Trim()
        if ($parts.Length -ge 2 -and $parts[1] -match "(\d+)") {
            $vramGB = [math]::Round([double]$matches[1] / 1024.0, 1)
        }
    }
} catch {}

if (-not $gpuName) {
    Write-Host "[WARNING] No NVIDIA GPU detected (nvidia-smi unavailable)." -ForegroundColor Yellow
    Write-Host "          Local diffusion on CPU is VERY slow (minutes per image)." -ForegroundColor Yellow
    Write-Host "          Recommended: add a Gemini or OpenAI API key in Unleash Settings instead (0 GB disk, ~2-5s/image)." -ForegroundColor Green
    if (-not $NonInteractive) {
        $cont = Read-Host "Continue installing ComfyUI anyway? [y/N]"
        if ($cont -notmatch "^[Yy]") { exit 0 }
    } else {
        Write-Host "[ABORT] Skipping local GPU install in -NonInteractive mode (no NVIDIA GPU)." -ForegroundColor Yellow
        exit 0
    }
    $recommended = "sd15"
} elseif ($vramGB -lt 4.0) {
    Write-Host "[WARNING] Detected $gpuName with only ${vramGB} GB VRAM." -ForegroundColor Yellow
    Write-Host "          Local image generation may OOM or be slow on <4 GB VRAM." -ForegroundColor Yellow
    Write-Host "          Recommended: add a Gemini or OpenAI API key in Unleash Settings instead." -ForegroundColor Green
    if (-not $NonInteractive) {
        $cont = Read-Host "Continue with lightweight SD 1.5 (DreamShaper 8, ~2 GB) anyway? [y/N]"
        if ($cont -notmatch "^[Yy]") { exit 0 }
    }
    $recommended = "sd15"
} elseif ($vramGB -lt 12.0) {
    Write-Host "[OK] Detected $gpuName (${vramGB} GB VRAM)." -ForegroundColor Green
    Write-Host "     Recommended profile: sd15 (DreamShaper 8, ~2.0 GB) — fast & safe alongside Ollama." -ForegroundColor Green
    $recommended = "sd15"
} else {
    Write-Host "[OK] Detected $gpuName (${vramGB} GB VRAM)." -ForegroundColor Green
    Write-Host "     Recommended profile: sdxl-turbo (SDXL-Turbo FP16, ~6.9 GB) — sharp 1-4 step renders." -ForegroundColor Green
    $recommended = "sdxl-turbo"
}

if ($ModelProfile -eq "auto") {
    $ModelProfile = $recommended
}

if (-not $NonInteractive) {
    Write-Host ""
    Write-Host "Select checkpoint model:"
    Write-Host "  1) sd15       — DreamShaper 8 (~2.0 GB, best for 4-11 GB VRAM) [default if recommended]"
    Write-Host "  2) sdxl-turbo — SDXL-Turbo FP16 (~6.9 GB, best for 12 GB+ VRAM)"
    $choice = Read-Host "Choice [1/2, Enter=$ModelProfile]"
    if ($choice -eq "1") { $ModelProfile = "sd15" }
    elseif ($choice -eq "2") { $ModelProfile = "sdxl-turbo" }
}

if ($ModelProfile -eq "sdxl-turbo") {
    $ckptFile = "sd_xl_turbo_1.0_fp16.safetensors"
    $ckptUrl  = "https://huggingface.co/stabilityai/sdxl-turbo/resolve/main/sd_xl_turbo_1.0_fp16.safetensors"
} else {
    $ckptFile = "DreamShaper_8_pruned.safetensors"
    $ckptUrl  = "https://huggingface.co/Lykon/DreamShaper/resolve/main/DreamShaper_8_pruned.safetensors"
}

Write-Host "[*] Selected checkpoint: $ckptFile ($ModelProfile)" -ForegroundColor Cyan

# 2. Check free disk space (>= 12 GB recommended)
$driveLetter = (Split-Path -Qualifier $InstallDir).TrimEnd(":")
if ($driveLetter) {
    $drive = Get-PSDrive -Name $driveLetter -ErrorAction SilentlyContinue
    if ($drive) {
        $freeGB = [math]::Round($drive.Free / 1GB, 1)
        Write-Host "[*] Free space on ${driveLetter}: ${freeGB} GB"
        if ($freeGB -lt 10.0) {
            Write-Host "[WARNING] Less than 10 GB free on ${driveLetter}:. Install may run out of space." -ForegroundColor Yellow
        }
    }
}

# 3. Download & extract ComfyUI Portable if not already present
$comfyRoot = $InstallDir
$ckptDir = Join-Path $comfyRoot "ComfyUI\models\checkpoints"
if (-not (Test-Path (Join-Path $comfyRoot "ComfyUI\main.py"))) {
    Write-Host "[*] Fetching latest ComfyUI Windows Portable release URL from GitHub..." -ForegroundColor Cyan
    $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/Comfy-Org/ComfyUI/releases/latest" -Headers @{"User-Agent"="UnleashSetup"} -TimeoutSec 20
    $asset = $rel.assets | Where-Object { $_.name -eq "ComfyUI_windows_portable_nvidia_cu126.7z" } | Select-Object -First 1
    if (-not $asset) {
        $asset = $rel.assets | Where-Object { $_.name -eq "ComfyUI_windows_portable_nvidia.7z" } | Select-Object -First 1
    }
    if (-not $asset) {
        throw "Could not find an NVIDIA Windows portable archive in ComfyUI release $($rel.tag_name)."
    }

    $parentDir = Split-Path -Parent $comfyRoot
    if ($parentDir -and -not (Test-Path $parentDir)) {
        New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
    }
    $archivePath = Join-Path $env:TEMP $asset.name
    Write-Host "[*] Downloading $($asset.name) ($([math]::Round($asset.size/1MB,1)) MB)..." -ForegroundColor Cyan
    & curl.exe -L --fail --progress-bar -o $archivePath $asset.browser_download_url
    if ($LASTEXITCODE -ne 0) {
        throw "Download failed for $($asset.browser_download_url)"
    }

    Write-Host "[*] Extracting archive to $parentDir (this can take 1-2 minutes)..." -ForegroundColor Cyan
    $extracted = $false
    # Try built-in Windows bsdtar first (supports .7z on modern Windows 11)
    & tar.exe -xf $archivePath -C $parentDir
    if ($LASTEXITCODE -eq 0 -and (Test-Path (Join-Path $comfyRoot "ComfyUI\main.py"))) {
        $extracted = $true
    }
    if (-not $extracted) {
        $sevenZ = Get-Command 7z, 7za -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
        if (-not $sevenZ -and (Test-Path "C:\Program Files\7-Zip\7z.exe")) {
            $sevenZ = "C:\Program Files\7-Zip\7z.exe"
        }
        if (-not $sevenZ) {
            $sevenZ = Join-Path $env:TEMP "7zr.exe"
            Write-Host "[*] Downloading standalone 7zr.exe extractor..." -ForegroundColor Cyan
            & curl.exe -L --fail -o $sevenZ "https://www.7-zip.org/a/7zr.exe"
        }
        & $sevenZ x $archivePath "-o$parentDir" -y | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "Extraction failed for $archivePath"
        }
    }
    Remove-Item -Path $archivePath -Force -ErrorAction SilentlyContinue
    Write-Host "[OK] ComfyUI Portable installed at $comfyRoot" -ForegroundColor Green
} else {
    Write-Host "[OK] ComfyUI Portable already present at $comfyRoot" -ForegroundColor Green
}

# 4. Download checkpoint model if missing
New-Item -ItemType Directory -Path $ckptDir -Force | Out-Null
$ckptPath = Join-Path $ckptDir $ckptFile
if (-not (Test-Path $ckptPath) -or (Get-Item $ckptPath).Length -lt 100MB) {
    Write-Host "[*] Downloading checkpoint $ckptFile..." -ForegroundColor Cyan
    & curl.exe -L --fail --progress-bar -o $ckptPath $ckptUrl
    if ($LASTEXITCODE -ne 0) {
        Remove-Item -Path $ckptPath -Force -ErrorAction SilentlyContinue
        throw "Checkpoint download failed: $ckptUrl"
    }
    Write-Host "[OK] Checkpoint saved: $ckptPath ($([math]::Round((Get-Item $ckptPath).Length/1GB,2)) GB)" -ForegroundColor Green
} else {
    Write-Host "[OK] Checkpoint already exists: $ckptPath" -ForegroundColor Green
}

Write-Host ""
Write-Host "=====================================================================" -ForegroundColor Green
Write-Host " [DONE] Local image generation is installed!" -ForegroundColor Green
Write-Host "  - Start ComfyUI:  $comfyRoot\run_nvidia_gpu.bat" -ForegroundColor White
Write-Host "  - Endpoint:       http://127.0.0.1:8188 (auto-detected by Unleash)" -ForegroundColor White
Write-Host "  - Low-VRAM tip:   On 6 GB GPUs, close heavy apps if running alongside Ollama." -ForegroundColor Gray
Write-Host "=====================================================================" -ForegroundColor Green
