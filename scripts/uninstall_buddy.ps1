# Clean Windows uninstaller for Buddy AI.
# Stops Buddy processes, removes shortcuts, deletes .venv and temp caches.
param(
    [switch]$Silent,
    [switch]$RemoveUserData,
    [switch]$RemoveModels,
    [switch]$KeepAppDir
)
$ErrorActionPreference = "Continue"
$Root = Split-Path -Parent $PSScriptRoot
$ResolvedRoot = [System.IO.Path]::GetFullPath($Root).TrimEnd('\')

function Info($msg) {
    if (-not $Silent) { Write-Host "==> $msg" -ForegroundColor Cyan }
}

Info "Stopping any running Buddy AI processes..."
$targets = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    ($_.ExecutablePath -and $_.ExecutablePath.StartsWith($ResolvedRoot, [System.StringComparison]::OrdinalIgnoreCase)) -or
    ($_.CommandLine -and $_.CommandLine -match [regex]::Escape($ResolvedRoot) -and $_.Name -match '^(pythonw?|BuddyAI)\.exe$')
}
foreach ($proc in $targets) {
    if ($proc.ProcessId -ne $PID) {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    }
}
Start-Sleep -Milliseconds 400

Info "Removing Desktop and Start Menu shortcuts..."
$shortcutPaths = @(
    (Join-Path ([Environment]::GetFolderPath("DesktopDirectory")) "Buddy.lnk"),
    (Join-Path ([Environment]::GetFolderPath("DesktopDirectory")) "Buddy AI.lnk"),
    "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Buddy.lnk",
    "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Buddy AI.lnk",
    "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Buddy AI"
)
foreach ($p in $shortcutPaths) {
    if (Test-Path -LiteralPath $p) {
        Remove-Item -LiteralPath $p -Recurse -Force -ErrorAction SilentlyContinue
    }
}

Info "Removing Python virtual environment (.venv) and temporary caches..."
$cleanupDirs = @(
    (Join-Path $ResolvedRoot ".venv"),
    (Join-Path $ResolvedRoot "logs"),
    (Join-Path $ResolvedRoot ".pytest_cache"),
    (Join-Path $ResolvedRoot "__pycache__")
)
foreach ($d in $cleanupDirs) {
    if (Test-Path -LiteralPath $d) {
        Remove-Item -LiteralPath $d -Recurse -Force -ErrorAction SilentlyContinue
    }
}
Get-ChildItem -LiteralPath $ResolvedRoot -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue | ForEach-Object {
    Remove-Item -LiteralPath $_.FullName -Recurse -Force -ErrorAction SilentlyContinue
}

$shouldDeleteData = $RemoveUserData.IsPresent
if (-not $Silent -and -not $shouldDeleteData) {
    $dataDir = Join-Path $ResolvedRoot "data"
    if (Test-Path -LiteralPath $dataDir) {
        $ans = Read-Host "Also delete your saved Buddy chats, memories, and settings? [y/N]"
        if ($ans -match '^(y|yes)$') { $shouldDeleteData = $true }
    }
}
if ($shouldDeleteData) {
    $dataDir = Join-Path $ResolvedRoot "data"
    if (Test-Path -LiteralPath $dataDir) {
        Info "Removing saved user data..."
        Remove-Item -LiteralPath $dataDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

$modelsDir = if ($env:OLLAMA_MODELS) { $env:OLLAMA_MODELS } else { Join-Path $env:LOCALAPPDATA "BuddyAI\models" }
$shouldDeleteModels = $RemoveModels.IsPresent
if (-not $Silent -and -not $shouldDeleteModels -and (Test-Path -LiteralPath $modelsDir)) {
    $ansM = Read-Host "Also delete downloaded Buddy AI models in $modelsDir? [y/N]"
    if ($ansM -match '^(y|yes)$') { $shouldDeleteModels = $true }
}
if ($shouldDeleteModels -and (Test-Path -LiteralPath $modelsDir)) {
    Info "Removing downloaded AI models..."
    Remove-Item -LiteralPath $modelsDir -Recurse -Force -ErrorAction SilentlyContinue
}

if (-not $KeepAppDir -and -not $Silent) {
    Write-Host "`nBuddy AI virtual environment, logs, and shortcuts have been removed." -ForegroundColor Green
    Write-Host "You can now safely delete the folder: $ResolvedRoot" -ForegroundColor Gray
}
exit 0
