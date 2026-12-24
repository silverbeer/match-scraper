"""Open needs-a-person items: alert once, then track in the digest (SB-2312).

A result parked on the postponement date, or a reconcile finding that only a
person can settle, stays flagged night after night until someone acts. Each
job used to alert on all of them every run: 26847 posted to #sb-alerts every
night for weeks. Now each job reports its current set here; a key it has not
reported before is **new** and alerts once, a key it no longer reports is
resolved and drops off, and the digest lists what is still open.

The ledger is one JSON file on the agent-state PVC:

    {"items": {"results:26847": {"source": "results", "game_key": "26847",
                                 "need": "result on the placeholder date",
                                 "first_seen": "2026-12-03",
                                 "last_seen": "2026-12-24"}, ...}}

An unreadable ledger reads as empty, so everything looks new and alerts: a
repeated alert is an annoyance, a swallowed one is a fix nobody makes.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from pathlib import Path

import structlog
from pydantic import BaseModel, Field

logger = structlog.get_logger()


class OpenItem(BaseModel):
    """One finding that waits for a person."""

    source: str = Field(..., description="The job that reports it: results, reconcile")
    game_key: str = Field(..., description="Official match id")
    need: str = Field(..., description="What a person has to decide")
    first_seen: date = Field(..., description="The day it was first reported")
    last_seen: date = Field(..., description="The last day a job reported it")

    class Config:
        json_schema_extra = {
            "example": {
                "source": "results",
                "game_key": "26847",
                "need": "result on the placeholder date",
                "first_seen": "2026-12-03",
                "last_seen": "2026-12-24",
            }
        }


def _read(path: Path) -> dict[str, OpenItem]:
    try:
        raw = json.loads(path.read_text())
        return {k: OpenItem(**v) for k, v in raw.get("items", {}).items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("open_items.read_failed", path=str(path), error=str(exc))
        return {}


def read_open(path: str) -> list[OpenItem]:
    """Every open item, oldest first."""
    if not isinstance(path, str | Path):
        return []
    items = _read(Path(path)).values()
    return sorted(items, key=lambda i: (i.first_seen, i.source, i.game_key))


def sync(
    path: str,
    source: str,
    current: Mapping[str, str],
    today: date,
    *,
    write: bool = True,
) -> list[str]:
    """Record ``source``'s open items as exactly ``current``; return the new keys.

    ``current`` maps game key to what it needs. A key of this source that is
    not in it is resolved and removed; another source's items are untouched.
    With ``write=False`` (a narrowed or dry run, which saw only part of the
    scope) nothing is recorded, and the keys it does not know are still new.
    """
    target = Path(path)
    items = _read(target)
    new = [k for k in sorted(current) if f"{source}:{k}" not in items]
    if not write:
        return new

    kept = {k: v for k, v in items.items() if v.source != source}
    for key, need in current.items():
        old = items.get(f"{source}:{key}")
        kept[f"{source}:{key}"] = OpenItem(
            source=source,
            game_key=key,
            need=need,
            first_seen=old.first_seen if old else today,
            last_seen=today,
        )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                {
                    "items": {
                        k: v.model_dump(mode="json") for k, v in sorted(kept.items())
                    }
                },
                indent=2,
            )
        )
    except OSError as exc:
        logger.warning("open_items.write_failed", path=str(target), error=str(exc))
    return new
