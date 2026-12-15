"""Headless check of the brain stack (Ollama, tools, memory) without audio or HUD.

    .venv\\Scripts\\python.exe scripts\\smoke_test.py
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

config.MEMORY.__dict__["db_path"] = Path(tempfile.gettempdir()) / "jarvis_smoke_memory.db"
config.MEMORY.db_path.unlink(missing_ok=True)

from actions_mcp import ActionEngine  # noqa: E402
from brain import Brain  # noqa: E402
from core import bus, setup_logging  # noqa: E402
from memory_engine import MemoryEngine  # noqa: E402
from ollama_client import OllamaClient  # noqa: E402
from perception import Perception  # noqa: E402


class FakeSpeaker:
    busy = False

    def __init__(self):
        self.said = []
        self.t0 = 0.0
        self.first = None

    def begin_turn(self):
        self.said.clear()
        self.first = None
        return 1

    def say(self, text, turn):
        if self.first is None:
            self.first = time.perf_counter() - self.t0
        self.said.append(text)

    def end_turn(self, turn): ...
    def stop(self): ...


async def main():
    setup_logging()
    bus.on("tool", lambda p: print("   [tool]", p))
    bus.on("memory_learned", lambda p: print("   [learned]", p))
    client = OllamaClient()
    print("ollama", await client.version(), "model", await client.resolve_model())
    t = time.perf_counter()
    await client.warm_up()
    print(f"warm-up {time.perf_counter() - t:.1f}s")

    perception = Perception()
    perception.start()
    await asyncio.sleep(4)
    memory = MemoryEngine(client)
    actions = ActionEngine(perception, memory, client)
    speaker = FakeSpeaker()
    brain = Brain(client, perception, memory, actions, speaker)
    brain.loop = asyncio.get_running_loop()
    learner = asyncio.create_task(memory.run_learner(brain.idle))

    async def ask(q):
        speaker.t0 = time.perf_counter()
        await brain._turn(q, "text")
        print(f"\nQ: {q}\nA: {' | '.join(speaker.said)}\n   first chunk {(speaker.first or 0) * 1000:.0f} ms, total {time.perf_counter() - speaker.t0:.1f}s")

    await ask("Hey, I'm Alex. I'm building a robot head with an ESP32 and I prefer Python for tooling.")
    await asyncio.sleep(8)  # let the background learner run
    await ask("What windows do I have open right now?")
    await ask("What am I working on in my robot project?")
    await ask("Actually I switched the robot to a Raspberry Pi 5, not the ESP32 anymore.")
    await asyncio.sleep(20)
    await ask("What's on my screen right now?")
    print("\nfacts:", *memory.known_facts(), sep="\n  ")
    learner.cancel()
    perception.stop()
    await client.close()


asyncio.run(main())
