"""publish.py duplicate-proofing, fully offline: Noise Studio, YouTube and the video job are faked."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import publish  # noqa: E402

tmp = Path(tempfile.mkdtemp())
publish.LEDGER = tmp / "ledger.sqlite3"
video = tmp / "final.mp4"
video.write_bytes(b"fake mp4 bytes")
publish.finished_video = lambda job_id: video

calls = {"import": 0, "upload": 0}
noise = {"assets": [], "uploads": {}}
channel_videos: list[str] = []


def fake_api(path, body=None, timeout=30):
    if path == "/api/state":
        return {"assets": noise["assets"]}
    if path == "/api/upload":
        calls["import"] += 1
        asset = {"id": 100 + calls["import"], "label": body["label"]}
        noise["assets"].append(asset)
        return asset
    if path == "/api/youtube/upload":
        calls["upload"] += 1
        if scenario == "crash_after_youtube":
            channel_videos.append(publish.ref(JOB))  # YouTube got it, Noise Studio never recorded it
            raise RuntimeError("connection reset")
        noise["uploads"][body["asset_id"]] = {"video_id": f"VID{calls['upload']}", "status": "uploaded"}
        return {"message": "Preparing"}
    raise AssertionError(path)


publish.api = fake_api
publish.noise_uploads = lambda asset_id: noise["uploads"].get(asset_id)
publish.channel = lambda marker="": {"verified": {"id": "UC1", "handle": "@theofficialslopmania"},
                                     "marker_videos": ["VIDX"] if marker and marker in channel_videos else []}
publish.time.sleep = lambda s: None

JOB = "0123456789abcdef"
scenario = "normal"
r1 = publish.publish(JOB, "Test")
r2 = publish.publish(JOB, "Test")
assert r1["video_id"] == "VID1" and r2.get("already_published") and calls == {"import": 1, "upload": 1}, (r1, r2, calls)
print("PASS retry after success: same video, 1 import, 1 upload")

scenario = "crash_after_youtube"
publish.LEDGER = tmp / "ledger3.sqlite3"
JOB = "1111222233334444"
try:
    publish.publish(JOB, "Test")
except RuntimeError as e:
    print("   first attempt failed as staged:", e)
before = calls["upload"]
r = publish.publish(JOB, "Test")
assert r.get("already_published") and r["video_id"] == "VIDX" and calls["upload"] == before, (r, calls)
print("PASS crash after YouTube accepted it: retry found it on the channel, no 2nd upload")

publish.LEDGER = tmp / "ledger4.sqlite3"
JOB = "5555666677778888"
noise["assets"].append({"id": 999, "label": f"BuddyAI {JOB}"})
n = calls["import"]
r = publish.import_job(JOB)
assert r["asset_id"] == 999 and calls["import"] == n, r
print("PASS lost ledger write: re-import reuses the existing Noise Studio asset")

video.write_bytes(b"changed mp4")
try:
    publish.import_job(JOB)
    print("FAIL changed video re-imported")
except ValueError:
    print("PASS changed final.mp4 after import: refused, asks first")
