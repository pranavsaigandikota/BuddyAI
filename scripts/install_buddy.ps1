# One-click Windows installer for Buddy AI.
# Prompts which optional features to install so unused heavy dependencies are skipped.
param(
    [string]$Features = ""
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Step($msg) {
    Write-Host "`n==> $msg" -ForegroundColor Cyan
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
        winget install --id Ollama.Ollama -e --accept-source-agreements --accept-package-agreements
    } else {
        $setup = "$env:TEMP\OllamaSetup.exe"
        Invoke-WebRequest -Uri "https://ollama.com/download/OllamaSetup.exe" -OutFile $setup
        Start-Process -FilePath $setup -ArgumentList "/VERYSILENT", "/NORESTART" -Wait
    }
    Refresh-Path
}
Write-Host "Ollama ready."

# 2. Configure Ollama flags for lower VRAM and consistent context
Step "Configuring Ollama..."
$flags = @{
    OLLAMA_FLASH_ATTENTION = "1"
    OLLAMA_KV_CACHE_TYPE   = "q8_0"
    OLLAMA_KEEP_ALIVE      = "-1"
    OLLAMA_CONTEXT_LENGTH  = "12288"
}
foreach ($k in $flags.Keys) {
    [Environment]::SetEnvironmentVariable($k, $flags[$k], "User")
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
    Start-Sleep 4
}

# 3. Install uv if missing
Step "Checking Python environment manager (uv)..."
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv..."
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    Refresh-Path
}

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

New-Item -ItemType Directory -Path "$Root\data" -Force | Out-Null
($selected | ConvertTo-Json) | Set-Content "$Root\data\features.json" -Encoding UTF8
Write-Host ("Enabled modules: " + (($selected.GetEnumerator() | Where-Object { $_.Value } | ForEach-Object { $_.Key }) -join ", ")) -ForegroundColor Green

# 5. Create Python 3.11 venv and install only selected dependencies
Step "Setting up Python 3.11 and selected dependencies..."
if (-not (Test-Path "$Root\.venv\Scripts\python.exe")) {
    uv venv "$Root\.venv" --python 3.11
}
$req = "$env:TEMP\buddy-selected-requirements.txt"
$pkgs = New-Object System.Collections.Generic.List[string]
foreach ($line in (Get-Content "$Root\requirements-core.txt")) {
    if ($line -and -not $line.StartsWith("#")) { $pkgs.Add($line) }
}
$pkgs.Add("pywin32>=308")
$pkgs.Add("comtypes>=1.4")
if ($selected["voice"]) {
    foreach ($p in @("faster-whisper>=1.1.1","silero-vad>=5.1.2","openwakeword>=0.6.0","resemblyzer>=0.1.4","setuptools>=69,<71","onnxruntime>=1.20","sounddevice>=0.5","soundfile>=0.12","piper-tts>=1.9")) { $pkgs.Add($p) }
    if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
        $pkgs.Add("f5-tts>=1.1.0")
    }
}
if ($selected["study"])   { $pkgs.Add("pypdf>=5.0"); $pkgs.Add("python-docx>=1.1") }
if ($selected["browser"]) { $pkgs.Add("playwright>=1.50"); $pkgs.Add("pyautogui>=0.9.54"); $pkgs.Add("uiautomation>=2.0.29") }
if ($selected["phone"])   { $pkgs.Add("fastapi>=0.115"); $pkgs.Add("uvicorn[standard]>=0.30"); $pkgs.Add("python-multipart>=0.0.9") }
if ($selected["media"])   { $pkgs.Add("yt-dlp>=2025.1.15"); $pkgs.Add("opencv-contrib-python>=4.10,<5"); $pkgs.Add("mediapipe>=0.10") }
($pkgs | Select-Object -Unique) | Set-Content $req -Encoding UTF8
uv pip install -r $req --python "$Root\.venv\Scripts\python.exe" --system-certs --index-strategy unsafe-best-match

# 5. Pull tiny embedding model for local memory (274 MB)
Step "Installing local memory embeddings (nomic-embed-text)..."
ollama pull nomic-embed-text

# 6. Create Desktop and Start Menu shortcuts
Step "Creating Desktop and Start Menu shortcuts..."
$wsh = New-Object -ComObject WScript.Shell
$icon = "$Root\assets\buddy.ico"
$targets = @(
    "$env:USERPROFILE\Desktop\Buddy.lnk",
    "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Buddy.lnk"
)
foreach ($lnkPath in $targets) {
    $sc = $wsh.CreateShortcut($lnkPath)
    $sc.TargetPath = "$Root\.venv\Scripts\pythonw.exe"
    $sc.Arguments = "`"$Root\main.py`" --workspace"
    $sc.WorkingDirectory = $Root
    if (Test-Path $icon) { $sc.IconLocation = $icon }
    $sc.Description = "Buddy AI — Local Desktop Copilot"
    $sc.Save()
}

# 7. Launch Buddy (first-run popup will detect GPU/VRAM and install the best chat model)
Step "Launching Buddy..."
Start-Process "$env:USERPROFILE\Desktop\Buddy.lnk"
Write-Host "`nDone! Buddy is starting. Pick your recommended model in the popup and click OK." -ForegroundColor Green
