"""One Linear ticket per code-shaped problem, never two (SB-2314).

Phase 2 of alert automation. An alert record (SB-2313) whose problem needs
code or infrastructure work, not a person's judgement, gets a Linear ticket
whose body is the record's investigation brief. The alert then says which:

    Ticket: SB-2401 (new) · SB-2401 (seen again) · SB-2401 (reopened)

**Never a duplicate** is the requirement, so Linear is the source of truth,
not the PVC (which a Rancher Desktop reset wipes):

- Every ticket's description carries a marker, ``alert-fp-<16 hex>``: a hash
  of the ticket fingerprint, plain alphanumerics so Linear's markdown
  handling cannot alter it. Before filing, Linear is searched for it, in
  every state, archived included.
- Open match → comment (at most once a day) instead of filing.
- Completed within ``REOPEN_DAYS`` → reopen to Todo: the fix did not hold.
- Completed longer ago → comment only; canceled or duplicate → nothing: a
  person already decided.
- Nothing found → file. The local ledger (``alert-tickets.json``) remembers
  what this cluster filed, for the seconds Linear's search lags a create.
- **If the search fails, nothing is filed.** A missed ticket is filed the
  next time the alert fires; a duplicate cannot be taken back.

Which alerts are code-shaped, and after how many repeats, is ``ticket_plan``.
Judgement calls (a result on the placeholder date, a score a person set, a
team alias) never become tickets: the digest lists them for a person.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import structlog
from pydantic import BaseModel, Field

from src.orchestrator.alert_record import AlertRecord, brief, marker

logger = structlog.get_logger()

LINEAR_URL = "https://api.linear.app/graphql"
REOPEN_DAYS = 30
_TIMEOUT = 10.0
_OPEN_TYPES = frozenset({"triage", "backlog", "unstarted", "started"})
_DECIDED_TYPES = frozenset({"canceled", "duplicate"})


class TicketPlan(BaseModel):
    """A record that warrants a ticket: under what identity and title."""

    fingerprint: str = Field(..., description="The problem the ticket is about")
    title: str = Field(..., description="Ticket title")
    why: str = Field(..., description="Why this alert is code-shaped")

    @property
    def marker(self) -> str:
        return marker(self.fingerprint)


class TicketOutcome(BaseModel):
    """What filing did, for the alert's Ticket line and the record."""

    action: Literal["filed", "commented", "reopened", "seen", "decided"] = Field(
        ...,
        description="filed new; commented/seen on open; reopened; decided = closed by a person",
    )
    identifier: str = Field(..., description="SB-1234")
    url: str = Field("", description="Linear URL")


# --- Which alerts are code-shaped -----------------------------------------------


def _count(history: list[AlertRecord], fp: str, since: datetime) -> int:
    return sum(
        1
        for r in history
        if r.created_at >= since and (p := ticket_plan(r)) and p.fingerprint == fp
    )


def ticket_plan(record: AlertRecord) -> TicketPlan | None:
    """The ticket this record would be about, before counting repeats; else None."""
    kind, ctx = record.kind, record.context
    if kind == "run-failed":
        phase = ctx.get("phase") or "run"
        target = ctx.get("target") or "all targets"
        return TicketPlan(
            fingerprint=f"run-failed:{phase}",
            title=f"Scrape run failed in {phase} ({target})",
            why="the scheduled scrape run died",
        )
    if kind == "results-missing" and ctx.get("repeats"):
        keys = sorted(str(k) for k in ctx["repeats"])
        shown = ", ".join(keys[:5]) + (f" +{len(keys) - 5}" if len(keys) > 5 else "")
        return TicketPlan(
            fingerprint=f"results-not-landing:{','.join(keys)}",
            title=f"Official results sent but not landing in MT: {shown}",
            why="results were sent on two nights and MT still lacks them",
        )
    if kind == "run-needs-attention":
        keys = set(_keys(record))
        if "publish-error" in keys:
            return TicketPlan(
                fingerprint="run-publish-error",
                title="Scrape runs keep failing to publish to RabbitMQ",
                why="publishing failed on repeated runs",
            )
        if "mt-status" in keys:
            return TicketPlan(
                fingerprint="run-mt-status",
                title="MT match-summary keeps failing for the scrape planner",
                why="MT status was unreadable on repeated runs",
            )
        return None  # rejected team names: an alias, a person's call
    if kind in _PERSISTENT_KINDS:
        return TicketPlan(
            fingerprint=kind,
            title=_PERSISTENT_KINDS[kind],
            why="the job failed on repeated runs",
        )
    return None


_PERSISTENT_KINDS = {
    "completeness-failed": "Completeness backfill keeps refusing to run",
    "fixtures-failed": "Fixtures backfill keeps refusing to run",
    "reconcile-failed": "Reconcile keeps refusing to run",
    "digest-failed": "Scores digest keeps failing to read MT",
    "schedule-watch-failing": "Schedule release watch keeps failing",
    "watchdog-stale": "Scheduled scrape runs stopped succeeding",
}

