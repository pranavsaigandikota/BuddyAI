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
# The trailing backslash keeps neighbours such as BuddyAI_legacy or BuddyAI-backup out of this.
$targets = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    ($_.ExecutablePath -and $_.ExecutablePath.StartsWith("$ResolvedRoot\", [System.StringComparison]::OrdinalIgnoreCase)) -or
    ($_.CommandLine -and $_.CommandLine -match [regex]::Escape("$ResolvedRoot\") -and $_.Name -match '^(pythonw?|BuddyAI)\.exe$')
}
foreach ($proc in $targets) {
    if ($proc.ProcessId -ne $PID -and $proc.Name -notmatch '^unins\d+\.exe$') {    # the Windows uninstaller itself runs from here
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    }
}
Start-Sleep -Milliseconds 400

Info "Removing Desktop and Start Menu shortcuts..."
$shortcutPaths = @(
    (Join-Path ([Environment]::GetFolderPath("DesktopDirectory")) "Buddy.lnk"),
    (Join-Path ([Environment]::GetFolderPath("DesktopDirectory")) "Buddy AI.lnk"),
    (Join-Path ([Environment]::GetFolderPath("DesktopDirectory")) "BuddyAI.lnk"),
    "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Buddy.lnk",
    "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Buddy AI.lnk",
    "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Buddy AI"
)
# Remove only shortcuts that start this copy of Buddy. Another install keeps its own.
$wsh = New-Object -ComObject WScript.Shell
foreach ($p in $shortcutPaths) {
    if (-not (Test-Path -LiteralPath $p)) { continue }
    $links = if (Test-Path -LiteralPath $p -PathType Container) { Get-ChildItem -LiteralPath $p -Filter "*.lnk" } else { Get-Item -LiteralPath $p }
    foreach ($link in $links) {
        $sc = $wsh.CreateShortcut($link.FullName)
        if ("$($sc.TargetPath)|$($sc.WorkingDirectory)\|$($sc.Arguments)".IndexOf("$ResolvedRoot\", [System.StringComparison]::OrdinalIgnoreCase) -ge 0) {
            Remove-Item -LiteralPath $link.FullName -Force -ErrorAction SilentlyContinue
        }
    }
    if ((Test-Path -LiteralPath $p -PathType Container) -and -not (Get-ChildItem -LiteralPath $p -Force)) {
        Remove-Item -LiteralPath $p -Force -ErrorAction SilentlyContinue
    }
}

# Put back the Ollama settings setup changed, unless they were changed again since. Runs before data is removed.
$managedModels = Join-Path $env:LOCALAPPDATA "BuddyAI\models"
$stateFile = Join-Path $ResolvedRoot "data\install-state.json"
function Restore-OllamaSettings($modelsKept) {
    if (-not (Test-Path -LiteralPath $stateFile)) { return }
    try { $state = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json } catch { return }
    foreach ($entry in $state.applied.PSObject.Properties) {
        if ($entry.Name -notmatch '^(OLLAMA|LLAMA_ARG)_[A-Z0-9_]+$') { continue }
        # Kept models would vanish from Ollama if it stopped looking in Buddy's folder.
        if ($entry.Name -eq "OLLAMA_MODELS" -and $modelsKept) { continue }
        if ([Environment]::GetEnvironmentVariable($entry.Name, "User") -ne $entry.Value) { continue }
        [Environment]::SetEnvironmentVariable($entry.Name, $state.previous.($entry.Name), "User")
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
# Only the folder Buddy created. OLLAMA_MODELS or .ollama can hold models that other programs use.
$modelsDir = $managedModels
$shouldDeleteModels = $RemoveModels.IsPresent
if (-not $Silent -and -not $shouldDeleteModels -and (Test-Path -LiteralPath $modelsDir)) {
    $ansM = Read-Host "Also delete downloaded Buddy AI models in $modelsDir? [y/N]"
    if ($ansM -match '^(y|yes)$') { $shouldDeleteModels = $true }
}
if ($shouldDeleteModels -and (Test-Path -LiteralPath $modelsDir)) {
    Info "Removing downloaded AI models..."
    Remove-Item -LiteralPath $modelsDir -Recurse -Force -ErrorAction SilentlyContinue
} elseif ($shouldDeleteModels) {
    Info "Your models are in Ollama's shared folder, so they were kept. Remove one with: ollama rm <name>"
}

Restore-OllamaSettings (-not $shouldDeleteModels -and (Test-Path -LiteralPath $managedModels))

if ($shouldDeleteData) {
    $dataDir = Join-Path $ResolvedRoot "data"
    if (Test-Path -LiteralPath $dataDir) {
        Info "Removing saved user data..."
        Remove-Item -LiteralPath $dataDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

if (-not $KeepAppDir -and -not $Silent) {
    Write-Host "`nBuddy AI virtual environment, logs, and shortcuts have been removed." -ForegroundColor Green
    Write-Host "You can now safely delete the folder: $ResolvedRoot" -ForegroundColor Gray
}
exit 0
