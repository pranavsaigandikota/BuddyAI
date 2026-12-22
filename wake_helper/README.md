# LAN Wake-on-LAN Helper

Tailscale cannot wake a powered-off PC on its own because the Tailscale daemon is not running while the PC is off.
Run this tiny helper on an always-on device on the same LAN (Raspberry Pi, NAS, router, or mini-server).

## Flow

`Phone -> Tailscale -> wol_helper (on LAN) -> UDP Magic Packet -> Sleeping PC`

## Prerequisites on the Target PC

1. Enable **Wake-on-LAN / Power On By PCI-E** in BIOS/UEFI.
2. On Windows, run `scripts\enable_wol.ps1` (or enable *Wake on Magic Packet* in Device Manager -> Network Adapter -> Power Management).

## Run with Docker (host networking required for LAN broadcast)

```bash
docker build -t buddy-wol-helper .
docker run -d --restart unless-stopped --network host \
  -e WOL_HELPER_TOKEN="replace-with-strong-secret" \
  -e WOL_TARGET_MAC="AA:BB:CC:DD:EE:FF" \
  buddy-wol-helper
```
