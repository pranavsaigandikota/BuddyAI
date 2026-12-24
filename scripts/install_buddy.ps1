# One-click Windows installer for Buddy AI.
# Prompts which optional features to install so unused heavy dependencies are skipped.
param(
    [string]$Features = "",
    [switch]$NonInteractive,
    [switch]$SkipModelDownload,
    [switch]$NoShortcuts,
    [switch]$NoLaunch,
    [switch]$NoPersistentSettings,
    [string]$ShortcutDirectory = ""
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

# The setup window closes by itself, so a failure must leave a log and say what to do.
$SetupLog = Join-Path $Root "logs\setup.log"
$SetupDone = Join-Path $Root ".venv\setup-complete"
try {
    New-Item -ItemType Directory -Path (Split-Path -Parent $SetupLog) -Force | Out-Null
    Start-Transcript -LiteralPath $SetupLog -Force | Out-Null
} catch {}
trap {
    Write-Host "`nSetup failed: $_" -ForegroundColor Red
    try { Stop-Transcript | Out-Null } catch {}
    if ($NonInteractive -and -not $NoLaunch) {
        $text = "Buddy setup did not finish.`n`n$_`n`nCheck your internet connection, then open Buddy AI to try again. Details: $SetupLog"
        try { (New-Object -ComObject WScript.Shell).Popup($text, 120, "Buddy AI Setup", 48) | Out-Null } catch {}
    }
    break      # passes the error on, so the exit code is not 0
}
if (Test-Path -LiteralPath $SetupDone) { Remove-Item -LiteralPath $SetupDone -Force }

function Step($msg) {
    Write-Host "`n==> $msg" -ForegroundColor Cyan
}

function Assert-NativeSuccess($name) {
    if ($LASTEXITCODE -ne 0) { throw "$name failed (exit code $LASTEXITCODE). Setup stopped." }
}

function Refresh-Path {
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machine;$user;$env:LOCALAPPDATA\Programs\Ollama;$env:USERPROFILE\.local\bin"
}

Refresh-Path

# 1. Install Ollama if missing
Step "Checking Ollama..."
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    Write-Host "Ollama not found. Installing..."
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        & winget install --id Ollama.Ollama -e --accept-source-agreements --accept-package-agreements
        Assert-NativeSuccess "Ollama installation"
    } else {
        $setup = "$env:TEMP\OllamaSetup.exe"
        Invoke-WebRequest -Uri "https://ollama.com/download/OllamaSetup.exe" -OutFile $setup
        # Not -Wait: that also waits for the Ollama app, which the installer starts and which never ends.
        $installer = Start-Process -FilePath $setup -ArgumentList "/VERYSILENT", "/NORESTART" -PassThru
        $null = $installer.Handle       # without this, ExitCode stays empty
        $installer.WaitForExit()
        if ($installer.ExitCode -ne 0) { throw "Ollama installation failed (exit code $($installer.ExitCode))." }
    }
    Refresh-Path
}
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    throw "Ollama was not found after installation. Restart Windows and run setup again."
}
$ollamaVerText = (& ollama --version 2>&1 | Out-String)
Write-Host "Ollama installed: $($ollamaVerText.Trim())"
if ($ollamaVerText -match '(\d+)\.(\d+)(?:\.(\d+))?') {
    $oMajor = [int]$Matches[1]
    $oMinor = [int]$Matches[2]
    if ($oMajor -eq 0 -and $oMinor -lt 5) {
        Write-Host "Ollama $oMajor.$oMinor is older than 0.5.0. Attempting upgrade for full structured-output and VRAM support..." -ForegroundColor Yellow
        try {
            if (Get-Command winget -ErrorAction SilentlyContinue) {
                & winget upgrade --id Ollama.Ollama -e --accept-source-agreements --accept-package-agreements
            } elseif (-not $SkipModelDownload) {
                $setup = "$env:TEMP\OllamaSetup.exe"
                Invoke-WebRequest -Uri "https://ollama.com/download/OllamaSetup.exe" -OutFile $setup
                (Start-Process -FilePath $setup -ArgumentList "/VERYSILENT", "/NORESTART" -PassThru).WaitForExit()
            }
            Refresh-Path
        } catch {
            Write-Host "Could not auto-upgrade Ollama (Buddy will still run using compatibility mode)." -ForegroundColor Yellow
        }
    }
}

