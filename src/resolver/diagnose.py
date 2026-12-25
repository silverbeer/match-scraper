"""Diagnose one alert with a headless Claude Code run, read-only (SB-2315).

The run gets the alert's brief, the investigate-alert runbook and a tool
allowlist that can read but not change anything: the repo, alert records,
and ``kubectl get/describe/logs`` in the match-scraper namespace. It must end
with a structured ``Diagnosis``: what happened, why, one proposed command.
The resolver, not the model, decides whether that command may ever run.

``--setting-sources ""`` matters: without it the user's own settings, which
allow ``Bash`` wholesale, apply to the headless run too, and the allowlist
means nothing (seen 2026-12-25: a ``touch`` outside the list succeeded).
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import structlog

from src.resolver.state import Diagnosis

logger = structlog.get_logger()

KUBE = "kubectl --context rancher-desktop -n match-scraper"
READ_ONLY_TOOLS = [
    "Read",
    "Grep",
    "Glob",
    "Bash(scripts/alert-record.sh:*)",
    "Bash(.venv/bin/python scripts/feed_match.py:*)",
    f"Bash({KUBE} logs:*)",
    f"Bash({KUBE} get:*)",
    f"Bash({KUBE} describe:*)",
]

SCHEMA = {
    "type": "object",
    "properties": {
        "what_happened": {"type": "string"},
        "why": {"type": "string"},
        "action": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "kind": {"enum": ["none", "read-only", "dry-run", "writes-prod"]},
            },
            "required": ["command", "kind"],
        },
        "decider": {"enum": ["agent", "person"]},
        "question": {"type": "string"},
    },
    "required": ["what_happened", "why", "action", "decider", "question"],
}

Runner = Callable[[list[str], str, float], subprocess.CompletedProcess[str]]


def _run(argv: list[str], cwd: str, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
    )


def prompt(brief: str, notes: list[str]) -> str:
    lines = [
        "You are investigating a match-scraper production alert, read-only.",
        "Follow `.claude/skills/investigate-alert/SKILL.md` (read it first): its "
        "runbook section for this alert's kind says what to check.",
        "",
        "Tools: Read/Grep/Glob on this repo, `scripts/alert-record.sh`, "
        "`.venv/bin/python scripts/feed_match.py <game keys>` (the official feed's "
        "row for each key plus every fixture between the same teams), and "
        f"`{KUBE} get|describe|logs`. Use plain `kubectl`, not `command kubectl`. "
        "Nothing else will run: don't try.",
        "",
        "Finish with the structured output:",
        "- what_happened: one or two sentences, quoting the evidence (a log line, a row).",
        "- why: the cause, or your best hypothesis and what would confirm it.",
        "- action.command: exactly one command a person could run next, or '' if none. "
        "Prefer, in this order: nothing (the next run fixes it); a re-run of a "
        f"CronJob (`{KUBE} create job <name> --from=cronjob/<cronjob>`); "
        '`mt --env prod team alias add <team id> --alias "<name>" [--league Academy]`. '
        "Anything else: describe it in `question` instead.",
        "- action.kind: none | read-only | dry-run | writes-prod.",
        "- decider: agent if the action is safe and obvious, person if it is a judgement call.",
        "- question: what the person must decide, or ''.",
        "Be brief: this goes into a Slack thread.",
        "",
        brief,
    ]
    if notes:
        lines += ["", "## The person replied in the thread (newest last)", ""]
        lines += [f"- {n}" for n in notes]
        lines += ["", "Take their replies into account and give a new diagnosis."]
    return "\n".join(lines)


def diagnose(
    brief: str,
    *,
    repo: str | Path,
    notes: list[str] | None = None,
    model: str = "claude-sonnet-5-5",
    budget_usd: float = 1.0,
    timeout: float = 600.0,
    runner: Runner = _run,
) -> Diagnosis:
    """Run Claude on the brief and return its diagnosis. Raises on failure."""
    argv = [
        "claude",
        "-p",
        prompt(brief, notes or []),
        "--model",
        model,
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--permission-mode",
        "dontAsk",
        "--allowedTools",
        *READ_ONLY_TOOLS,
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(SCHEMA),
        "--max-budget-usd",
        str(budget_usd),
        "--no-session-persistence",
    ]
    done = runner(argv, str(repo), timeout)
    try:
        result = json.loads(done.stdout)
    except ValueError as exc:
        raise RuntimeError(
            f"claude exited {done.returncode}: {(done.stderr or done.stdout)[-300:]}"
        ) from exc
    output = result.get("structured_output")
    if result.get("is_error") or not output:
        raise RuntimeError(
            f"claude gave no diagnosis: {str(result.get('result'))[:300]}"
        )
    logger.info(
        "resolver.diagnosed",
        cost=result.get("total_cost_usd"),
        turns=result.get("num_turns"),
        denied=len(result.get("permission_denials") or []),
    )
    return Diagnosis(**output, cost_usd=float(result.get("total_cost_usd") or 0))
