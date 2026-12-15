"""Headless computer-use run: ``python scripts/agent_test.py "goal"`` (no HUD, no voice)."""
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import truststore

truststore.inject_into_ssl()

from actions_mcp import ActionEngine  # noqa: E402
from computer_use import ComputerAgent  # noqa: E402
from ollama_client import OllamaClient  # noqa: E402
from perception import Perception  # noqa: E402


class NoMemory:
    def preempt(self) -> None:
        pass


async def main(goal: str) -> None:
    client = OllamaClient()
    await client.resolve_model()
    perception = Perception()
    perception.screen.start()
    await asyncio.sleep(1.0)
    actions = ActionEngine(perception, NoMemory(), client)
    agent = ComputerAgent(client, perception, NoMemory(), actions._pc_sync)
    done = asyncio.Event()
    agent.on_finished = lambda r, g: (print(f"\nRESULT {r.status}: {r.summary}"), done.set())
    print(agent.start(goal))
    await done.wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main(" ".join(sys.argv[1:]) or "Open Notepad and type: Hello from JARVIS"))
