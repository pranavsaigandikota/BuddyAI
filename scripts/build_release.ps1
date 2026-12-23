# Package a clean, shareable Buddy AI release:
#   - Compiles branded GUI launcher dist\BuddyAI\BuddyAI.exe (with assets\buddy.ico logo)
#   - Stages clean files into dist\BuddyAI (no personal data, logs, or .venv)
#   - Builds dist\Buddy-Windows.zip
#   - If Inno Setup (ISCC.exe) is installed, builds dist\BuddySetup.exe with clean uninstaller
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Dist = Join-Path $Root "dist"
$Stage = Join-Path $Dist "BuddyAI"
$Zip = Join-Path $Dist "Buddy-Windows.zip"
$Icon = Join-Path $Root "assets\buddy.ico"
$LauncherSrc = Join-Path $Root "installer\BuddyLauncher.cs"

if (Test-Path $Stage) { Remove-Item $Stage -Recurse -Force }
New-Item -ItemType Directory -Path $Stage -Force | Out-Null

# Stage only tracked project files. A broad directory copy can accidentally
# publish ignored voice recordings, browser profiles, secrets, or local data.
$trackedFiles = & git -C $Root ls-files
if ($LASTEXITCODE -ne 0 -or -not $trackedFiles) { throw "Build requires a Git checkout with tracked files." }
foreach ($relative in $trackedFiles) {
    $source = Join-Path $Root $relative
    if (-not (Test-Path -LiteralPath $source -PathType Leaf)) { throw "Tracked file missing: $relative" }
    $dest = Join-Path $Stage $relative
    New-Item -ItemType Directory -Path (Split-Path -Parent $dest) -Force | Out-Null
    Copy-Item -LiteralPath $source -Destination $dest -Force
}

# 3. Compile branded BuddyAI.exe launcher with embedded logo using built-in .NET csc.exe
$csc = Get-ChildItem "C:\Windows\Microsoft.NET\Framework64" -Filter "csc.exe" -Recurse -ErrorAction SilentlyContinue |
    Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
if ($csc -and (Test-Path $LauncherSrc)) {
    $exeOut = Join-Path $Stage "BuddyAI.exe"
    $cscArgs = @("/nologo", "/target:winexe", "/optimize+", "/out:$exeOut", "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll")
    if (Test-Path $Icon) { $cscArgs += "/win32icon:$Icon" }
    $cscArgs += $LauncherSrc
    & $csc @cscArgs
    if ($LASTEXITCODE -ne 0) { throw "Failed to compile BuddyAI.exe (exit code $LASTEXITCODE)" }
    Write-Host "Built branded launcher: $exeOut" -ForegroundColor Green
} else {
    Write-Host "Warning: csc.exe not found; skipping BuddyAI.exe compilation." -ForegroundColor Yellow
}

# 4. Build shareable zip
if (Test-Path $Zip) { Remove-Item $Zip -Force }
Compress-Archive -Path "$Stage\*" -DestinationPath $Zip -CompressionLevel Optimal
Write-Host "Built shareable zip: $Zip" -ForegroundColor Green

# 5. Build native Windows installer (BuddySetup.exe) if Inno Setup is installed
$iscc = Get-Command iscc -ErrorAction SilentlyContinue
if ($iscc) { $iscc = $iscc.Source }
if (-not $iscc -and (Test-Path "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe")) {
    $iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
}
if (-not $iscc -and (Test-Path "${env:ProgramFiles}\Inno Setup 6\ISCC.exe")) {
    $iscc = "${env:ProgramFiles}\Inno Setup 6\ISCC.exe"
}
if (-not $iscc -and (Test-Path "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe")) {
    $iscc = "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
}
if ($iscc) {
    & $iscc (Join-Path $Root "installer\BuddySetup.iss")
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup build failed (exit code $LASTEXITCODE)" }
    Write-Host "Built native Windows installer: $(Join-Path $Dist 'BuddySetup.exe')" -ForegroundColor Green
} else {
    Write-Host "Tip: Install Inno Setup 6 (winget install JRSoftware.InnoSetup) to also build BuddySetup.exe locally." -ForegroundColor Yellow
    Write-Host "Note: GitHub Actions (.github/workflows/build-installer.yml) builds BuddySetup.exe automatically on push." -ForegroundColor Gray
}