# 2. Configure Ollama flags for lower VRAM and hardware-appropriate context
Step "Configuring Ollama..."
$ctxLen = "4096"
$keepAlive = "5m"   # without a large GPU, a model that never unloads holds RAM other programs need
try {
    if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
        $vramRaw = (& nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits 2>$null | Select-Object -First 1)
        $vramMiB = 0
        if ([double]::TryParse(($vramRaw -as [string]).Trim(), [ref]$vramMiB)) {
            if ($vramMiB -ge 12288) { $keepAlive = "-1" }
            elseif ($vramMiB -ge 6144) { $keepAlive = "30m" }
            elseif ($vramMiB -ge 2048) { $keepAlive = "15m" }
            if ($vramMiB -ge 15360) { $ctxLen = "12288" }
            elseif ($vramMiB -ge 6144) { $ctxLen = "8192" }
            elseif ($vramMiB -ge 2048) { $ctxLen = "4096" }
            else { $ctxLen = "2048" }
        }
    } else {
        $ctxLen = "2048"
    }
} catch {}
$ramGB = 0
try { $ramGB = (Get-CimInstance Win32_ComputerSystem -ErrorAction Stop).TotalPhysicalMemory / 1GB } catch {}
# Buddy's instructions and tools need about 1,430 tokens, so 2048 is only for PCs with very little memory.
if ($ctxLen -eq "2048" -and $ramGB -ge 7) { $ctxLen = "4096" }
$flags = @{
    OLLAMA_FLASH_ATTENTION = "1"
    OLLAMA_KV_CACHE_TYPE   = "q8_0"
    OLLAMA_KEEP_ALIVE      = $keepAlive
    OLLAMA_CONTEXT_LENGTH  = $ctxLen
}
# Ollama's engine otherwise keeps up to 8 GB of old prompts in memory. Use 1/16 of this PC's memory unless it was already set.
if (-not $env:LLAMA_ARG_CACHE_RAM -and $ramGB -gt 0) {
    $flags["LLAMA_ARG_CACHE_RAM"] = [string][int][Math]::Min(8192, [Math]::Max(256, $ramGB * 64))
}
$defaultOllamaModels = Join-Path $env:USERPROFILE ".ollama\models"
$hasExistingOllamaModels = (Test-Path $defaultOllamaModels) -and ((Get-ChildItem $defaultOllamaModels -ErrorAction SilentlyContinue | Measure-Object).Count -gt 0)
if (-not $env:OLLAMA_MODELS -and -not $hasExistingOllamaModels) {
    $managedModels = Join-Path $env:LOCALAPPDATA "BuddyAI\models"
    New-Item -ItemType Directory -Path $managedModels -Force | Out-Null
    $flags["OLLAMA_MODELS"] = $managedModels
}
# Remember what these settings were, so uninstalling can put them back. A repeated setup keeps the first record.
$stateFile = Join-Path $Root "data\install-state.json"
if (-not $NoPersistentSettings) {
    $previous = @{}; $applied = @{}
    if (Test-Path -LiteralPath $stateFile) {
        try {
            $old = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json
            foreach ($p in $old.previous.PSObject.Properties) { $previous[$p.Name] = $p.Value }
            foreach ($p in $old.applied.PSObject.Properties) { $applied[$p.Name] = $p.Value }
        } catch { $previous = @{}; $applied = @{} }
    }
    # A value the user or another program chose stays. Other apps share this Ollama.
    foreach ($k in @($flags.Keys)) {
        $current = [Environment]::GetEnvironmentVariable($k, "User")
        if ($current -and $current -ne $flags[$k] -and $current -ne $applied[$k]) {
            Write-Host "Keeping your own $k = $current" -ForegroundColor Gray
            $flags.Remove($k); $previous.Remove($k); $applied.Remove($k)
            Set-Item -Path "env:$k" -Value $current
        }
    }
    foreach ($k in $flags.Keys) {
        if (-not $previous.ContainsKey($k)) { $previous[$k] = [Environment]::GetEnvironmentVariable($k, "User") }
        $applied[$k] = $flags[$k]
    }
    New-Item -ItemType Directory -Path (Split-Path -Parent $stateFile) -Force | Out-Null
    @{ previous = $previous; applied = $applied } | ConvertTo-Json | Set-Content -LiteralPath $stateFile -Encoding UTF8
}
foreach ($k in $flags.Keys) {
    if (-not $NoPersistentSettings) { [Environment]::SetEnvironmentVariable($k, $flags[$k], "User") }
    Set-Item -Path "env:$k" -Value $flags[$k]
}

