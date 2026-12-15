"""Dry run of action requests: which tool does the brain call, and does it ever claim success without one?
Tools are recorded, not executed.

    .venv\\Scripts\\python.exe scripts\\action_dryrun.py
"""
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["PYTHONNOUSERSITE"] = "1"

import config  # noqa: E402

config.MEMORY.__dict__["db_path"] = Path(tempfile.gettempdir()) / "jarvis_dryrun_memory.db"

from actions_mcp import ActionEngine, explicit_action_request, is_side_effect  # noqa: E402
from brain import Brain  # noqa: E402
from core import setup_logging  # noqa: E402
from memory_engine import MemoryEngine  # noqa: E402
from ollama_client import OllamaClient  # noqa: E402
from perception import Perception  # noqa: E402
from smoke_test_support import FakeSpeaker  # noqa: E402

REQUESTS = sys.argv[1:] or [
    "Can you put the volume down by 10?",
    "Increase my volume to 40.",
    "Open my computer settings.",
    "I want to watch Gangnam Style on YouTube.",
    "Go to YouTube, search for lofi hip hop and start playing the first video.",
    "Open Google!",
]


class RecordingActions(ActionEngine):
    async def call(self, name, args, user_text=""):
        import json

        if isinstance(args, str):
            args = json.loads(args or "{}")
        self.log.append((name, args))
        if is_side_effect(name, args or {}) and not explicit_action_request(user_text):
            return "Not executed: the user didn't clearly ask for this action."
        if name == "computer_task":
            return f"Started working on it in the background: {args.get('goal')}. Tell the user briefly that you're on it."
        return {"pc_automation": "Done (dry run).", "continue_or_edit_work": "Done (dry run)."}.get(name, "OK")


async def main():
    setup_logging()
    client = OllamaClient()
    await client.resolve_model()
    perception = Perception()
    perception.screen.start()
    await asyncio.sleep(2)
    memory = MemoryEngine(client)
    actions = RecordingActions(perception, memory, client)
    speaker = FakeSpeaker()
    brain = Brain(client, perception, memory, actions, speaker)
    brain.loop = asyncio.get_running_loop()
    await brain.prime()
    for q in REQUESTS:
        actions.log = []
        speaker.t0 = time.perf_counter()
        await brain._turn(q, "voice")
        print(f"\nQ: {q}\n   tools: {actions.log or 'NONE'}\n   said: {' '.join(speaker.said)}  ({time.perf_counter() - speaker.t0:.1f}s)")
    perception.stop()
    await client.close()


asyncio.run(main())
