"""Teach memory + queue the Dexter Gangnam Openjutsu job."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def remember() -> None:
    from ollama_client import OllamaClient
    from memory_engine import MemoryEngine

    client = OllamaClient()
    memory = MemoryEngine(client)
    fact = (
        "When I say Dexter Gangnam Style or Dexter doing Gangnam Style, replace Psy with Dexter in "
        "Gangnam Style using Openjutsu end to end: local Gangnam MP4, standing dexter_portrait_body.jpg, "
        "1080p, motion 1376, DMAD 6-step, no lip sync, about two minutes, then give me the finished MP4. "
        "Never use Wan for that line"
    )
    result = await memory.add_fact(fact, "preference", 0.98, source="explicit", supersede_old=True)
    print("memory", result)


def queue_job() -> dict:
    import openjutsu

    return openjutsu.dexter_gangnam()


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "both"
    if mode in {"remember", "both"}:
        asyncio.run(remember())
    if mode in {"queue", "both"}:
        print(json.dumps(queue_job(), indent=2))
