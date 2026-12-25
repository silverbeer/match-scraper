"""``alert-resolver``: diagnose #sb-alerts alerts in their Slack threads (SB-2315).

Runs on the mac mini, where the investigation tools are (kubectl, the mt
CLI, Claude Code), as a launchd agent; see ``ops/alert-resolver/``.

Environment (injected by ``op run`` from ``ops/alert-resolver/env.op``):

    SLACK_BOT_TOKEN          the sb-agent bot (xoxb-)
    CLAUDE_CODE_OAUTH_TOKEN  for the headless diagnosis runs
    LINEAR_API_KEY           for "ticket" replies
    RESOLVER_CHANNEL         default #sb-alerts (C0CDUDR6N6N)
    RESOLVER_USERS           Slack user IDs whose replies count, comma-separated
    RESOLVER_MODEL           default claude-sonnet-5-5
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Annotated

import typer

from src.resolver import actions, diagnose
from src.resolver.loop import Deps, tick
from src.resolver.state import ResolverState

app = typer.Typer(name="alert-resolver", no_args_is_help=True)

REPO = Path(__file__).resolve().parents[2]
STATE_DIR = Path(
    os.environ.get("RESOLVER_STATE_DIR", "~/.local/state/alert-resolver")
).expanduser()


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _record_cmd(*args: str) -> str:
    done = subprocess.run(
        [str(REPO / "scripts" / "alert-record.sh"), *args],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"alert-record.sh {' '.join(args)}: {done.stdout[-300:]}{done.stderr[-300:]}"
        )
    return done.stdout


def _ticket(alert_id: str) -> str:
    from src.orchestrator import alert_tickets
    from src.orchestrator.alert_record import AlertRecord

    key = _env("LINEAR_API_KEY")
    if not key:
        raise RuntimeError("LINEAR_API_KEY is not set")
    record = AlertRecord.model_validate_json(_record_cmd("show", alert_id))
    plan = alert_tickets.ticket_plan(record) or alert_tickets.TicketPlan(
        fingerprint=record.fingerprint,
        title=f"{record.subject.removeprefix('[match-scraper-agent] ')} ({record.fingerprint})"[
            :120
        ],
        why="a person asked for a ticket in the alert's Slack thread",
    )
    outcome = alert_tickets.file_or_update(
        record,
        plan,
        transport=alert_tickets.http_transport(key),
        ledger=alert_tickets.Ledger(STATE_DIR / "alert-tickets.json"),
    )
    if outcome is None:
        raise RuntimeError("Linear could not be searched, so nothing was filed")
    link = (
        f"<{outcome.url}|{outcome.identifier}>" if outcome.url else outcome.identifier
    )
    return f"{link} ({alert_tickets._LINE[outcome.action]})"


def _deps() -> Deps:
    from src.resolver.slack import Slack

    token = _env("SLACK_BOT_TOKEN")
    if not token:
        raise typer.BadParameter("SLACK_BOT_TOKEN is not set")
    users = frozenset(u for u in _env("RESOLVER_USERS", "U0CDSGDBKGW").split(",") if u)
    mt_backend = Path(
        _env("RESOLVER_MT_BACKEND", "~/gitrepos/missing-table/backend")
    ).expanduser()
    model = _env("RESOLVER_MODEL", "claude-sonnet-5-5")
    return Deps(
        slack=Slack(token),
        channel=_env("RESOLVER_CHANNEL", "C0CDUDR6N6N"),
        allowed_users=users,
        brief=lambda alert_id: _record_cmd("brief", alert_id),
        diagnose=lambda brief, notes: diagnose.diagnose(
            brief, repo=REPO, notes=notes, model=model
        ),
        allowed=lambda command: actions.allowed(command, mt_backend=mt_backend),
        run=actions.run,
        ticket=_ticket,
    )


@app.command()
def run(
    once: Annotated[bool, typer.Option(help="Poll once and exit")] = False,
    interval: Annotated[float, typer.Option(help="Seconds between polls")] = 60.0,
) -> None:
    """Poll #sb-alerts: diagnose new alerts, act on replies in their threads."""
    from src.orchestrator.logger import configure_logging

    configure_logging(json_output=False)
    deps = _deps()
    path = STATE_DIR / "state.json"
    while True:
        state = ResolverState.load(path)
        try:
            tick(state, deps)
        except Exception as exc:  # Slack down: try again next poll
            typer.echo(f"poll failed: {exc}", err=True)
        state.save(path)
        if once:
            return
        time.sleep(interval)


@app.command(name="diagnose")
def diagnose_one(alert_id: str) -> None:
    """Diagnose one alert and print it; posts nothing."""
    d = diagnose.diagnose(
        _record_cmd("brief", alert_id),
        repo=REPO,
        model=_env("RESOLVER_MODEL", "claude-sonnet-5-5"),
    )
    typer.echo(d.model_dump_json(indent=2))
