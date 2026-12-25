"""The only commands an approval can run, and running them (SB-2315).

A diagnosis proposes a command; a person approves it in the thread. Even
then it runs only if it is one of these shapes, parsed into an argv and run
without a shell:

- re-run a match-scraper CronJob as a one-off Job (what the next tick would
  do anyway, sooner);
- add a team alias in MT (``mt --env prod team alias add``), the fix for a
  name MT rejected.

Anything else is answered with "run it yourself": the resolver is not a
remote shell, whatever the model proposes.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

from pydantic import BaseModel, Field

_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,50}[a-z0-9])?$")
_CRONJOB = re.compile(r"^--from=cronjob/(match-scraper-[a-z0-9-]+)$")
_LEAGUES = frozenset({"Homegrown", "Academy", "Flex"})
_KUBE = ["kubectl", "--context", "rancher-desktop", "-n", "match-scraper"]


class Approved(BaseModel):
    """A command that passed the allowlist."""

    argv: list[str] = Field(..., description="Exact argv, run without a shell")
    cwd: str = Field(..., description="Where it runs")
    label: str = Field(..., description="What it does, for the thread")


def allowed(command: str, *, mt_backend: str | Path) -> Approved | None:
    """The command as an approved argv, or None when it is not allowed."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if argv[:1] == ["command"]:
        argv = argv[1:]
    if any(re.search(r"[;&|`$<>\n]", a) for a in argv):
        return None

    if argv[:7] == [*_KUBE, "create", "job"] and len(argv) == 9:
        name, source = argv[7], argv[8]
        match = _CRONJOB.match(source)
        if _NAME.match(name) and match:
            return Approved(
                argv=argv,
                cwd=str(Path.home()),
                label=f"re-run CronJob {match.group(1)}",
            )
        return None

    head = ["mt", "--env", "prod", "team", "alias", "add"]
    if argv[:6] == head and len(argv) in (9, 11):
        team, flag, alias = argv[6], argv[7], argv[8]
        if flag != "--alias" or not alias.strip() or not team.strip():
            return None
        if len(argv) == 11 and (argv[9] != "--league" or argv[10] not in _LEAGUES):
            return None
        # mt lives in missing-table's backend venv, not on PATH.
        binary = Path(mt_backend) / ".venv" / "bin" / "mt"
        return Approved(
            argv=[str(binary), *argv[1:]],
            cwd=str(mt_backend),
            label=f"add alias {alias!r} to {team}",
        )
    return None


def run(approved: Approved, *, timeout: float = 300.0) -> tuple[int, str]:
    """Run it; return the exit code and the output's last lines."""
    try:
        done = subprocess.run(
            approved.argv,
            cwd=approved.cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            input="",  # an interactive prompt gets EOF, not a hang
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    output = (done.stdout + done.stderr).strip().splitlines()
    return done.returncode, "\n".join(output[-25:])