# How many alerts with one ticket fingerprint, within how long, before a
# ticket: a single blip is the next run's to fix, not a person's.
_THRESHOLDS: dict[str, tuple[int, timedelta]] = {
    "run-failed:pipeline": (1, timedelta(days=1)),  # an exception: code
    "run-failed": (2, timedelta(days=1)),  # MT or the feed was down
    "results-not-landing": (1, timedelta(days=1)),  # already a second night
    "run-publish-error": (2, timedelta(days=1)),
    "run-mt-status": (3, timedelta(days=1)),  # the cold-start 500 is routine
    "watchdog-stale": (1, timedelta(days=1)),
}
_DEFAULT_THRESHOLD = (2, timedelta(days=7))


def _keys(record: AlertRecord) -> list[str]:
    _, _, rest = record.fingerprint.partition(":")
    return rest.split(",") if rest else []


def _threshold(fp: str) -> tuple[int, timedelta]:
    if fp in _THRESHOLDS:
        return _THRESHOLDS[fp]
    return _THRESHOLDS.get(fp.split(":")[0], _DEFAULT_THRESHOLD)


def due(record: AlertRecord, history: list[AlertRecord]) -> TicketPlan | None:
    """The record's ticket plan, if it has repeated enough to warrant one.

    ``history`` is the saved records, which may or may not include this one.
    """
    plan = ticket_plan(record)
    if plan is None:
        return None
    needed, window = _threshold(plan.fingerprint)
    others = [r for r in history if r.id != record.id]
    seen = 1 + _count(others, plan.fingerprint, record.created_at - window)
    return plan if seen >= needed else None


# --- Linear ----------------------------------------------------------------------


class LinearError(RuntimeError):
    pass


Transport = Callable[[str, dict[str, Any]], dict[str, Any]]


