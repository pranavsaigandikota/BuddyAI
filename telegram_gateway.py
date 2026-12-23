"""Opt-in Telegram messaging gateway for BuddyAI, strictly whitelisted by Telegram user ID.

Disabled by default. Enable by setting ``TELEGRAM_BOT_TOKEN`` and ``TELEGRAM_ALLOWED_USER_IDS``
(comma-separated numeric Telegram user IDs).
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Callable

import httpx

import net_policy
from safety_gate import gate

log = logging.getLogger("jarvis.telegram")


def parse_allowed_ids(raw: str | None = None) -> set[int]:
    val = raw if raw is not None else os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "")
    out: set[int] = set()
    for part in val.split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out


class TelegramGateway:
    def __init__(
        self,
        bot_token: str | None = None,
        allowed_user_ids: set[int] | None = None,
        on_message: Callable[[str, int], None] | None = None,
    ) -> None:
        self.bot_token = (bot_token or os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
        self.allowed_ids = allowed_user_ids if allowed_user_ids is not None else parse_allowed_ids()
        self.on_message = on_message
        self._offset = 0
        self._running = False

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.allowed_ids)

    def is_authorized(self, user_id: int | None) -> bool:
        return user_id is not None and int(user_id) in self.allowed_ids

    async def handle_update(self, update: dict[str, Any]) -> str | None:
        msg = update.get("message") or {}
        sender = msg.get("from") or {}
        uid = sender.get("id")
        text = (msg.get("text") or "").strip()
        if not self.is_authorized(uid):
            log.warning("Telegram update from non-whitelisted user_id=%s ignored", uid)
            return "unauthorized"
        if not text:
            return None

        if text.startswith("/status"):
            pending = gate.list_pending()
            return f"BuddyAI online. Pending approvals: {len(pending)}"
        if text.startswith("/approve "):
            req_id = text.split(None, 1)[1].strip()
            ok = gate.resolve_approval(req_id, True, decided_by=f"telegram:{uid}")
            return f"Approved {req_id}" if ok else f"No pending approval {req_id}"
        if text.startswith("/deny "):
            req_id = text.split(None, 1)[1].strip()
            ok = gate.resolve_approval(req_id, False, decided_by=f"telegram:{uid}")
            return f"Denied {req_id}" if ok else f"No pending approval {req_id}"

        if self.on_message:
            self.on_message(text, int(uid))
        return "forwarded"

    async def send_reply(self, chat_id: int, text: str) -> None:
        if not self.bot_token or not self.is_authorized(chat_id):
            return
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        async with httpx.AsyncClient(timeout=15.0) as client:
            await client.post(url, json={"chat_id": chat_id, "text": text[:4000]})

    async def poll_loop(self) -> None:
        if not self.enabled:
            log.info("Telegram gateway disabled (missing token or TELEGRAM_ALLOWED_USER_IDS)")
            return
        if net_policy.refuse("Telegram"):
            log.info("Telegram gateway not started: Buddy is offline")
            return
        self._running = True
        url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates"
        async with httpx.AsyncClient(timeout=35.0) as client:
            while self._running and not net_policy.offline():
                try:
                    r = await client.get(url, params={"offset": self._offset, "timeout": 25})
                    data = r.json()
                    for upd in data.get("result", []):
                        self._offset = max(self._offset, int(upd["update_id"]) + 1)
                        reply = await self.handle_update(upd)
                        chat_id = (upd.get("message") or {}).get("chat", {}).get("id")
                        if reply and reply not in ("forwarded", "unauthorized") and chat_id:
                            await self.send_reply(int(chat_id), reply)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    log.warning("Telegram poll error: %s", e)
                    await asyncio.sleep(3.0)

    def stop(self) -> None:
        self._running = False
