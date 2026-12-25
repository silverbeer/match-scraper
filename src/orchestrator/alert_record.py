"""Alert records: every #sb-alerts message gets an ID a coding agent can open (SB-2313).

An alert used to be the whole story: a few lines in Slack, the rest in a pod
log that is gone after three more runs. To act on one, a person had to work out
which job sent it, find its pod, and re-derive the game keys from the text.

Now each alert (``kind="alert"``, never a notification) is saved as one small
JSON file on the agent-state PVC, and the Slack message ends with

    Investigate: /investigate-alert a-20261224-0802-3f1c

The project skill ``.claude/skills/investigate-alert`` loads the record (via
``scripts/alert-record.sh``) and the runbook for its kind. ``brief()`` renders
the same record as a self-contained prompt, so any agent — a Claude Code
session today, the Slack resolver later (SB-2315) — starts from one text.

The **fingerprint** names the problem, not the occurrence: the alert kind plus
its sorted subject keys (game keys, team names, an error class), with no
timestamp or count. The same problem on two nights has two IDs and one
fingerprint. SB-2314 files at most one Linear ticket per fingerprint.

The PVC is 64 Mi and shared with the journal and the assist feeds, so a record
keeps the message and a bounded context only, and records older than
``KEEP_DAYS`` are pruned on every write. Recording never raises: an alert that
cannot be saved still goes out, without the Investigate line.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import structlog
from pydantic import BaseModel, Field

logger = structlog.get_logger()

KEEP_DAYS = 60
# A runaway job must not fill the PVC: past this many, the oldest go first.
MAX_RECORDS = 500
# Bound each record: the message is already clamped to one Slack post.
_MAX_MESSAGE = 6000
_MAX_CONTEXT = 8000
# Beyond this, a fingerprint's key list is replaced by its hash.
_MAX_FINGERPRINT = 160

_ID = re.compile(r"^a-\d{8}-\d{4}-[0-9a-f]{4}$")
_SUBJECT_PREFIX = "[match-scraper-agent] "


class AlertRecord(BaseModel):
    """One alert as it was sent, plus what an investigator needs to start."""

    id: str = Field(..., description="a-YYYYMMDD-HHMM-xxxx, unique per alert")
    kind: str = Field(..., description="Alert kind slug, e.g. results-missing")
    fingerprint: str = Field(..., description="Stable identity of the problem")
    subject: str = Field(..., description="The alert's email subject line")
    created_at: datetime = Field(..., description="When it was sent (UTC)")
    message: str = Field("", description="The text posted to Slack")
    pod: str = Field("", description="Pod that sent it (its log has the detail)")
    job: str = Field("", description="Job that owns the pod")
    namespace: str = Field("match-scraper", description="Kubernetes namespace")
    context: dict[str, Any] = Field(
        default_factory=dict, description="Structured detail: keys, errors, names"
    )
    ticket: str = Field("", description="Linear ticket for it, if filed (SB-2314)")

    class Config:
        json_schema_extra = {
            "example": {
                "id": "a-20261224-0802-3f1c",
                "kind": "results-missing",
                "fingerprint": "results-missing:46959",
                "subject": "[match-scraper-agent] Official results not in MT",
                "created_at": "2026-12-24T03:40:12Z",
                "message": "⚠️ 1 official result(s) were not in MT ...",
                "pod": "match-scraper-completeness-29968060-cz4ck",
                "job": "match-scraper-completeness-29968060",
                "context": {"placeholder": ["46959"]},
            }
        }


def kind_for(subject: str) -> str:
    """``[match-scraper-agent] Official results not in MT`` → ``official-results-not-in-mt``."""
    text = subject.removeprefix(_SUBJECT_PREFIX).lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-") or "alert"


def fingerprint(kind: str, keys: Iterable[Any] = ()) -> str:
    """The problem's identity: kind plus its sorted, de-duplicated subject keys.

    No keys means the kind alone is the problem ("MT status unreadable"). A
    long key list is hashed so the fingerprint stays one short token.
    """
    parts = sorted({str(k).strip() for k in keys if str(k).strip()})
    if not parts:
        return kind
    joined = ",".join(parts)
    if len(kind) + 1 + len(joined) > _MAX_FINGERPRINT:
        digest = hashlib.sha1(joined.encode()).hexdigest()[:12]
        return f"{kind}:{len(parts)}keys:{digest}"
    return f"{kind}:{joined}"


def new_id(now: datetime, fp: str) -> str:
    """``a-YYYYMMDD-HHMM-xxxx``: sortable by time, short enough to type."""
    stamp = now.astimezone(UTC)
    salt = hashlib.sha1(f"{fp}|{stamp.isoformat()}|{os.getpid()}".encode())
    return f"a-{stamp:%Y%m%d-%H%M}-{salt.hexdigest()[:4]}"


def valid_id(alert_id: str) -> bool:
    return bool(_ID.match(alert_id))


def _pod_and_job() -> tuple[str, str]:
    # Kubernetes sets HOSTNAME to the pod name: <job>-<5 chars>.
    pod = os.environ.get("HOSTNAME", "")
    job = pod.rsplit("-", 1)[0] if pod.count("-") >= 2 else ""
    return pod, job


def _bounded(context: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps(context, default=str)
    if len(text) <= _MAX_CONTEXT:
        return json.loads(text)
    return {"truncated": True, "json": text[:_MAX_CONTEXT]}


def build(
    *,
    subject: str,
    message: str,
    kind: str | None = None,
    keys: Iterable[Any] = (),
    context: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> AlertRecord:
    now = now or datetime.now(tz=UTC)
    kind = kind or kind_for(subject)
    fp = fingerprint(kind, keys)
    pod, job = _pod_and_job()
    return AlertRecord(
        id=new_id(now, fp),
        kind=kind,
        fingerprint=fp,
        subject=subject,
        created_at=now,
        message=message[:_MAX_MESSAGE],
        pod=pod,
        job=job,
        namespace=os.environ.get("POD_NAMESPACE", "match-scraper"),
        context=_bounded(context or {}),
    )


def save(directory: str | Path, record: AlertRecord) -> bool:
    """Write the record and prune old ones. Never raises.

    The directory is created only inside an existing parent: a job without
    the agent-state PVC mounted would otherwise save into the container's
    throwaway filesystem and print an ID nobody can open.
    """
    try:
        root = Path(directory)
        if not root.parent.is_dir():
            logger.info("alert_record.no_volume", path=str(root))
            return False
        root.mkdir(exist_ok=True)
        path = root / f"{record.id}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(record.model_dump_json(indent=1))
        tmp.replace(path)
        _prune(root, record.created_at)
        logger.info("alert_record.saved", id=record.id, fingerprint=record.fingerprint)
        return True
    except Exception as exc:
        logger.warning("alert_record.save_failed", error=str(exc))
        return False


def _prune(root: Path, now: datetime) -> None:
    cutoff = f"a-{(now - timedelta(days=KEEP_DAYS)).astimezone(UTC):%Y%m%d}"
    files = sorted(root.glob("a-*.json"))  # IDs sort by time
    for i, path in enumerate(files):
        if path.name < cutoff or i < len(files) - MAX_RECORDS:
            path.unlink(missing_ok=True)


def load(directory: str | Path, alert_id: str) -> AlertRecord | None:
    if not valid_id(alert_id):
        return None
    path = Path(directory) / f"{alert_id}.json"
    try:
        return AlertRecord.model_validate_json(path.read_text())
    except (OSError, ValueError):
        return None


def list_records(directory: str | Path, *, days: int = 7) -> list[AlertRecord]:
    """Records from the last ``days`` days, newest first."""
    root = Path(directory)
    if not root.is_dir():
        return []
    cutoff = datetime.now(tz=UTC) - timedelta(days=days)
    out: list[AlertRecord] = []
    for path in sorted(root.glob("a-*.json"), reverse=True):
        try:
            record = AlertRecord.model_validate_json(path.read_text())
        except (OSError, ValueError):
            continue
        if record.created_at >= cutoff:
            out.append(record)
    return out


def marker(fingerprint: str) -> str:
    """Plain-text dedup key for a Linear ticket: markdown cannot alter it (SB-2314)."""
    return "alert-fp-" + hashlib.sha1(fingerprint.encode()).hexdigest()[:16]


def investigate_line(alert_id: str) -> str:
    """MarkdownV2 footer for the alert. Code spans need no escaping inside."""
    return f"Investigate: `/investigate-alert {alert_id}`"


def brief(record: AlertRecord, *, also_seen: list[AlertRecord] | None = None) -> str:
    """A self-contained markdown prompt for any coding agent.

    It says what fired, where its evidence is, which runbook applies, and the
    rules: read first, prod writes only after a dry run and a person's yes.
    """
    lines = [
        f"# Investigate match-scraper alert {record.id}",
        "",
        f"- **Kind:** `{record.kind}` — runbook section `{record.kind}` in "
        "`.claude/skills/investigate-alert/SKILL.md` (fallback: `generic`)",
        f"- **Fingerprint:** `{record.fingerprint}`",
        f"- **Sent:** {record.created_at.astimezone(UTC):%Y-%m-%d %H:%M} UTC",
        f"- **Subject:** {record.subject}",
    ]
    if record.pod:
        lines += [
            f"- **Pod:** `{record.pod}` (job `{record.job}`), namespace "
            f"`{record.namespace}`",
            "",
            "Pod log (kept for the job's last 3 runs only):",
            "",
            "```bash",
            f"command kubectl --context rancher-desktop -n {record.namespace} "
            f"logs {record.pod}",
            "```",
        ]
    if also_seen:
        dates = ", ".join(f"{r.created_at:%d %b}" for r in also_seen[:10])
        lines += [
            "",
            f"**Seen before** with the same fingerprint ({len(also_seen)}): {dates}. "
            "A repeat means the last fix did not hold.",
        ]
    lines += ["", "## What was posted", "", "```", record.message.strip(), "```"]
    if record.context:
        lines += [
            "",
            "## Context",
            "",
            "```json",
            json.dumps(record.context, indent=1, default=str),
            "```",
        ]
    lines += [
        "",
        "## Rules",
        "",
        "1. Investigate read-only first: pod log, read-only DB, the official feed.",
        "2. End with a diagnosis and **one** proposed action, as an exact command.",
        "3. Any write to prod (MT data, a backfill with --submit, an alias) runs "
        "as a dry run first and only after a person says yes.",
        (
            f"4. The fix is tracked in {record.ticket}; work there."
            if record.ticket
            else "4. If the fix is code, offer to file a Linear ticket. Search "
            f"Linear for `{marker(record.fingerprint)}` first and comment on a "
            "ticket that has it; a new ticket carries it in its body."
        ),
    ]
    return "\n".join(lines)
