# Offline mode and administrator settings

## Turn it on

- **One person:** Settings → **Offline mode**. Restart Buddy to close connections that were already open.
- **A managed PC:** an administrator creates `C:\ProgramData\BuddyAI\policy.json` and restarts Buddy.

```json
{
  "offline": true,
  "trusted_hosts": ["192.168.1.20"],
  "allow_shell_offline": false,
  "mode": "regulated"
}
```

| Setting | Meaning |
| --- | --- |
| `offline` | Refuse connections to anything except this PC and `trusted_hosts`. |
| `trusted_hosts` | Host names, addresses or networks (`10.0.0.0/8`) that stay reachable, such as an Ollama server on your network. |
| `allow_shell_offline` | Allow PowerShell, MCP servers and browser agents while offline. These are separate programs that can open their own connections, so the default is `false`. |
| `mode` | Require a setup mode: `open`, `custom`, `developer` or `regulated`. |

With an administrator file in place, its exceptions are the only ones. A user can be stricter, never looser. A file with a typo, an unknown setting or invalid JSON keeps Buddy offline and says why.

**Set the file permissions.** By default, standard users can create files under `C:\ProgramData`. Run this in an administrator PowerShell:

```powershell
icacls C:\ProgramData\BuddyAI /inheritance:r /grant "Administrators:(OI)(CI)F" "SYSTEM:(OI)(CI)F" "Users:(OI)(CI)RX"
```

## Check it

```powershell
.venv\Scripts\python.exe scripts\verify_offline.py
```

The check tries TCP, DNS, UDP, a network listener, four HTTP and async clients, web search, page reading, opening a link, PowerShell, an MCP server, a model download and an Ollama cloud model. Each must be refused. It also confirms that local models stay reachable and that refusals are recorded. It exits with code 1 if anything gets through.

## What is enforced, and where

| Path | Enforced by |
| --- | --- |
| Every Python connection, DNS lookup, UDP send and network listener in Buddy's process | A Python audit hook, plus a guard on asyncio's Windows proactor, which raises no audit event |
| PowerShell, MCP servers, browser agents, installs | Refused before the program starts |
| Models that run on ollama.com | Refused by name and by the `remote_host` Ollama reports. They are never chosen automatically, online or offline. |
| Model downloads | Refused before Buddy asks Ollama |
| Telemetry | Buddy has none, so there is nothing to switch off |

Refusals are written to `data\network_audit.jsonl` with the time, target and reason. The file rotates at 1 MB and keeps one older copy. Targets can include addresses the assistant tried to open, so treat the file as sensitive.

## What this does not cover

- **Ollama is a separate program.** Offline mode controls what Buddy asks it to do. When Buddy starts Ollama while offline, it sets `OLLAMA_NO_CLOUD=1`. An Ollama that was already running keeps its own settings.
- **Native code** inside a Python package could open a connection without Python seeing it. We know of no such path in normal use, but have not audited every dependency.
- **Someone who can edit Buddy's files** can remove the check. Install it where standard users cannot write.
- **A hard boundary needs the operating system.** For high-assurance use, add outbound firewall rules for Buddy's `python.exe` and `pythonw.exe` and for `ollama.exe`, or use a network without internet access.

This has not been reviewed by an independent security auditor and carries no certification.

## Keeping and recovering data

| What | Where | How long |
| --- | --- | --- |
| Chats, memories, settings | `data\` | Until you delete them |
| Action log, receipts and undo copies | `data\safety.db`, `data\undo\` | Until you delete them |
| Agent profiles | `data\agent_profiles.json` | Every version is kept |

To recover a damaged network or mode setting, choose the setting again in Buddy. To undo a tuned agent profile, run `scripts\tune_agent.py --rollback`. Before an update, use Settings → **Export my data** and keep the previous installer: updates do not yet roll back on their own.
