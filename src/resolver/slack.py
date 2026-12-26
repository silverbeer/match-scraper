"""The few Slack Web API calls the resolver makes, with the bot token (SB-2315).

Polling, not Socket Mode: the sb-agent app's one socket connection belongs to
sb-support (sb-agents namespace), and Slack spreads an app's events across all
its connections, so a second listener would steal half of sb-support's
messages. ``channels:history``, ``chat:write`` and ``reactions:write`` are
all this needs.
"""

from __future__ import annotations

from typing import Any

import httpx

API = "https://slack.com/api"


class SlackError(RuntimeError):
    pass


class Slack:
    def __init__(self, token: str, *, timeout: float = 15.0):
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = timeout

    def _call(self, method: str, **params: Any) -> dict[str, Any]:
        if method in ("chat.postMessage", "reactions.add"):
            response = httpx.post(
                f"{API}/{method}",
                headers=self._headers,
                json=params,
                timeout=self._timeout,
            )
        else:
            response = httpx.get(
                f"{API}/{method}",
                headers=self._headers,
                params=params,
                timeout=self._timeout,
            )
        response.raise_for_status()
        body = response.json()
        if not body.get("ok"):
            raise SlackError(f"{method}: {body.get('error')}")
        return body

    def history(self, channel: str, oldest: str) -> list[dict[str, Any]]:
        """Top-level messages after ``oldest``, oldest first."""
        body = self._call(
            "conversations.history", channel=channel, oldest=oldest, limit=100
        )
        return sorted(body.get("messages", []), key=lambda m: float(m["ts"]))

    def replies(self, channel: str, ts: str) -> list[dict[str, Any]]:
        """A thread's replies, the parent excluded, oldest first."""
        body = self._call("conversations.replies", channel=channel, ts=ts, limit=200)
        return [m for m in body.get("messages", []) if m["ts"] != ts]

    def post(self, channel: str, text: str, *, thread_ts: str | None = None) -> str:
        params: dict[str, Any] = {
            "channel": channel,
            "text": text,
            "unfurl_links": False,
        }
        if thread_ts:
            params["thread_ts"] = thread_ts
        return self._call("chat.postMessage", **params)["ts"]

    def react(self, channel: str, ts: str, name: str) -> None:
        """Add an emoji reaction; one already there is fine (SB-2320)."""
        try:
            self._call("reactions.add", channel=channel, timestamp=ts, name=name)
        except SlackError as exc:
            if "already_reacted" not in str(exc):
                raise
