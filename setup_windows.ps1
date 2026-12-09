<#
.SYNOPSIS
Automated Windows 11 setup for the Jarvis voice assistant daemon.
.DESCRIPTION
Creates/reuses a Python 3.11+ virtual environment, installs pinned dependencies
(including CUDA 12 runtime DLLs for faster-whisper), verifies NVIDIA GPU/VRAM,
pulls the local Ollama model, downloads the British Piper voice model, and
optionally registers a Windows logon Scheduled Task.
#>

[CmdletBinding()]
param(
    [string]$OllamaModel = "qwen2.5:7b",
    [string]$PiperVoice = "en_GB-alan-medium",
    [switch]$RegisterStartup,
    [switch]$CreateDesktopShortcut,
    [switch]$SkipOllamaPull,
    [switch]$SkipDeps
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectRoot

Write-Host "=== Jarvis Windows 11 Setup ===" -ForegroundColor Cyan

# 1. Locate Python 3.11 - 3.13 (or fallback to python on PATH >= 3.11)
$PythonCmd = $null
foreach ($ver in @("-3.13", "-3.12", "-3.11")) {
    try {
        $probe = & py $ver -c "import sys; print(sys.executable)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $probe) {
            $PythonCmd = $probe.Trim()
            break
        }
    } catch {}
}
if (-not $PythonCmd) {
    $probe = & python -c "import sys; assert sys.version_info >= (3,11); print(sys.executable)" 2>$null
    if ($LASTEXITCODE -eq 0 -and $probe) {
        $PythonCmd = $probe.Trim()
    }
}
if (-not $PythonCmd) {
    throw "Python 3.11+ is required. Please install Python 3.11-3.13 from python.org."
}
Write-Host "[1/6] Using Python: $PythonCmd" -ForegroundColor Green

# 2. Verify NVIDIA GPU & VRAM via nvidia-smi
Write-Host "[2/6] Checking NVIDIA CUDA GPU..." -ForegroundColor Yellow
$nvidiaSmi = Get-Command nvidia-smi -ErrorAction SilentlyContinue
if ($nvidiaSmi) {
    & nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader
} else {
    Write-Warning "nvidia-smi not found on PATH. CUDA acceleration may be unavailable."
}

# 3. Create virtual environment & install dependencies
$VenvDir = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$UvCmd = Get-Command uv -ErrorAction SilentlyContinue

if (-not (Test-Path $VenvPython)) {
    Write-Host "[3/6] Creating virtual environment at $VenvDir..." -ForegroundColor Yellow
    if ($UvCmd) {
        & uv venv $VenvDir --python $PythonCmd
    } else {
        & $PythonCmd -m venv $VenvDir
    }
} else {
    Write-Host "[3/6] Reusing existing virtual environment at $VenvDir" -ForegroundColor Green
}

if (-not $SkipDeps) {
    Write-Host "Installing dependencies from requirements.txt..." -ForegroundColor Yellow
    $env:UV_CONCURRENT_DOWNLOADS = "1"
    $env:UV_HTTP_TIMEOUT = "600"
    if ($UvCmd) {
        & uv pip install --python $VenvPython -r (Join-Path $ProjectRoot "requirements.txt")
    } else {
        & $VenvPython -m pip install --upgrade pip
        & $VenvPython -m pip install -r (Join-Path $ProjectRoot "requirements.txt")
    }
} else {
    Write-Host "Skipping dependency install (-SkipDeps set)." -ForegroundColor DarkGray
}

# Ensure .env exists
$EnvFile = Join-Path $ProjectRoot ".env"
if (-not (Test-Path $EnvFile)) {
    Copy-Item (Join-Path $ProjectRoot ".env.example") $EnvFile
    Write-Host "Created .env from .env.example" -ForegroundColor Green
}

# 4. Verify/start Ollama and pull local model
if (-not $SkipOllamaPull) {
    Write-Host "[4/6] Checking Ollama and pulling $OllamaModel..." -ForegroundColor Yellow
    $ollamaExe = Get-Command ollama -ErrorAction SilentlyContinue
    if (-not $ollamaExe) {
        Write-Warning "Ollama not found. Install from https://ollama.com/download/windows then run: ollama pull $OllamaModel"
    } else {
        try {
            Invoke-RestMethod -Uri "http://localhost:11434/api/tags" -TimeoutSec 2 | Out-Null
        } catch {
            Write-Host "Starting Ollama background server..." -ForegroundColor Yellow
            Start-Process -FilePath $ollamaExe.Source -ArgumentList "serve" -WindowStyle Hidden
            Start-Sleep -Seconds 3
        }
        & $ollamaExe.Source pull $OllamaModel
    }
} else {
    Write-Host "[4/6] Skipping Ollama pull (-SkipOllamaPull set)." -ForegroundColor DarkGray
}

# 5. Download British Piper TTS voice model
Write-Host "[5/6] Ensuring Piper TTS voice '$PiperVoice' is cached..." -ForegroundColor Yellow
$PiperDir = Join-Path $ProjectRoot "models\piper"
New-Item -ItemType Directory -Force -Path $PiperDir | Out-Null
& $VenvPython -c "from pathlib import Path; from piper_tts.download_voices import download_voice; download_voice('$PiperVoice', Path(r'$PiperDir'))"

# 6. Optional Windows startup Scheduled Task + Desktop Shortcut + Hotkey summary
$PythonW = Join-Path $VenvDir "Scripts\pythonw.exe"
$DaemonScript = Join-Path $ProjectRoot "jarvis_daemon.py"

if ($RegisterStartup) {
    Write-Host "[6/6] Registering Windows startup task 'JarvisVoiceDaemon'..." -ForegroundColor Yellow
    $Action = New-ScheduledTaskAction -Execute $PythonW -Argument "`"$DaemonScript`"" -WorkingDirectory $ProjectRoot
    $Trigger = New-ScheduledTaskTrigger -AtLogOn
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 365)
    Register-ScheduledTask -TaskName "JarvisVoiceDaemon" -Action $Action -Trigger $Trigger -Settings $Settings -Description "Jarvis low-latency Windows 11 voice assistant daemon" -Force | Out-Null
    Write-Host "Startup task registered. Global toggle/barge-in hotkey inside daemon: Ctrl+Space." -ForegroundColor Green
} else {
    Write-Host "[6/6] Skipping startup task registration (pass -RegisterStartup to enable)." -ForegroundColor DarkGray
}

if ($CreateDesktopShortcut) {
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    $ShortcutPath = Join-Path $DesktopDir "Jarvis 4K HUD.lnk"
    $WshShell = New-Object -ComObject WScript.Shell
    $Shortcut = $WshShell.CreateShortcut($ShortcutPath)
    $Shortcut.TargetPath = $PythonW
    $Shortcut.Arguments = "`"$DaemonScript`" --open-hud"
    $Shortcut.WorkingDirectory = $ProjectRoot
    $Shortcut.Description = "Launch Jarvis Voice Assistant & 4K 3D Holographic HUD"
    $Shortcut.Save()
    Write-Host "Desktop shortcut created: $ShortcutPath" -ForegroundColor Green
}

Write-Host "`nSetup complete! Run:" -ForegroundColor Cyan
Write-Host "  .\.venv\Scripts\python.exe jarvis_daemon.py --calibrate"
Write-Host "  .\.venv\Scripts\python.exe jarvis_daemon.py"
