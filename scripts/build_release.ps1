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

# 1. Refresh multi-size icon if Python + Pillow are available
$venvPy = Join-Path $Root ".venv\Scripts\python.exe"
if ((Test-Path $venvPy) -and (Test-Path $Icon)) {
    & $venvPy -c "from PIL import Image; im=Image.open(r'$Icon').convert('RGBA'); im.save(r'$Icon', format='ICO', sizes=[(16,16),(32,32),(48,48),(64,64),(128,128),(256,256)])" 2>$null
}

# 2. Copy clean app files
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
    Copy-Item $exeOut (Join-Path $Root "BuddyAI.exe") -Force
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
if ($iscc) {
    & $iscc (Join-Path $Root "installer\BuddySetup.iss")
    if ($LASTEXITCODE -ne 0) { throw "Inno Setup build failed (exit code $LASTEXITCODE)" }
    Write-Host "Built native Windows installer: $(Join-Path $Dist 'BuddySetup.exe')" -ForegroundColor Green
} else {
    Write-Host "Tip: Install Inno Setup 6 (winget install JRSoftware.InnoSetup) to also build BuddySetup.exe locally." -ForegroundColor Yellow
    Write-Host "Note: GitHub Actions (.github/workflows/build-installer.yml) builds BuddySetup.exe automatically on push." -ForegroundColor Gray
}
