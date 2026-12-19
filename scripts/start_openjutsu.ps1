# Start Openjutsu the official way: Comfy 8188 (custom nodes on), proxy 8189, app 3000.
# Noise Studio Comfy stays on 8190 with custom nodes off for Wan original videos.
$ErrorActionPreference = "Stop"
$Openjutsu = Join-Path $env:USERPROFILE "Documents\openjutsu"
$Noise = Join-Path $env:USERPROFILE "Documents\ChatGPT\Pranav\ai_music_studio"
$env:NODE_TLS_REJECT_UNAUTHORIZED = "0"  # local antivirus HTTPS inspection
$env:NEXT_TELEMETRY_DISABLED = "1"
$env:COMFYUI_URL = "http://127.0.0.1:8188"
$env:npm_config_strict_ssl = "false"

Set-Location $Openjutsu
New-Item -ItemType Directory -Force -Path logs | Out-Null
@"
COMFY_BASE_URL=http://127.0.0.1:8189
COMFY_API_KEY=
COMFYUI_URL=http://127.0.0.1:8188
OPENJUTSU_PASSWORD=
"@ | Set-Content .env.local -Encoding ascii

function Up([string]$Url) {
  try { Invoke-WebRequest $Url -UseBasicParsing -TimeoutSec 3 | Out-Null; return $true } catch { return $false }
}

if (-not (Up "http://127.0.0.1:8188/system_stats")) {
  Write-Host "Starting Openjutsu ComfyUI on 8188 with custom nodes..."
  Start-Process -FilePath (Join-Path $Noise "python313\python.exe") `
    -ArgumentList "-u",(Join-Path $Noise "launch_openjutsu_comfy.py") `
    -WorkingDirectory $Noise -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $Openjutsu "logs\comfy8188.out.log") `
    -RedirectStandardError (Join-Path $Openjutsu "logs\comfy8188.err.log")
  do { Start-Sleep 2 } until (Up "http://127.0.0.1:8188/system_stats")
}

if (-not (Test-Path ".venv-proxy\Scripts\comfy-api-proxy.exe")) {
  Write-Host "Installing comfy-api-proxy..."
  py -3 -m venv .venv-proxy
  & .\.venv-proxy\Scripts\python.exe -m pip install -q comfy-api-proxy==0.1.6
  & .\.venv-proxy\Scripts\python.exe patch_proxy.py
}

if (-not (Test-Path "node_modules\next\package.json")) {
  Write-Host "Installing the app..."
  & "C:\Program Files\nodejs\npm.cmd" install --no-fund --no-audit --strict-ssl false
}

Write-Host "Building the app..."
& "C:\Program Files\nodejs\npm.cmd" run build

Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "comfy-api-proxy" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Process -FilePath ".\.venv-proxy\Scripts\comfy-api-proxy.exe" -ArgumentList "run","--max-upload-mb","500" -WindowStyle Normal

Start-Process -FilePath "C:\Program Files\nodejs\npm.cmd" -ArgumentList "start" -WorkingDirectory $Openjutsu -WindowStyle Normal

do { Start-Sleep 2 } until (Up "http://127.0.0.1:3000/")
Start-Process "http://127.0.0.1:3000"
Write-Host "Openjutsu is running at http://127.0.0.1:3000"
Write-Host "ComfyUI (custom nodes) http://127.0.0.1:8188  |  proxy http://127.0.0.1:8189"
