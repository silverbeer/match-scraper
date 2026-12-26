"""The resolver's poll: new alerts get a diagnosis, replies steer it (SB-2315).

Each poll:

1. Reads #sb-alerts for top-level messages newer than the cursor. One that
   carries ``/investigate-alert <id>`` gets a read-only diagnosis, posted in
   its thread with one proposed command.
2. Reads the replies of every thread it diagnosed. Only allowed people count:

   - ``approve`` (or ``go``, ``yes``) runs the proposed command, if the
     allowlist in ``actions`` permits it, and posts the result;
   - ``reject`` (``no``, ``stop``) closes the thread;
   - ``ticket`` files the alert's Linear ticket, never a duplicate (SB-2314);
   - anything else is steering: the diagnosis runs again with the reply.

The first poll only sets the cursor: alerts sent while the resolver was not
running are not diagnosed in a burst.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import structlog

from src.resolver.actions import Approved
from src.resolver.state import Diagnosis, ResolverState, Thread

logger = structlog.get_logger()

ALERT = re.compile(r"/investigate-alert (a-\d{8}-\d{4}-[0-9a-f]{4})")
_APPROVE = frozenset({"approve", "approved", "go", "yes", "run it", "do it"})
_REJECT = frozenset({"reject", "no", "stop", "ignore", "close"})
_TICKET = frozenset({"ticket", "ticket it", "file a ticket"})
_KIND = {
    "none": "",
    "read-only": "read-only",
    "dry-run": "dry run",
    "writes-prod": "*writes prod*",
}


@dataclass
class Deps:
    """Everything the poll touches outside itself, so tests can fake it."""

    slack: Any
    channel: str
    allowed_users: frozenset[str]
    brief: Callable[[str], str]
    diagnose: Callable[[str, list[str]], Diagnosis]
    allowed: Callable[[str], Approved | None]
    run: Callable[[Approved], tuple[int, str]]
    ticket: Callable[[str], str]
    now: Callable[[], float] = time.time


def _esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def format_diagnosis(alert_id: str, d: Diagnosis, approved: Approved | None) -> str:
    lines = [
        f"🔎 *Diagnosis* of `{alert_id}` _(${d.cost_usd:.2f})_",
        f"*What happened:* {_esc(d.what_happened)}",
        f"*Why:* {_esc(d.why)}",
    ]
    cmd = d.action.command.strip()
    if cmd:
        kind = _KIND.get(d.action.kind, d.action.kind)
        lines.append(f"*Proposed:* `{_esc(cmd)}`" + (f" ({kind})" if kind else ""))
    else:
        lines.append("*Proposed:* nothing to run")
    if d.question:
        lines.append(f"*Needs you:* {_esc(d.question)}")
    options = ["`reject`", "`ticket`", "or reply to steer me"]
    if cmd and approved:
        options.insert(0, f"`approve` to {approved.label}")
    elif cmd:
        lines.append(
            "_Not a command I'm allowed to run: run it yourself if you agree._"
        )
    lines.append("Reply here: " + " · ".join(options))
    return "\n".join(lines)


def tick(state: ResolverState, deps: Deps) -> None:
    """One poll. Errors in one thread are posted there and never stop the rest."""
    if not state.cursor:
        state.cursor = f"{deps.now():.6f}"
        logger.info("resolver.started", cursor=state.cursor)
        return

    for message in deps.slack.history(deps.channel, state.cursor):
        state.cursor = message["ts"]
        match = ALERT.search(message.get("text", ""))
        if not match or message["ts"] in state.threads:
            continue
        thread = Thread(alert_id=match.group(1))
        state.threads[message["ts"]] = thread
        thread.seen = message["ts"]
        _diagnose(message["ts"], thread, deps)

    for ts, thread in list(state.threads.items()):
        if thread.status in ("running", "rejected"):
            continue
        for reply in deps.slack.replies(deps.channel, ts):
            if float(reply["ts"]) <= float(thread.seen):
                continue
            thread.seen = reply["ts"]
            if reply.get("bot_id") or reply.get("user") not in deps.allowed_users:
                continue
            _heard(deps, reply["ts"])
            _reply(ts, thread, reply.get("text", ""), deps)
            if thread.status == "rejected":
                break


def _heard(deps: Deps, ts: str) -> None:
    """👀 on a reply the resolver will act on. Best-effort (SB-2320)."""
    try:
        deps.slack.react(deps.channel, ts, "eyes")
    except Exception as exc:  # noqa: BLE001 - a reaction is never worth a stop
        logger.warning("resolver.react_failed", ts=ts, error=str(exc)[:200])


def _post(deps: Deps, ts: str, text: str) -> None:
    deps.slack.post(deps.channel, text, thread_ts=ts)


def _diagnose(ts: str, thread: Thread, deps: Deps) -> None:
    _post(deps, ts, f"🔎 Investigating `{thread.alert_id}` (read-only)…")
    try:
        diagnosis = deps.diagnose(deps.brief(thread.alert_id), thread.notes)
    except Exception as exc:
        thread.status = "failed"
        logger.warning(
            "resolver.diagnosis_failed", alert=thread.alert_id, error=str(exc)
        )
        _post(deps, ts, f"⚠️ Diagnosis failed: {_esc(str(exc)[:300])}\nReply to retry.")
        return
    thread.diagnosis = diagnosis
    thread.status = "proposed"
    approved = (
        deps.allowed(diagnosis.action.command) if diagnosis.action.command else None
    )
    _post(deps, ts, format_diagnosis(thread.alert_id, diagnosis, approved))


def _reply(ts: str, thread: Thread, text: str, deps: Deps) -> None:
    said = re.sub(r"<@[^>]+>", "", text).strip().lower().rstrip(".!")
    if said in _REJECT:
        thread.status = "rejected"
        _post(deps, ts, "👍 Closed. Nothing was run.")
    elif said in _TICKET:
        try:
            thread.ticket = deps.ticket(thread.alert_id)
            _post(deps, ts, f"🎫 {thread.ticket}")
        except Exception as exc:
            _post(deps, ts, f"⚠️ Could not file the ticket: {_esc(str(exc)[:300])}")
    elif said in _APPROVE:
        _approve(ts, thread, deps)
    else:
        thread.notes.append(text.strip()[:1000])
        _diagnose(ts, thread, deps)


def _approve(ts: str, thread: Thread, deps: Deps) -> None:
    d = thread.diagnosis
    command = d.action.command.strip() if d and thread.status == "proposed" else ""
    if not command:
        _post(deps, ts, "Nothing proposed to run.")
        return
    approved = deps.allowed(command)
    if approved is None:
        _post(
            deps, ts, "Not a command I'm allowed to run: run it yourself if you agree."
        )
        return
    thread.status = "running"
    _post(deps, ts, f"▶️ Running `{_esc(command)}`")
    code, output = deps.run(approved)
    thread.status = "done" if code == 0 else "failed"
    icon = "✅" if code == 0 else "❌"
    body = f"\n```{_esc(output)}```" if output else ""
    _post(deps, ts, f"{icon} Exit {code}.{body}")
    logger.info("resolver.ran", alert=thread.alert_id, command=command, code=code)
