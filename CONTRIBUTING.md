# Contributing to BuddyAI

Thank you for helping build BuddyAI!

## Getting Started

1. Clone the repository and create a Python 3.11 virtual environment:
   ```bash
   python -m venv .venv
   ```
2. Install dependencies:
   - Windows: `pip install -r requirements.txt`
   - macOS/Linux: `pip install -r requirements-mac.txt`
3. Run the verification tests:
   ```bash
   python scripts/run_tests_parallel.py
   python scripts/verify_offline.py
   python eval_suite.py
   ```

## Architecture Overview

- `brain.py`: Async turn orchestrator and context assembly.
- `safety_gate.py`: Unified approval gate, file undo, durable receipts, run log, and CaMeL injection guard.
- `pc_tools.py` / `actions_mcp.py` / `mcp_client.py`: Tool execution and MCP integration.
- `memory_engine.py`: SQLite embeddings + FTS5 session search + `USER.md` / `MEMORY.md`.
- `skills.py`: Reusable `agentskills.io` `SKILL.md` workflows with pre-load security scanning.
- `phone_chat.py` & `telegram_gateway.py`: Tailscale-hardened phone control and opt-in Telegram gateway.

## Pull Request Checklist

- Route any new side-effecting tool through `safety_gate.gate`.
- Add unit tests in `tests/` and verify `python -m pytest tests/` passes.
- Keep cross-platform compatibility in mind using `platform_utils.py`.
