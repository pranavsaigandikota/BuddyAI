"""Team features without voice/HUD: roles + team board + writer/reviewer, a routine run, and teach mode.

    python scripts/team_test.py roles|routine|teach
Set JARVIS_BROWSER_PROFILE to test with a throwaway browser profile.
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


class NoMemory:
    def preempt(self) -> None:
        pass


async def setup():
    client = OllamaClient()
    await client.resolve_model()
    perception = Perception()
    perception.screen.start()
    actions = ActionEngine(perception, NoMemory(), client)
    swarm = Swarm(client, ComputerAgent(client, perception, NoMemory(), actions._pc_sync))
    actions.agent = swarm
    bus.on("team_board", lambda p: print(f"   BOARD job {p['job']} | {p['from']}: {p['text'][:150]}"))
    return client, swarm, actions


async def roles() -> None:
    _, swarm, _ = await setup()
    done = asyncio.Event()
    swarm.on_finished = lambda r, g: (print(f"\nRESULT {r.status}: {r.summary}\n"), done.set())
    print(swarm.start("Research the current prices of the Apple AirPods Pro 2 and the Sony WF-1000XM5 earbuds, then write "
                      "me a short report comparing them for a friend, and have it reviewed")[:100])
    await done.wait()
    await swarm.hub.close()


async def use_skill() -> None:
    _, swarm, _ = await setup()
    done = asyncio.Event()
    swarm.on_finished = lambda r, g: (print(f"\nRESULT {r.status}: {r.summary}\n"), done.set())
    swarm.start("What's the most popular Python story ever on Hacker News?")
    await done.wait()
    await swarm.hub.close()


async def routine() -> None:
    import routines

    client, swarm, actions = await setup()
    alerts = []
    sched = routines.Scheduler(swarm, swarm.client, lambda t, x, s: (alerts.append((t, x)), print(f"\nALERT [{t}] {x}\n")))
    actions.routines = sched
    routines.STORE = Path("logs/test_routines.json")
    print(await actions.routines_tool({"action": "create", "name": "ETH watch test", "kind": "watch", "schedule": "every 15 minutes",
                                       "goal": "Find the current price of Ethereum in US dollars.",
                                       "alert_if": "the price is below $5000"}))
    print(await actions.routines_tool({"action": "run_now", "name": "eth watch"}))
    while sched.running:
        await asyncio.sleep(1)
    await asyncio.sleep(8)  # the judge runs after the job
    print(await actions.routines_tool({"action": "list"}))
    print("second run (same price -> no repeat alert expected):", await actions.routines_tool({"action": "run_now", "name": "eth watch"}))
    while sched.running:
        await asyncio.sleep(1)
    await asyncio.sleep(8)
    print("alerts:", len(alerts))
    await swarm.hub.close()


async def teach() -> None:
    from teach import Teacher

    client, swarm, actions = await setup()
    teacher = Teacher(swarm, swarm.client, lambda t, x, s: print(f"ALERT [{t}] {x}"))
    print(await teacher.start("Hacker News top Python story", "https://news.ycombinator.com"))
    page = teacher.page
    await asyncio.sleep(2)
    # act like a user: search HN (via its Algolia search link), type, press Enter, open the first result's comments
    await page.mouse.click(10, 10)
    await page.goto("https://hn.algolia.com/")
    await asyncio.sleep(2)
    box = page.locator("input[type=search]").first
    await box.click()
    await box.fill("python")
    await box.press("Enter")
    await asyncio.sleep(2.5)
    await page.locator(".Story_container a").filter(has_text="comments").first.click()
    await asyncio.sleep(2.5)
    print("recorded events:", len(teacher.events))
    for line in teacher._compact():
        print("   ", line)
    print(await teacher.finish())
    import skills

    s = skills.get("Hacker News top Python story")
    print("skill:", s and {k: s[k] for k in ("name", "description", "inputs", "start_url", "steps")})
    await swarm.hub.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    for noisy in ("httpx", "comtypes"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    asyncio.run({"roles": roles, "routine": routine, "teach": teach, "skill": use_skill}[sys.argv[1]]())
