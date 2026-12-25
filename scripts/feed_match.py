"""Look up official game keys in the public assist feed, read-only (SB-2315).

    .venv/bin/python scripts/feed_match.py 46959 26847

For each key: league, conference, age group, date, teams, score and status,
then every other fixture in the feed between the same two teams at the same
age group (a rescheduled copy, the reverse fixture, a re-keyed duplicate).
Used by the alert resolver's diagnosis runs; no credentials, writes nothing.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from src.orchestrator import completeness
from src.scraper.assist_client import AssistClient


async def _events():
    async with AssistClient() as client:
        feed = await completeness.read_feed(client, list(completeness.LEAGUES))
    return feed.events


def _line(event) -> str:
    m = event.match
    score = "" if m.home_score is None else f" {m.home_score}-{m.away_score}"
    return (
        f"{event.game_key}  {event.league} {event.division} {event.age_group}  "
        f"{m.match_datetime}  {m.home_team} v {m.away_team}{score}  [{m.match_status}]"
    )


def main(keys: list[str]) -> int:
    if not keys:
        print(__doc__)
        return 2
    logging.disable(logging.CRITICAL)
    events = asyncio.run(_events())
    for key in keys:
        found = [e for e in events if e.game_key == key]
        if not found:
            print(f"{key}: not in the feed")
            continue
        for event in found:
            print(_line(event))
            teams = {event.match.home_team, event.match.away_team}
            for other in events:
                if (
                    other.game_key != key
                    and other.age_group == event.age_group
                    and {other.match.home_team, other.match.away_team} == teams
                ):
                    print("   same teams: " + _line(other))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
