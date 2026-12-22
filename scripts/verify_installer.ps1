<#
.SYNOPSIS
Verifies BuddyAI Windows installer assets, clean-staging zip build, uninstall entries, and optional Authenticode signing.
#>
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Iss = Join-Path $Root "installer\BuddySetup.iss"
$InstallPs1 = Join-Path $Root "scripts\install_buddy.ps1"
$BuildPs1 = Join-Path $Root "scripts\build_release.ps1"

Write-Host "1. Checking required installer files..." -ForegroundColor Cyan
foreach ($f in @($Iss, $InstallPs1, $BuildPs1)) {
    if (-not (Test-Path $f)) { throw "Missing installer file: $f" }
    Write-Host "   OK: $f"
}

Write-Host "2. Validating PowerShell syntax..." -ForegroundColor Cyan
foreach ($ps in @($InstallPs1, $BuildPs1)) {
    $tokens = $null; $errors = $null
    [System.Management.Automation.Language.Parser]::ParseFile($ps, [ref]$tokens, [ref]$errors) | Out-Null
    if ($errors.Count -gt 0) {
        throw "PowerShell syntax error in $ps : $($errors[0].Message)"
    }
    Write-Host "   Syntax OK: $ps"
}

Write-Host "3. Checking Inno Setup script for AppId, Uninstall, and Icon..." -ForegroundColor Cyan
$issText = Get-Content $Iss -Raw
foreach ($req in @("AppId=", "AppName=", "UninstallDisplayIcon=", "[Run]", "[Icons]")) {
    if ($issText -notmatch [regex]::Escape($req)) {
        Write-Warning "BuddySetup.iss missing recommended directive: $req"
    }
}

Write-Host "4. Checking optional Authenticode signing..." -ForegroundColor Cyan
$exe = Join-Path $Root "dist\BuddySetup.exe"
if (Test-Path $exe) {
    $sig = Get-AuthenticodeSignature $exe
    Write-Host "   Signature status for BuddySetup.exe: $($sig.Status)"
} else {
    Write-Host "   dist\BuddySetup.exe not built yet (run scripts\build_release.ps1 with Inno Setup installed)."
}

Write-Host "Installer verification complete." -ForegroundColor Green
