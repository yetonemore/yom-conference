"""Telegram nudge — Phase 4 (D5a).

Optional, zero-integration, best-effort **outbound** notification: "round N
complete" + a link to the session. This is explicitly NOT the Telegram
inline-keyboard command plane for the Conference (that is out of v1 per brief
red line 5) — it only pushes a message, it never receives commands.

Design:
  * Disabled unless both CONFERENCE_TG_BOT_TOKEN and CONFERENCE_TG_CHAT_ID are
    set — `from_env()` returns a disabled instance otherwise, so the default
    build and the test suite never touch the network.
  * Stdlib `urllib` only (no httpx runtime dep); the blocking POST runs in a
    worker thread so the async request handler is not blocked.
  * Best-effort: any failure is swallowed and returns False. A missed nudge
    must never break the conference loop.
"""

from __future__ import annotations

import asyncio
import json
import os
import urllib.request
from typing import Optional

_API = "https://api.telegram.org/bot{token}/sendMessage"


class TelegramNudge:
    """One-way 'round complete' nudge to a Telegram chat. Best-effort."""

    def __init__(
        self,
        bot_token: str = "",
        chat_id: str = "",
        public_url: str = "",
        timeout: float = 5.0,
    ):
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.public_url = public_url.rstrip("/")
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> "TelegramNudge":
        """Build from env. Disabled unless bot token + chat id are both present."""
        return cls(
            bot_token=os.environ.get("CONFERENCE_TG_BOT_TOKEN", ""),
            chat_id=os.environ.get("CONFERENCE_TG_CHAT_ID", ""),
            public_url=os.environ.get("CONFERENCE_PUBLIC_URL", ""),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def session_link(self, session_id: str) -> str:
        return f"{self.public_url}/sessions/{session_id}" if self.public_url else ""

    def build_message(self, session_id: str, round_number: int) -> str:
        msg = f"Conference {session_id}: round {round_number} complete — your move."
        link = self.session_link(session_id)
        if link:
            msg += f"\n{link}"
        return msg

    def _post_sync(self, text: str) -> bool:
        url = _API.format(token=self.bot_token)
        data = json.dumps({"chat_id": self.chat_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return 200 <= resp.status < 300
        except Exception:
            return False

    async def notify_round_complete(self, session_id: str, round_number: int) -> bool:
        """Send the nudge off the event loop. Returns False if disabled/failed."""
        if not self.enabled:
            return False
        text = self.build_message(session_id, round_number)
        try:
            return await asyncio.to_thread(self._post_sync, text)
        except Exception:
            return False
