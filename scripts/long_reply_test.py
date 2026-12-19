"""Long replies aren't cut off: a story request with a tiny token limit must continue until it really ends.

Memory is stubbed so the test turn isn't saved as a real memory.
"""
import asyncio
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import brain as brain_mod  # noqa: E402
from actions_mcp import ActionEngine  # noqa: E402
from brain import Brain  # noqa: E402
from ollama_client import OllamaClient  # noqa: E402
from perception import Perception  # noqa: E402
from smoke_test_support import FakeSpeaker  # noqa: E402


class NoMemory:
    def preempt(self): ...
    async def retrieve(self, text): return []
    def queue_turn(self, *a): ...


async def main() -> None:
    brain_mod.LONG_FORM_TOKENS = 220  # force a few cut-offs in a ~400-word story
    client = OllamaClient()
    await client.resolve_model()
    perception = Perception()
    memory = NoMemory()
    speaker = FakeSpeaker()
    b = Brain(client, perception, memory, ActionEngine(perception, memory, client), speaker)
    await b._turn("Tell me a bedtime story about a lighthouse keeper and a lost whale, about 400 words.", "text")
    spoken = " ".join(speaker.said)
    words = len(spoken.split())
    print(f"spoken pieces: {len(speaker.said)}, words: {words}")
    print("FULL:", spoken)
    norm = " ".join(spoken.lower().split())
    repeats = {norm[i:i + 45] for i in range(0, len(norm) - 45) if norm.count(norm[i:i + 45]) > 1}
    print("repeated passages:", len(repeats), list(repeats)[:2])
    ok = words > 250 and spoken.rstrip()[-1] in ".!?\"'\u201d" and not repeats
    print("LONG REPLY", "PASS" if ok else "FAIL")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())
