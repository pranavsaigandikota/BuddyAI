# BuddyAI Privacy Policy

**Effective Date:** December 22, 2026

BuddyAI is free, open-source, local-first desktop AI software. You do not need an account, sign-up, or subscription to use BuddyAI.

## 1. No Account & No Telemetry
- BuddyAI does **not** require registration, email, or login.
- BuddyAI does **not** collect, sell, or upload analytics, telemetry, crash reports, or usage metrics.
- All chats, memories (`data/memory.db`), routines, settings, and downloaded models stay on your own computer.

## 2. Optional Cloud Features (Your Choice)
- In **Open**, **Custom**, and **Developer** modes, you may optionally connect external APIs or MCP servers (for example, OpenAI, Anthropic, or Google). When you do, only the prompts/context you send to those providers leave your device under their respective privacy policies.
- **Offline mode** (Settings, always on in Regulated mode) refuses connections beyond your PC and any host you or your administrator trust. Refused attempts are listed in `data/network_audit.jsonl` on your PC. [What it covers and what it doesn't](OFFLINE_AND_ADMIN.md).

## 3. Your Data & Portability
- You own 100% of your data.
- You can export your chats, memories, routines, settings, and custom skills at any time using **Export My Data** in Settings (creates a SHA-256 verified `.zip` archive) and import it onto another PC with no account required.
- The uninstaller removes the program and asks separately whether to delete your data and the models Buddy downloaded. It keeps both unless you say otherwise, and never touches models in a folder shared with other apps.
