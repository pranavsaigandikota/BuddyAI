"""Stopping: one job by name (voice tool), and one agent by closing its window, while another job keeps going.

    python scripts/swarm_stop_test.py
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
from ollama_client import OllamaClient  # noqa: E402
from perception import Perception  # noqa: E402
from swarm import Swarm  # noqa: E402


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
    t0 = time.time()
    swarm.on_finished = lambda r, g: print(f"[{time.time() - t0:5.1f}s] RESULT {r.status} | {g[:60]} | {r.summary[:120]}")
    print(">>", swarm.start("Compare the 10-day weather forecasts for Lisbon, Madrid and Barcelona and tell me which is sunniest")[:80])
    print(">>", swarm.start("Read the 5 newest posts on the Python subreddit r/Python and summarise what people are discussing")[:80])
    await asyncio.sleep(12)
    print(">> list:", await actions.agent_jobs({"action": "list"}))
    print(">> stop:", await actions.agent_jobs({"action": "stop", "job": "the reddit python one"}))
    await asyncio.sleep(3)
    pages = [p for p in swarm.hub.ctx.pages if getattr(p, "_jarvis_used", False) and p is not getattr(swarm.hub, "_launch_page", None)]
    print(f">> closing one agent window like a user would ({len(pages)} agent windows open)")
    await pages[0].close()
    while swarm.running:
        await asyncio.sleep(1)
    await asyncio.sleep(0.5)
    print(f"all done in {time.time() - t0:.1f}s; governor in use: {swarm.gov.used}; slots {swarm.hub.slots}")
    await swarm.hub.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    for noisy in ("httpx", "comtypes"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    asyncio.run(main())
