# Remote Desktop Integration (Sunshine + Moonlight / RustDesk)

BuddyAI does not reinvent screen streaming. Pair your Tailscale VPN with either **Sunshine + Moonlight** (low-latency GPU streaming) or **RustDesk** (cross-platform remote desktop).

## Option A: Sunshine + Moonlight over Tailscale

1. Install **Sunshine** on the Windows PC.
2. Install **Moonlight** on your phone.
3. In Moonlight, add your PC using its **Tailscale IP** (`100.x.y.z`) rather than a public IP.
4. Keep Sunshine bound to local/Tailscale interfaces only (never port-forward on your router).

## Option B: RustDesk over Tailscale

1. Install **RustDesk** on both PC and phone.
2. Enable **Direct IP Access** in RustDesk and connect to `<tailscale-ip>:21118`.

## Safety Rules

- Apply `docs/tailscale-acl-template.json` in your Tailscale admin console so only tagged phone devices can reach your PC.
- Sensitive power actions (`shutdown`, `restart`, `sleep`) via `/api/remote/power` require Tailscale VPN, a second confirmation (`confirm: true`), and are recorded in the remote audit log (`/api/remote/audit`).
