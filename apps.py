"""What the agents know about the user's everyday web apps: where to start, direct URLs, and read-only tips.

The planner gets the one-line list; a web agent gets the tips of the app it's currently on.
All of these run in the agents' own browser profile (signed in once by the user), read-only.
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

APPS: dict[str, dict] = {
    "gmail": {
        "host": r"mail\.google\.com",
        "url": "https://mail.google.com/mail/u/0/#inbox",
        "plan": "Gmail: inbox https://mail.google.com/mail/u/0/#inbox, search https://mail.google.com/mail/u/0/#search/<query> (e.g. is:unread newer_than:1d)",
        "tips": "Gmail is read-only for you. Search with the URL #search/<query> (operators: is:unread, from:, newer_than:2d, "
                "has:attachment). Open an email by clicking its subject, then read_page; go back with the back action. "
                "Never click Reply, Forward, Send, Archive, Delete or Mark as read.",
    },
    "calendar": {
        "host": r"calendar\.google\.com",
        "url": "https://calendar.google.com/calendar/r/day",
        "plan": "Google Calendar: today https://calendar.google.com/calendar/r/day, week /r/week, agenda /r/agenda, a date /r/day/YYYY/M/D",
        "tips": "Use the agenda view (https://calendar.google.com/calendar/r/agenda) and read_page to list events with times. "
                "Don't create, move, accept or decline events.",
    },
    "drive": {
        "host": r"drive\.google\.com",
        "url": "https://drive.google.com/drive/my-drive",
        "plan": "Google Drive: https://drive.google.com/drive/my-drive, search https://drive.google.com/drive/search?q=<words>, recent /drive/recent",
        "tips": "Search files with https://drive.google.com/drive/search?q=<words>. Open a file by double-clicking it. "
                "Never share, move, rename or delete files.",
    },
    "docs": {
        "host": r"docs\.google\.com",
        "url": "https://docs.google.com/document/u/0/",
        "plan": "Google Docs/Sheets/Slides: lists at https://docs.google.com/document/u/0/ (and /spreadsheets/u/0/, /presentation/u/0/)",
        "tips": "To read a Google Doc fast, use read_page; for a long doc scroll and read_page again. In Sheets read the "
                "visible cells from the screenshot or read_page. Don't edit, comment on or share documents.",
    },
    "youtube": {
        "host": r"youtube\.com",
        "url": "https://www.youtube.com",
        "plan": "YouTube: search https://www.youtube.com/results?search_query=<words>, subscriptions https://www.youtube.com/feed/subscriptions",
        "tips": "Search with https://www.youtube.com/results?search_query=<words>. Open only a YouTube watch or shorts URL. "
                "Don't like, subscribe, comment, or open a link that leaves YouTube. Report the watch URL; the local save "
                "uses that URL for the MP4 or MP3.",
    },
    "maps": {
        "host": r"google\.[a-z.]+/maps|maps\.google",
        "url": "https://www.google.com/maps",
        "plan": "Google Maps: places https://www.google.com/maps/search/<query>, directions "
                "https://www.google.com/maps/dir/?api=1&origin=<a>&destination=<b>&travelmode=driving|transit|walking",
        "tips": "Use the directions URL for travel times; the left panel lists routes with durations. For places, "
                "read_page gives ratings, hours and addresses.",
    },
}


def plan_lines() -> str:
    return "\n".join(f"- {a['plan']}" for a in APPS.values())


STRAY_SITES = re.compile(
    r"y2mate|savefrom|ssyoutube|ytmp3|yt1s|keepvid|clipconverter|notube|9xbuddy|savenow|mp3juices|flvto|y2meta",
    re.I,
)
NAV_REFUSAL = (
    "Refused: stay on Google search, Google Images, or YouTube. Don't open other links. "
    "Save a video from its YouTube URL, and save a picture from Google Images."
)


def navigation_block(url: str) -> str:
    """Block anything that is not Google, YouTube, or one of the user's Google apps."""
    raw = (url or "").strip()
    if not raw or raw.startswith("about:"):
        return ""
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    if STRAY_SITES.search(raw):
        return NAV_REFUSAL
    host = (urlparse(raw).hostname or "").lower().rstrip(".")
    if host in {"youtu.be", "youtube.com"} or host.endswith(".youtube.com"):
        return ""
    if host == "google.com" or host.endswith(".google.com") or re.search(r"(^|\.)google(?:\.[a-z]{2,})+$", host):
        return ""
    return NAV_REFUSAL


def tips_for(url: str) -> str:
    for a in APPS.values():
        if re.search(a["host"], url or "", re.I):
            return a["tips"]
    return ""