def http_transport(api_key: str) -> Transport:
    def call(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        response = httpx.post(
            LINEAR_URL,
            json={"query": query, "variables": variables},
            headers={"Authorization": api_key, "Content-Type": "application/json"},
            timeout=_TIMEOUT,
        )
        response.raise_for_status()
        body = response.json()
        if body.get("errors"):
            raise LinearError(str(body["errors"])[:300])
        return body["data"]

    return call


_SEARCH = """
query($marker: String!) {
  issues(filter: {description: {contains: $marker}}, includeArchived: true, first: 10) {
    nodes { id identifier url completedAt createdAt state { type } }
  }
}"""
_TEAM = """
query($key: String!, $labels: [String!]) {
  viewer { id }
  teams(filter: {key: {eq: $key}}) { nodes { id states { nodes { id name type } } } }
  issueLabels(filter: {name: {in: $labels}}) { nodes { id name team { key } } }
}"""
_CREATE = """
mutation($input: IssueCreateInput!) {
  issueCreate(input: $input) { success issue { id identifier url } }
}"""
_COMMENT = """
mutation($id: String!, $body: String!) {
  commentCreate(input: {issueId: $id, body: $body}) { success }
}"""
_REOPEN = """
mutation($id: String!, $state: String!) {
  issueUpdate(id: $id, input: {stateId: $state}) { success }
}"""
_ISSUE = """
query($id: String!) {
  issue(id: $id) { id identifier url completedAt createdAt state { type } }
}"""


class TicketSettings(BaseModel):
    team_key: str = "SB"
    labels: list[str] = Field(
        default_factory=lambda: ["MS", "bug", "adhoc", "driven:human", "alert"]
    )
    estimate: int = 2


class Ledger:
    """What this cluster filed: marker → ticket, and the last comment day.

    A cache for Linear's search lag, never the authority. Unreadable reads
    as empty; a write failure is logged.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        try:
            self.data: dict[str, dict[str, str]] = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str) -> dict[str, str]:
        return self.data.get(key, {})

    def put(self, key: str, **fields: str) -> None:
        self.data[key] = {**self.get(key), **fields}
        try:
            if not self.path.parent.is_dir():
                return
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
            tmp.replace(self.path)
        except OSError as exc:
            logger.warning("alert_tickets.ledger_write_failed", error=str(exc))


def _body(record: AlertRecord, plan: TicketPlan) -> str:
    return "\n".join(
        [
            f"Filed automatically from match-scraper alert `{record.id}`: {plan.why}.",
            "",
            "Investigate with `/investigate-alert "
            f"{record.id}` in a Claude Code session in match-scraper, or read the "
            "brief below.",
            "",
            brief(record),
            "",
            "---",
            f"Ticket fingerprint: `{plan.fingerprint}`",
            "",
            f"{plan.marker} (alert automation dedup key: keep this line; one "
            "ticket per key, SB-2314)",
        ]
    )


def _pick(nodes: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Of the tickets carrying the marker: an open one, else the newest."""
    if not nodes:
        return None
    open_ = [n for n in nodes if n["state"]["type"] in _OPEN_TYPES]
    pool = open_ or nodes
    return max(pool, key=lambda n: n.get("createdAt") or "")


def file_or_update(
    record: AlertRecord,
    plan: TicketPlan,
    *,
    transport: Transport,
    ledger: Ledger,
    settings: TicketSettings | None = None,
    today: date | None = None,
) -> TicketOutcome | None:
    """Make Linear hold exactly one ticket for ``plan``; say what was done.

    Returns None when Linear could not be asked: nothing is filed then.
    """
    settings = settings or TicketSettings()
    today = today or datetime.now(tz=UTC).date()
    key = plan.marker
    try:
        found = _pick(transport(_SEARCH, {"marker": key})["issues"]["nodes"])
        if found is None and ledger.get(key).get("id"):
            # Filed moments ago; Linear's search has not caught up.
            found = transport(_ISSUE, {"id": ledger.get(key)["id"]})["issue"]
        if found is None:
            return _create(record, plan, transport, ledger, settings, today)
        return _update(record, found, transport, ledger, settings, today, key)
    except Exception as exc:  # network, auth, schema: never a guess
        logger.warning("alert_tickets.linear_failed", error=str(exc)[:300], marker=key)
        return None


def _team(
    transport: Transport, settings: TicketSettings
) -> tuple[str, str, dict[str, str], list[str]]:
    data = transport(_TEAM, {"key": settings.team_key, "labels": settings.labels})
    team = data["teams"]["nodes"][0]
    states = {s["type"]: s["id"] for s in team["states"]["nodes"]}
    states |= {s["name"]: s["id"] for s in team["states"]["nodes"]}
    labels = [
        lab["id"]
        for lab in data["issueLabels"]["nodes"]
        if lab["team"] is None or lab["team"]["key"] == settings.team_key
    ]
    return data["viewer"]["id"], team["id"], states, labels


def _create(record, plan, transport, ledger, settings, today) -> TicketOutcome:
    viewer, team_id, states, labels = _team(transport, settings)
    issue = transport(
        _CREATE,
        {
            "input": {
                "teamId": team_id,
                "title": f"[alert] {plan.title}",
                "description": _body(record, plan),
                "assigneeId": viewer,
                "labelIds": labels,
                "estimate": settings.estimate,
                "stateId": states.get("Todo") or states.get("unstarted"),
            }
        },
    )["issueCreate"]["issue"]
    ledger.put(
        plan.marker,
        id=issue["id"],
        identifier=issue["identifier"],
        commented=today.isoformat(),
    )
    logger.info(
        "alert_tickets.filed", ticket=issue["identifier"], fingerprint=plan.fingerprint
    )
    return TicketOutcome(
        action="filed", identifier=issue["identifier"], url=issue["url"]
    )


def _update(record, found, transport, ledger, settings, today, key) -> TicketOutcome:
    ident, url, kind = found["identifier"], found.get("url", ""), found["state"]["type"]
    ledger.put(key, id=found["id"], identifier=ident)
    if kind in _DECIDED_TYPES:
        return TicketOutcome(action="decided", identifier=ident, url=url)

    completed = found.get("completedAt")
    recent = bool(completed) and datetime.fromisoformat(
        completed.replace("Z", "+00:00")
    ).date() >= today - timedelta(days=REOPEN_DAYS)
    if kind == "completed" and recent:
        _, _, states, _ = _team(transport, settings)
        transport(
            _REOPEN,
            {"id": found["id"], "state": states.get("Todo") or states["unstarted"]},
        )
        transport(
            _COMMENT,
            {
                "id": found["id"],
                "body": f"Came back after the fix: alert `{record.id}` "
                f"({record.created_at:%Y-%m-%d %H:%M} UTC). Reopened automatically.",
            },
        )
        ledger.put(key, commented=today.isoformat())
        logger.info("alert_tickets.reopened", ticket=ident)
        return TicketOutcome(action="reopened", identifier=ident, url=url)

    if ledger.get(key).get("commented") == today.isoformat():
        return TicketOutcome(action="seen", identifier=ident, url=url)
    note = "Seen again" if kind in _OPEN_TYPES else "Seen again after this was closed"
    transport(
        _COMMENT,
        {
            "id": found["id"],
            "body": f"{note}: alert `{record.id}` ({record.created_at:%Y-%m-%d %H:%M} UTC).",
        },
    )
    ledger.put(key, commented=today.isoformat())
    return TicketOutcome(action="commented", identifier=ident, url=url)


_LINE = {
    "filed": "new ticket",
    "commented": "seen again",
    "seen": "seen again",
    "reopened": "reopened, the fix did not hold",
    "decided": "closed by a person, not reopened",
}


def ticket_line(outcome: TicketOutcome) -> str:
    """MarkdownV2 footer naming the ticket."""
    from telegram_notify import escape

    label = escape(outcome.identifier)
    link = f"[{label}]({outcome.url})" if outcome.url else label
    return f"Ticket: {link} \\({escape(_LINE[outcome.action])}\\)"
