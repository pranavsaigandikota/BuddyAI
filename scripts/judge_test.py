"""Alert-judge sanity cases for watch routines."""
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ollama_client import OllamaClient  # noqa: E402
from routines import Routine, Scheduler  # noqa: E402

CASES = [  # (condition, previous, new, expected alert)
    ("the price is below $5000", "", "Ethereum costs $1,404.37 USD.", True),
    ("the price is below $5000", "Ethereum costs $1,404.37 USD.", "Ethereum costs $1,410.02 USD.", False),
    ("the price is below $1000", "", "Ethereum costs $1,404.37 USD.", False),
    ("the price is below $1000", "Ethereum costs $1,404.37 USD.", "Ethereum costs $980.10 USD.", True),
    ("an event starts within the next 45 minutes that wasn't already reported",
     "No events in the next 45 minutes. Next: Standup at 16:30.", "Standup with the design team starts at 16:30 (in 25 minutes).", True),
    ("an event starts within the next 45 minutes that wasn't already reported",
     "Standup with the design team starts at 16:30 (in 25 minutes).", "Standup with the design team starts at 16:30 (in 5 minutes).", False),
    ("a new email from my bank arrives", "Inbox: newsletter, Amazon order shipped.", "Inbox: newsletter, Amazon order shipped.", False),
    ("a new email from my bank arrives", "Inbox: newsletter.", "Inbox: Chase: your statement is ready; newsletter.", True),
]


async def main() -> None:
    client = OllamaClient()
    await client.resolve_model()
    s = Scheduler.__new__(Scheduler)
    s.client = client
    ok = 0
    for cond, prev, new, want in CASES:
        r = Routine(name="t", kind="watch", goal="", schedule="", alert_if=cond)
        v = await s._judge(r, prev, time.time() - 1800 if prev else 0, new)
        ok += v["alert"] == want
        print(("PASS" if v["alert"] == want else "FAIL"), want, "|", v.get("check"), "|", v.get("message"))
    print(f"{ok}/{len(CASES)}")


asyncio.run(main())
