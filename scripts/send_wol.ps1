# Send a Wake-on-LAN magic packet to this PC's preferred MAC (or -Mac).
# Run from a device that is already on the same LAN (phone app, Pi, second PC).
param(
    [string]$Mac = "",
    [string]$Broadcast = "255.255.255.255",
    [int]$Port = 9
)

$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$statePath = Join-Path $root "data\wake_lan.json"

if (-not $Mac) {
    if (Test-Path $statePath) {
        $Mac = (Get-Content $statePath -Raw | ConvertFrom-Json).preferred_mac
    }
}
if (-not $Mac) {
    Write-Error "No -Mac and no data\wake_lan.json. Run scripts\enable_wol.ps1 first."
    exit 1
}

$hex = ($Mac -replace "[^0-9A-Fa-f]", "")
if ($hex.Length -ne 12) { Write-Error "Bad MAC: $Mac"; exit 1 }

$macBytes = for ($i = 0; $i -lt 12; $i += 2) { [Convert]::ToByte($hex.Substring($i, 2), 16) }
$packet = [byte[]]::new(102)
for ($i = 0; $i -lt 6; $i++) { $packet[$i] = 0xFF }
for ($i = 1; $i -le 16; $i++) {
    for ($j = 0; $j -lt 6; $j++) { $packet[$i * 6 + $j] = $macBytes[$j] }
}

$udp = New-Object System.Net.Sockets.UdpClient
$udp.EnableBroadcast = $true
$udp.Send($packet, $packet.Length, $Broadcast, $Port) | Out-Null
$udp.Close()
Write-Host "WoL sent to $Mac via ${Broadcast}:$Port"