# Start Ollama if not already responding
$ollamaUp = $false
try {
    Invoke-WebRequest -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 2 -UseBasicParsing | Out-Null
    $ollamaUp = $true
} catch {}
if (-not $ollamaUp) {
    $appExe = "$env:LOCALAPPDATA\Programs\Ollama\ollama app.exe"
    if (Test-Path $appExe) {
        Start-Process $appExe
    } else {
        Start-Process ollama -ArgumentList "serve" -WindowStyle Hidden
    }
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        Start-Sleep 1
        try {
            Invoke-WebRequest -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 2 -UseBasicParsing | Out-Null
            $ollamaUp = $true
            break
        } catch {}
    }
    if (-not $ollamaUp) { throw "Ollama did not start. Open Ollama and run setup again." }
}

# 3. Install uv if missing
Step "Checking Python environment manager (uv)..."
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv..."
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    Refresh-Path
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { throw "uv was not found after installation. Restart setup and try again." }

# 4. Ask which optional features to install (keeps install small & fast)
Step "Choose BuddyAI features..."
$allKeys = @("voice", "coding", "study", "browser", "phone", "media")
$selected = @{}
foreach ($k in $allKeys) { $selected[$k] = $false }

if ($Features -eq "all") {
    foreach ($k in $allKeys) { $selected[$k] = $true }
} elseif ($Features -ne "") {
    foreach ($part in ($Features -split ",")) {
        $p = $part.Trim().ToLower()
        if ($selected.ContainsKey($p)) { $selected[$p] = $true }
    }
} elseif ($NonInteractive) {
    $selected["voice"] = $true
    $selected["coding"] = $true
    Write-Host "Non-interactive setup: enabling default modules (voice, coding)." -ForegroundColor Gray
} else {
    Write-Host "Core chat, memory, and screen context are always installed." -ForegroundColor Gray
    Write-Host "Optional modules (comma-separated numbers, 'all', or Enter for default [1,2]):"
    Write-Host "  [1] Voice & Wake Word (Whisper STT + Piper TTS)"
    Write-Host "  [2] Coding & Web Builder (File/Shell tools + Anti-Slop Web/Backend)"
    Write-Host "  [3] Study Mode (PDF / Word reader)"
    Write-Host "  [4] Browser & Desktop Agents (Playwright + UI Automation)"
    Write-Host "  [5] Phone Control & Remote Access (FastAPI + Tailscale)"
    Write-Host "  [6] Video & Media Studio (YouTube + OpenCV/MediaPipe)"
    $pick = Read-Host "Select modules [1,2]"
    if ([string]::IsNullOrWhiteSpace($pick)) { $pick = "1,2" }
    if ($pick.Trim().ToLower() -eq "all") {
        foreach ($k in $allKeys) { $selected[$k] = $true }
    } else {
        $map = @{ "1"="voice"; "2"="coding"; "3"="study"; "4"="browser"; "5"="phone"; "6"="media" }
        foreach ($tok in ($pick -split ",")) {
            $t = $tok.Trim().ToLower()
            if ($map.ContainsKey($t)) { $selected[$map[$t]] = $true }
            elseif ($selected.ContainsKey($t)) { $selected[$t] = $true }
        }
    }
}

