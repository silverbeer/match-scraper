"""What a run changed in missing-table, for the #sb-notify summary (SB-2311).

"Submitted N" is not "MT changed N": the midweek reconcile resends almost
every bracket, and nearly all of it is already there. The only way to say
what a run did is to look: read MT for the dates the run scraped, before and
after, and compare the rows of the matches the run scraped.

Pure functions here; the reads and the waiting are in the CLI.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from telegram_notify import escape

from src.orchestrator.completeness import MtRow

_DISPLAY_TZ = ZoneInfo("America/New_York")

ChangeKind = Literal["new_score", "new_fixture", "moved", "score_changed"]

# Conferences named per league before the rest become "+N more".
_DIVISIONS_SHOWN = 4


class MtChange(BaseModel):
    """One match MT holds differently after the run than before it."""

    kind: ChangeKind = Field(..., description="What changed")
    game_key: str = Field(..., description="Official match id / MT match_id")
    league: str = Field("", description="MT league name")
    division: str = Field("", description="MT division (conference) name")
    age_group: str = Field("", description="MT age group name")

    class Config:
        json_schema_extra = {
            "example": {
                "kind": "new_score",
                "game_key": "30925",
                "league": "Homegrown",
                "division": "Florida",
                "age_group": "U15",
            }
        }


def scrape_window(plan: Any) -> tuple[date, date] | None:
    """The dates the run's scraped targets cover, or None when it scrapes none."""
    spans = [
        (p.start_date, p.end_date)
        for p in getattr(plan, "plans", []) or []
        if p.action.value != "skip" and p.start_date and p.end_date
    ]
    if not spans:
        return None
    return min(s for s, _ in spans), max(e for _, e in spans)


def index_rows(rows: Iterable[MtRow]) -> dict[str, MtRow]:
    """MT rows by official match id; rows with none are not the scraper's."""
    return {row.match_id: row for row in rows if row.match_id}


def _scored(row: MtRow) -> bool:
    return row.home_score is not None and row.away_score is not None


def mt_changes(
    before: Mapping[str, MtRow],
    after: Mapping[str, MtRow],
    scraped: Iterable[str],
) -> list[MtChange]:
    """How MT's rows for the scraped game keys moved between two reads.

    * ``new_score``: scored now, and before it was unscored or absent.
    * ``new_fixture``: absent before, unscored now.
    * ``moved``: unscored both times, on another date.
    * ``score_changed``: scored both times, with a different score.

    Only the run's own game keys count: anything else MT gained meanwhile
    (live scoring, another job) is not this run's doing.
    """
    changes: list[MtChange] = []
    for key in sorted(set(scraped)):
        now = after.get(key)
        if now is None:
            continue
        was = before.get(key)
        kind: ChangeKind | None = None
        if _scored(now):
            if was is None or not _scored(was):
                kind = "new_score"
            elif (was.home_score, was.away_score) != (now.home_score, now.away_score):
                kind = "score_changed"
        elif was is None:
            kind = "new_fixture"
        elif was.match_date != now.match_date:
            kind = "moved"
        if kind:
            changes.append(
                MtChange(
                    kind=kind,
                    game_key=key,
                    league=now.league_name or "",
                    division=now.division_name or "",
                    age_group=now.age_group_name or "",
                )
            )
    return changes


_NOUNS: dict[ChangeKind, tuple[str, str]] = {
    "new_score": ("new score", "new scores"),
    "new_fixture": ("new fixture", "new fixtures"),
    "moved": ("moved", "moved"),
    "score_changed": ("score corrected", "scores corrected"),
}
_SHORT: dict[ChangeKind, str] = {
    "new_score": "scores",
    "new_fixture": "fixtures",
    "moved": "moved",
    "score_changed": "corrected",
}
_ORDER: tuple[ChangeKind, ...] = ("new_score", "new_fixture", "moved", "score_changed")


def _count(n: int, kind: ChangeKind) -> str:
    one, many = _NOUNS[kind]
    return f"{n} {one if n == 1 else many}"


def build_activity_report(
    changes: list[MtChange], *, now: datetime | None = None
) -> str:
    """The MarkdownV2 summary: one total line, then one line per league.

    Example::

        Match Scraper · 8:00 AM EST
        MT updated: 14 new scores, 3 new fixtures, 2 moved
          Homegrown: 9 scores (Florida 5, Mid-Atlantic 4)
          Academy: 5 scores (Desert 2, Pioneer 3), 3 fixtures
    """
    now = now or datetime.now(tz=ZoneInfo("UTC"))
    local = now.astimezone(_DISPLAY_TZ)
    stamp = local.strftime(f"%-I:%M %p {local.strftime('%Z')}")
    totals = Counter(c.kind for c in changes)

    lines = [f"*Match Scraper* · _{escape(stamp)}_"]
    total = ", ".join(_count(totals[k], k) for k in _ORDER if totals[k])
    lines.append(escape(f"MT updated: {total}"))

    by_league: dict[str, list[MtChange]] = defaultdict(list)
    for change in changes:
        by_league[change.league or "Other"].append(change)
    for league in sorted(by_league, key=lambda lg: (-len(by_league[lg]), lg)):
        rows = by_league[league]
        kinds = Counter(c.kind for c in rows)
        parts = []
        for kind in _ORDER:
            if not kinds[kind]:
                continue
            part = f"{kinds[kind]} {_SHORT[kind]}"
            # The conferences only for the headline kind: scores, else the
            # league's largest. Naming them for every kind is a wall again.
            if kind == next(k for k in _ORDER if kinds[k]):
                divisions = Counter(c.division for c in rows if c.kind == kind)
                named = [
                    f"{d or '?'} {n}"
                    for d, n in sorted(divisions.items(), key=lambda x: (-x[1], x[0]))
                ]
                if len(named) > 1:
                    shown = named[:_DIVISIONS_SHOWN]
                    rest = len(named) - len(shown)
                    part += f" ({', '.join(shown)}{f', +{rest} more' if rest else ''})"
                elif named:
                    part += f" ({named[0].rsplit(' ', 1)[0]})"
            parts.append(part)
        lines.append(escape(f"  {league}: {', '.join(parts)}"))

    return "\n".join(lines)
