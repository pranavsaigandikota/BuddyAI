"""Several agent jobs at once (no HUD, no voice): start 3, see a 4th refused, stop one by name, start the 4th.

    python scripts/swarm_multi_test.py
"""
import asyncio
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import truststore

truststore.inject_into_ssl()

from actions_mcp import ActionEngine  # noqa: E402
from computer_use import ComputerAgent  # noqa: E402
from core import bus  # noqa: E402
from ollama_client import OllamaClient  # noqa: E402
from perception import Perception  # noqa: E402
from swarm import Swarm  # noqa: E402

JOBS = [
    "Find the current price of Bitcoin and the weather in Tokyo right now",
    "Look up how to change the default search engine in the Brave browser, then open that settings page in your "
    "browser and tell me which search engine is currently selected",
    "Find the top story on Hacker News right now",
    "Find today's featured article on English Wikipedia",
]


class NoMemory:
    def preempt(self) -> None:
        pass


async def main() -> None:
    client = OllamaClient()
    await client.resolve_model()
    perception = Perception()
    perception.screen.start()
    actions = ActionEngine(perception, NoMemory(), client)
    swarm = Swarm(client, ComputerAgent(client, perception, NoMemory(), actions._pc_sync))
    actions.agent = swarm
    finished: list[str] = []
    t0 = time.time()
    swarm.on_finished = lambda r, g: (finished.append(g), print(f"\n[{time.time() - t0:5.1f}s] RESULT {r.status} | {g[:50]}\n  {r.summary}\n"))
    bus.on("jobs", lambda js: print(f"[{time.time() - t0:5.1f}s] JOBS " + " | ".join(
        f"#{j['id']} {j['stage']} {j['agents']}" for j in js)))
    for g in JOBS[:3]:
        print(">>", swarm.start(g)[:110])
    print(">> 4th:", swarm.start(JOBS[3])[:160])
    await asyncio.sleep(14)
    print(">> voice tool:", await actions.agent_jobs({"action": "list"}))
    print(">> voice tool:", await actions.agent_jobs({"action": "stop", "job": "the bitcoin one"}))
    await asyncio.sleep(1)
    print(">> 4th again:", swarm.start(JOBS[3])[:110])
    while swarm.running:
        await asyncio.sleep(1)
    await asyncio.sleep(0.5)
    print(f"all done in {time.time() - t0:.1f}s; governor in use: {swarm.gov.used}")
    await swarm.hub.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    for noisy in ("httpx", "comtypes"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    asyncio.run(main())
