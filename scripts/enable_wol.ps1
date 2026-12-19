# Enable Wake-on-LAN on Ethernet/Wi-Fi adapters + persist preferred MAC for JARVIS.
# Run elevated (Admin) once. BIOS/UEFI Wake-on-LAN must still be enabled by you.
$ErrorActionPreference = "Continue"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$data = Join-Path $root "data"
New-Item -ItemType Directory -Force -Path $data | Out-Null

Write-Host "=== JARVIS Wake-on-LAN setup ===" -ForegroundColor Cyan

Get-NetAdapter | Where-Object { $_.MacAddress -and $_.Status -ne "Not Present" } | ForEach-Object {
    $n = $_.Name
    Write-Host "`nAdapter: $n  MAC=$($_.MacAddress)  Status=$($_.Status)"
    try {
        Enable-NetAdapterPowerManagement -Name $n -WakeOnMagicPacket -ErrorAction SilentlyContinue
    } catch {}
    foreach ($prop in @("Wake on Magic Packet", "Wake on Pattern Match", "Enable PME")) {
        try {
            Set-NetAdapterAdvancedProperty -Name $n -DisplayName $prop -DisplayValue "Enabled" -ErrorAction SilentlyContinue
        } catch {}
    }
    $wol = (Get-NetAdapterAdvancedProperty -Name $n -DisplayName "Wake on Magic Packet" -ErrorAction SilentlyContinue).DisplayValue
    Write-Host "  Wake on Magic Packet: $(if ($wol) { $wol } else { 'unknown / driver-specific' })"
}

# Prefer real Ethernet, then Wi-Fi; skip Hyper-V / WSL / Bluetooth virtual NICs
$physical = Get-NetAdapter | Where-Object {
    $_.MacAddress -and $_.Status -ne "Not Present" -and
    $_.Name -notmatch "vEthernet|Hyper-V|WSL|Bluetooth|Virtual|Loopback|Tailscale"
}
$pick = $physical | Where-Object { $_.Name -match "^Ethernet" } | Select-Object -First 1
if (-not $pick) {
    $pick = $physical | Where-Object { $_.Name -match "Wi-?Fi" -and $_.Status -eq "Up" } | Select-Object -First 1
}
if (-not $pick) {
    $pick = $physical | Select-Object -First 1
}
if ($pick) {
    $mac = ($pick.MacAddress -replace "-", ":").ToUpper()
    $state = @{ preferred_mac = $mac; preferred_name = $pick.Name; updated = (Get-Date -Format "s") }
    $state | ConvertTo-Json | Set-Content -Path (Join-Path $data "wake_lan.json") -Encoding UTF8
    Write-Host "`nPreferred MAC saved: $mac ($($pick.Name)) -> data\wake_lan.json" -ForegroundColor Green
}

Write-Host @"

BIOS still required (you must do this):
  1. Reboot into BIOS/UEFI
  2. Enable Wake on LAN / Wake on PCIE
  3. Disable ErP / deep sleep if listed
  4. Prefer a wired Ethernet cable for cold boot wake

Tailscale cannot wake a cold PC alone — use phone-on-WiFi WoL, a Pi, or router WoL.
See docs\PHONE_CHAT.md
"@
