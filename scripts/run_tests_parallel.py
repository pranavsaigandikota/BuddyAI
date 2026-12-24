"""Run the test files at the same time in separate processes, and print only what failed.

    python scripts/run_tests_parallel.py [workers]
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIMIT_S = 240       # one file. The slowest takes well under a minute, so longer means it is stuck


def run(path: Path) -> tuple[Path, int, str, float]:
    t0 = time.perf_counter()
    # A file, not a pipe: a program started by a test can hold a pipe open, and then reading it never ends.
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen([sys.executable, "-X", "utf8", "-m", "pytest", "-v", "--tb=short", "-p", "no:cacheprovider",
                              "-o", "faulthandler_timeout=90", str(path)],      # prints where a stuck test is waiting
                             cwd=ROOT, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        try:
            code = p.wait(LIMIT_S)
        except subprocess.TimeoutExpired:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
            p.kill()
            p.wait()
            code = -1
        out.seek(0)
        text = out.read().decode("utf-8", "replace")
    if code == -1:
        text += f"\nERROR {path.name} was still running after {LIMIT_S} s and was stopped"
    return path, code, text, time.perf_counter() - t0


def main() -> int:
    workers = int(sys.argv[1]) if len(sys.argv) > 1 else 4
    t0, passed, failed = time.perf_counter(), 0, []
    with ThreadPoolExecutor(workers) as pool:
        for path, code, out, secs in pool.map(run, sorted((ROOT / "tests").glob("test_*.py"))):
            m = re.search(r"(\d+) passed", out)
            passed += int(m.group(1)) if m else 0
            print(f"{'ok  ' if code == 0 else 'FAIL'} {path.name} ({m.group(0) if m else 'none passed'}, {secs:.1f}s)")
            if code:
                failed.append(out)
    for out in failed:
        print("\n" + out[-4000:])
        if os.environ.get("GITHUB_ACTIONS"):      # shows the reason on the build page without opening the log
            print("::error title=Test failed::" + "%0A".join(re.findall(r"^(?:E  |FAILED|ERROR|  File \"[^\"]*BuddyAI).*", out, re.M)[:12]).replace("\r", ""))
    print(f"\n{passed} passed, {len(failed)} file(s) failed, {time.perf_counter() - t0:.1f}s")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
