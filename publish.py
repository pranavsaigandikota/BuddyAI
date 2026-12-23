"""Hand a finished local_video job (final.mp4) to Noise Studio and, only on the user's instruction, publish it.

Noise Studio (http://127.0.0.1:8787, Documents/ChatGPT/Pranav/ai_music_studio) owns the YouTube side:
  POST /api/upload          {name, data(base64), label}   -> new asset (a NEW id on every call)
  POST /api/youtube/upload  {asset_id, title, description, privacy, ...}
                            -> enforces its publishing hold (exact sha256 + metadata approval per asset),
                               re-verifies the channel and resumes an interrupted upload of the same asset.
Its saved OAuth token (DPAPI, this Windows account) is reused by running its own youtube.py in its venv.

Because Noise Studio de-duplicates by asset id only, this module keeps a ledger keyed by the BuddyAI job id:
one job -> one asset -> at most one YouTube video. Before any upload it checks the ledger, Noise Studio's
uploads table and the channel itself (the description carries "ref: buddyai-<job id>"), so a retry can resume
but never post a second copy.

    python publish.py check                      # validate the whole handoff, changes nothing
    python publish.py status JOB_ID
    python publish.py import JOB_ID              # local hand-off into Noise Studio (no YouTube)
    python publish.py publish JOB_ID --title ... # YouTube; only when the user asked for it
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import net_policy

ROOT = Path(__file__).resolve().parent
JOBS = ROOT / "data" / "video_jobs"
LEDGER = ROOT / "data" / "publish_ledger.sqlite3"
NOISE = Path.home() / "Documents" / "ChatGPT" / "Pranav" / "ai_music_studio"
NOISE_URL = "http://127.0.0.1:8787"
NOISE_PY = NOISE / ".venv" / "Scripts" / "python.exe"
MAX_IMPORT = 250 * 1024**2  # Noise Studio rejects request bodies over 350 MB; base64 adds a third


def ref(job_id: str) -> str:
    return f"ref: buddyai-{job_id}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ ledger
def ledger() -> sqlite3.Connection:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(LEDGER, timeout=20)
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE IF NOT EXISTS publications(job_id TEXT PRIMARY KEY, sha256 TEXT, asset_id INTEGER, title TEXT,"
               " privacy TEXT, state TEXT, video_id TEXT UNIQUE, channel_id TEXT, channel_handle TEXT, error TEXT DEFAULT '',"
               " created TEXT, updated TEXT)")
    return db


def entry(job_id: str) -> dict | None:
    with ledger() as db:
        row = db.execute("SELECT * FROM publications WHERE job_id=?", (job_id,)).fetchone()
    return dict(row) if row else None


def _set(job_id: str, **fields) -> None:
    fields["updated"] = _now()
    with ledger() as db:
        db.execute("INSERT OR IGNORE INTO publications(job_id, state, created, updated) VALUES(?,?,?,?)",
                   (job_id, "new", fields["updated"], fields["updated"]))
        db.execute(f"UPDATE publications SET {', '.join(f'{k}=?' for k in fields)} WHERE job_id=?", (*fields.values(), job_id))


# ------------------------------------------------------------------ BuddyAI video jobs
def finished_video(job_id: str) -> Path:
    import local_video

    job = local_video.job_path(job_id)
    state = json.loads((job / "status.json").read_text(encoding="utf-8-sig")).get("state")
    final = job / "final.mp4"
    if state != "complete" or not final.is_file():
        raise ValueError(f"Video job {job_id} isn't complete yet (state: {state}).")
    return final


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


# ------------------------------------------------------------------ Noise Studio
def _require_network() -> None:
    blocked = net_policy.refuse("publishing")
    if blocked:
        raise RuntimeError(blocked)


def api(path: str, body: dict | None = None, timeout: float = 30) -> dict:
    req = Request(NOISE_URL + path, data=json.dumps(body).encode() if body is not None else None,
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except HTTPError as e:
        try:
            detail = json.load(e).get("error", "")
        except Exception:
            detail = ""
        raise RuntimeError(f"Noise Studio {path}: {detail or f'HTTP {e.code}'}") from e
    except URLError as e:
        raise RuntimeError(f"Noise Studio isn't running at {NOISE_URL} ({e.reason})") from e


def noise_uploads(asset_id: int) -> dict | None:
    """Noise Studio's own upload record for an asset (read-only)."""
    db = sqlite3.connect(f"file:{NOISE / 'studio.sqlite3'}?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("SELECT * FROM uploads WHERE asset_id=?", (asset_id,)).fetchone()
    except sqlite3.OperationalError:
        row = None
    finally:
        db.close()
    return dict(row) if row else None


_CHANNEL_PY = r"""
import json, os, sys
root = sys.argv[1]; os.chdir(root); sys.path.insert(0, root)
import youtube
out = {}
try:
    api = youtube.service()
    mine = api.channels().list(part="snippet,contentDetails", mine=True).execute().get("items", [])
    out["authorized"] = [{"id": c["id"], "title": c["snippet"]["title"], "handle": c["snippet"].get("customUrl", "")} for c in mine]
    target = json.loads(open(os.path.join(root, "publishing_target.json"), encoding="utf-8").read())
    out["target"] = target
    try:
        sel = youtube.verify_channel(api)
        out["verified"] = {"id": sel["id"], "title": sel["snippet"]["title"], "handle": sel["snippet"].get("customUrl", "")}
    except Exception as e:
        out["verify_error"] = str(e)
    marker = sys.argv[2] if len(sys.argv) > 2 else ""
    if marker and mine:
        uploads = mine[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        found, token = [], None
        for _ in range(4):  # newest 200 uploads
            page = api.playlistItems().list(part="snippet", playlistId=uploads, maxResults=50, pageToken=token).execute()
            found += [i["snippet"]["resourceId"]["videoId"] for i in page.get("items", []) if marker in i["snippet"].get("description", "")]
            token = page.get("nextPageToken")
            if not token:
                break
        out["marker_videos"] = found
except Exception as e:
    out["error"] = str(e)
print("CHANNEL_JSON" + json.dumps(out))
"""


def channel(marker: str = "") -> dict:
    """Ask YouTube (with Noise Studio's saved authorization) which channel we'd post to. Read-only."""
    if not NOISE_PY.is_file():
        raise RuntimeError(f"Noise Studio's Python isn't at {NOISE_PY}")
    p = subprocess.run([str(NOISE_PY), "-c", _CHANNEL_PY, str(NOISE), marker], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=120, cwd=str(NOISE),
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    line = next((l for l in p.stdout.splitlines() if l.startswith("CHANNEL_JSON")), "")
    if not line:
        raise RuntimeError(f"channel check failed: {(p.stderr or p.stdout)[-600:]}")
    return json.loads(line[len("CHANNEL_JSON"):])


def hold() -> dict:
    path = NOISE / "user" / "publishing-hold.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"hold": False}


# ------------------------------------------------------------------ the hand-off
def check() -> dict:
    """Validate everything without generating, importing or uploading."""
    import local_video

    report: dict = {"renderer": local_video.doctor()}
    try:
        report["noise_studio"] = api("/api/health", timeout=5).get("ok", False)
        report["youtube_auth"] = api("/api/youtube/status", timeout=5)
    except RuntimeError as e:
        report["noise_studio"] = str(e)
    try:
        api("/api/upload", {"name": "probe.txt", "data": ""})  # rejected by type before anything is written
    except RuntimeError as e:
        report["import_endpoint"] = "ok" if "Choose an image, audio or video file" in str(e) else str(e)
    try:
        report["channel"] = channel()
    except Exception as e:
        report["channel"] = {"error": str(e)}
    h = hold()
    report["publishing_hold"] = {"on": bool(h.get("hold")), "reason": h.get("reason", "")}
    with ledger() as db:
        report["ledger"] = {"path": str(LEDGER), "jobs": db.execute("SELECT COUNT(*) FROM publications").fetchone()[0]}
    return report


def import_job(job_id: str) -> dict:
    """final.mp4 -> one Noise Studio asset for this job (idempotent). Local only; nothing goes to YouTube."""
    final = finished_video(job_id)
    digest = sha256(final)
    e = entry(job_id)
    if e and e.get("asset_id"):
        if e["sha256"] != digest:
            raise ValueError(f"Job {job_id} was already imported as asset {e['asset_id']} but final.mp4 has changed since; "
                             "not importing a second version without your say-so.")
        return {"job_id": job_id, "asset_id": e["asset_id"], "already_imported": True}
    label = f"BuddyAI {job_id}"
    existing = [a for a in api("/api/state", timeout=30).get("assets", []) if a.get("label") == label]
    if existing:  # imported before but the ledger write didn't happen
        asset_id = existing[0]["id"]
    else:
        if final.stat().st_size > MAX_IMPORT:
            raise ValueError("final.mp4 is too large for Noise Studio's import (max ~250 MB).")
        data = base64.b64encode(final.read_bytes()).decode()
        asset_id = api("/api/upload", {"name": f"buddyai_{job_id}.mp4", "data": data, "label": label}, timeout=300)["id"]
    _set(job_id, sha256=digest, asset_id=asset_id, state="imported")
    return {"job_id": job_id, "asset_id": asset_id, "already_imported": bool(existing)}


def publish(job_id: str, title: str, description: str = "", privacy: str = "private", publish_at: str = "",
            wait: float = 900) -> dict:
    """Upload once to the verified channel. Only call when the user explicitly asked for this upload."""
    e = entry(job_id)
    if e and e.get("video_id"):
        return {"job_id": job_id, "video_id": e["video_id"], "url": f"https://youtu.be/{e['video_id']}", "already_published": True}
    imported = import_job(job_id)
    asset_id = imported["asset_id"]
    record = noise_uploads(asset_id)
    if record and record.get("video_id"):  # Noise Studio finished it but we never recorded it
        _set(job_id, video_id=record["video_id"], state="uploaded")
        return {"job_id": job_id, "video_id": record["video_id"], "url": f"https://youtu.be/{record['video_id']}", "already_published": True}

    ch = channel(ref(job_id))
    if ch.get("error") or ch.get("verify_error") or not ch.get("verified"):
        raise RuntimeError(f"Channel not verified, not uploading: {ch.get('verify_error') or ch.get('error')}")
    if ch.get("marker_videos"):  # already on the channel (e.g. a crash after YouTube accepted it)
        vid = ch["marker_videos"][0]
        _set(job_id, video_id=vid, state="uploaded", channel_id=ch["verified"]["id"], channel_handle=ch["verified"]["handle"])
        return {"job_id": job_id, "video_id": vid, "url": f"https://youtu.be/{vid}", "already_published": True}

    desc = (description.rstrip() + "\n\n" if description.strip() else "") + ref(job_id)
    body = {"asset_id": asset_id, "title": title, "description": desc, "privacy": privacy, "made_for_kids": False,
            "notify_subscribers": False}
    if publish_at:
        body["publish_at"] = publish_at
    _set(job_id, title=title, privacy=privacy, state="uploading", error="",
         channel_id=ch["verified"]["id"], channel_handle=ch["verified"]["handle"])
    try:
        _require_network()      # Noise Studio is local, but it uploads to YouTube
        api("/api/youtube/upload", body, timeout=60)
    except RuntimeError as err:
        _set(job_id, state="imported", error=str(err))
        raise
    end = time.time() + wait
    while time.time() < end:
        time.sleep(5)
        record = noise_uploads(asset_id) or {}
        if record.get("video_id"):
            _set(job_id, video_id=record["video_id"], state="uploaded")
            return {"job_id": job_id, "video_id": record["video_id"], "url": f"https://youtu.be/{record['video_id']}"}
        if record.get("status") == "needs_attention":
            _set(job_id, error=record.get("error", ""))
            raise RuntimeError(f"Upload needs attention: {record.get('error', '')}")
    return {"job_id": job_id, "state": "uploading", "note": "still uploading; run status or publish again to resume (no duplicate)."}


def main() -> None:
    net_policy.install()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    for name in ("status", "import"):
        sub.add_parser(name).add_argument("job_id")
    pub = sub.add_parser("publish")
    pub.add_argument("job_id")
    pub.add_argument("--title", required=True)
    pub.add_argument("--description", default="")
    pub.add_argument("--privacy", choices=["private", "unlisted", "public"], default="private")
    pub.add_argument("--publish-at", default="")
    a = p.parse_args()
    if a.cmd == "check":
        out = check()
    elif a.cmd == "status":
        out = entry(a.job_id) or {"job_id": a.job_id, "state": "not handed off"}
    elif a.cmd == "import":
        out = import_job(a.job_id)
    else:
        out = publish(a.job_id, a.title, a.description, a.privacy, a.publish_at)
    print(json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
