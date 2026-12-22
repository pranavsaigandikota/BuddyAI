# Package a clean, shareable Buddy-Windows.zip (no personal data, logs, or .venv).
# If Inno Setup (iscc.exe) is installed, also builds dist\BuddySetup.exe.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Dist = Join-Path $Root "dist"
$Stage = Join-Path $Dist "BuddyAI"
$Zip = Join-Path $Dist "Buddy-Windows.zip"

if (Test-Path $Stage) { Remove-Item $Stage -Recurse -Force }
New-Item -ItemType Directory -Path $Stage -Force | Out-Null

$excludeDirs = @(".venv", ".git", "__pycache__", "data", "logs", "dist", "node_modules", ".pytest_cache")
$excludeFiles = @("*.pyc", "*.pyo", "*.log", ".env")

Get-ChildItem -Path $Root -Force | Where-Object {
    $excludeDirs -notcontains $_.Name
} | ForEach-Object {
    $dest = Join-Path $Stage $_.Name
    if ($_.PSIsContainer) {
        robocopy $_.FullName $dest /E /XD $excludeDirs /XF $excludeFiles /NFL /NDL /NJH /NJS /NC /NS | Out-Null
    } else {
        Copy-Item $_.FullName $dest -Force
    }
}

if (Test-Path $Zip) { Remove-Item $Zip -Force }
Compress-Archive -Path "$Stage\*" -DestinationPath $Zip -CompressionLevel Optimal
Write-Host "Built shareable zip: $Zip" -ForegroundColor Green

$iscc = Get-Command iscc -ErrorAction SilentlyContinue
if (-not $iscc -and (Test-Path "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe")) {
    $iscc = Get-Item "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
}
if ($iscc) {
    & $iscc.FullName (Join-Path $Root "installer\BuddySetup.iss")
    Write-Host "Built native Windows installer in $Dist" -ForegroundColor Green
} else {
    Write-Host "Tip: Install Inno Setup (winget install JRSoftware.InnoSetup) to also build BuddySetup.exe." -ForegroundColor Yellow
}