# An open Buddy would keep running the old version after an update, and lock files that need replacing.
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf("$Root\main.py", [System.StringComparison]::OrdinalIgnoreCase) -ge 0 } |
    ForEach-Object { Write-Host "Closing Buddy so it can be updated..."; Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

# 5. Create Python 3.11 venv and install only selected dependencies
Step "Setting up Python 3.11 and selected dependencies..."
if (-not (Test-Path "$Root\.venv\Scripts\python.exe")) {
    & uv venv "$Root\.venv" --python 3.11
    Assert-NativeSuccess "Python environment creation"
}
& "$Root\.venv\Scripts\python.exe" -c "import sys; sys.exit(0 if sys.version_info[:2] == (3, 11) else 1)"
Assert-NativeSuccess "Python 3.11 verification"
$req = Join-Path $env:TEMP ("buddy-requirements-" + [guid]::NewGuid().ToString("N") + ".txt")
$pkgs = New-Object System.Collections.Generic.List[string]
foreach ($line in (Get-Content "$Root\requirements-core.txt")) {
    if ($line -and -not $line.StartsWith("#")) { $pkgs.Add($line) }
}
$pkgs.Add("pywin32>=308")
$pkgs.Add("comtypes>=1.4")
if ($selected["voice"]) {
    foreach ($p in @("faster-whisper>=1.1.1","silero-vad>=5.1.2","openwakeword>=0.6.0","webrtcvad-wheels>=2.0.14", "librosa>=0.9.1","setuptools>=69,<71","onnxruntime>=1.20","sounddevice>=0.5","soundfile>=0.12","piper-tts>=1.9")) { $pkgs.Add($p) }
    # The cloned voice (F5-TTS) needs a CUDA build of PyTorch, several GB. It is optional: see TECHNICAL.md.
}
if ($selected["study"])   { $pkgs.Add("pypdf>=5.0"); $pkgs.Add("python-docx>=1.1") }
if ($selected["browser"]) { $pkgs.Add("playwright>=1.50"); $pkgs.Add("pyautogui>=0.9.54"); $pkgs.Add("uiautomation>=2.0.29") }
if ($selected["phone"])   { $pkgs.Add("fastapi>=0.115"); $pkgs.Add("uvicorn[standard]>=0.30"); $pkgs.Add("python-multipart>=0.0.9") }
if ($selected["media"])   { $pkgs.Add("yt-dlp>=2025.1.15"); $pkgs.Add("opencv-contrib-python>=4.10,<5"); $pkgs.Add("mediapipe>=0.10") }
($pkgs | Select-Object -Unique) | Set-Content $req -Encoding ASCII
& uv pip install -r $req --python "$Root\.venv\Scripts\python.exe" --system-certs --index-strategy unsafe-best-match
Assert-NativeSuccess "Dependency installation"
Remove-Item -LiteralPath $req -Force
if ($selected["voice"]) {
    # Resemblyzer depends on the source-only webrtcvad distribution on Windows.
    # Install its compatible prebuilt wheel above, then install Resemblyzer without
    # resolving that source-only dependency a second time.
    & uv pip install "resemblyzer>=0.1.4" --no-deps --python "$Root\.venv\Scripts\python.exe" --system-certs
    Assert-NativeSuccess "Voice identification installation"
    & "$Root\.venv\Scripts\python.exe" -c "import resemblyzer, webrtcvad, silero_vad, faster_whisper, piper_tts"
    Assert-NativeSuccess "Voice dependency check"
}
& "$Root\.venv\Scripts\python.exe" -c "import cv2, httpx, imagehash, mss, numpy, psutil, sounddevice, win32gui, PyQt6; import main, brain, workspace_ui"
Assert-NativeSuccess "Buddy startup import check"
New-Item -ItemType Directory -Path "$Root\data" -Force | Out-Null
($selected | ConvertTo-Json) | Set-Content "$Root\data\features.json" -Encoding UTF8
Write-Host ("Enabled modules: " + (($selected.GetEnumerator() | Where-Object { $_.Value } | ForEach-Object { $_.Key }) -join ", ")) -ForegroundColor Green

# 5. Pull tiny embedding model + universal safe default chat model
Step "Installing local memory embeddings (nomic-embed-text) and universal default model (qwen2.5:0.5b)..."
if (-not $SkipModelDownload) {
    & ollama pull nomic-embed-text
    Assert-NativeSuccess "Memory model download"
    & ollama pull qwen2.5:0.5b
    Assert-NativeSuccess "Default chat model download"
}

# 6. Create Desktop and Start Menu shortcuts (prefers branded BuddyAI.exe if present)
Step "Creating Desktop and Start Menu shortcuts..."
if (-not $NoShortcuts) {
$wsh = New-Object -ComObject WScript.Shell
$icon = "$Root\assets\buddy.ico"
$launcherExe = Join-Path $Root "BuddyAI.exe"
$useExe = Test-Path $launcherExe
if ($ShortcutDirectory) {
    New-Item -ItemType Directory -Path $ShortcutDirectory -Force | Out-Null
    $targets = @((Join-Path $ShortcutDirectory "Buddy AI.lnk"))
} else {
    $targets = @(
        (Join-Path ([Environment]::GetFolderPath("DesktopDirectory")) "Buddy AI.lnk"),
        "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Buddy AI.lnk"
    )
}
# BuddySetup.exe already adds a Start menu folder, so a second entry would only be a duplicate.
$inStartMenu = "$env:APPDATA\Microsoft\Windows\Start Menu\Programs"
if (-not $ShortcutDirectory -and (Test-Path -LiteralPath "$inStartMenu\Buddy AI\Buddy AI.lnk")) {
    $targets = @($targets | Where-Object { $_ -ne "$inStartMenu\Buddy AI.lnk" })
}
foreach ($lnkPath in $targets) {
    $sc = $wsh.CreateShortcut($lnkPath)
    if ($useExe) {
        $sc.TargetPath = $launcherExe
        $sc.Arguments = ""
    } else {
        $sc.TargetPath = "$Root\.venv\Scripts\pythonw.exe"
        $sc.Arguments = "`"$Root\main.py`" --workspace"
    }
    $sc.WorkingDirectory = $Root
    if (Test-Path $icon) { $sc.IconLocation = $icon }
    $sc.Description = "Buddy AI - Local Desktop Copilot"
    $sc.Save()
}
}

# The launcher offers to run setup again until this file exists.
Set-Content -LiteralPath $SetupDone -Value "ok" -Encoding ASCII

# 7. Launch Buddy (first-run popup benchmarks PC and recommends the best fast model)
Step "Launching Buddy..."
if (-not $NoLaunch) {
    $launcherExe = Join-Path $Root "BuddyAI.exe"
    if (Test-Path $launcherExe) {
        Start-Process -FilePath $launcherExe -WorkingDirectory $Root
    } else {
        Start-Process -FilePath "$Root\.venv\Scripts\pythonw.exe" -ArgumentList "`"$Root\main.py`"", "--workspace" -WorkingDirectory $Root
    }
    Write-Host "`nDone! Buddy is starting. Review your hardware benchmark and recommended model in the popup." -ForegroundColor Green
} else {
    Write-Host "`nSetup checks completed. Launch was skipped." -ForegroundColor Green
}
try { Stop-Transcript | Out-Null } catch {}
