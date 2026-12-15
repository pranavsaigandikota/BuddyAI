"""Headless swarm run: ``python scripts/swarm_test.py "goal"`` (no HUD, no voice). Agents run in the background browser."""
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
from swarm import Swarm  # noqa: E402


class NoMemory:
    def preempt(self) -> None:
        pass


async def main(goal: str) -> None:
    client = OllamaClient()
    await client.resolve_model()
    perception = Perception()
    perception.screen.start()
    actions = ActionEngine(perception, NoMemory(), client)
    swarm = Swarm(client, ComputerAgent(client, perception, NoMemory(), actions._pc_sync))
    done = asyncio.Event()
    swarm.on_finished = lambda r, g: (print(f"\nRESULT {r.status}: {r.summary}"), done.set())
    swarm.start(goal)
    await done.wait()
    await swarm.hub.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    for noisy in ("httpx", "comtypes"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    asyncio.run(main(" ".join(sys.argv[1:]) or "What's the weather right now in Toronto, Vancouver and Montreal? Which is warmest?"))
