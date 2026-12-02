"""
Read a tournament from the Kitman assist feeds.

The other possible home for MLS NEXT Fest 2026. No tournament has been
published on the assist platform yet, so this adapter is built on what the
league documents are known to carry and is explicit about the part that
cannot be known until a real tournament feed exists.

**Determinable now**, from the v2 standings document :class:`AssistClient`
already reads: the match id (``game_key``), the exact kick-off (``start_time``
in UTC, ``local_timezone``), club names, venue, scores, the shootout, the
competition name, and — through ``competition_bracket_id`` — the bracket and
stage each fixture sits in, with the bracket's age group.

**Not determinable**: what a tournament's stages and brackets will be *called*.
That is one seam, :func:`stage_round_label`. A stage name is passed on as a
round label only when it is a label the mapping already knows, or is listed in
:data:`ASSIST_STAGE_LABELS`. Any other stage name sends no label and is
counted in ``unmapped`` — it is never guessed into a round. Bracket names go
through the mapping's division rules unchanged, which report what they do not
recognise the same way.

Fest 2026 settled the names for its own stages: :data:`ASSIST_STAGES` lists
each with the competition, round and group it files under, a knockout round
coming from the fixture's ``knockout_level`` (SB-1871).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from ...models.tournament import TournamentMatch
from ...utils.logger import get_logger
from ..assist_client import (
    SCHEDULE_URL,
    AssistClient,
    AssistEvent,
    AssistFeedError,
    AssistSchedule,
    stage_brackets,
)
from ..modular11 import AGE_GROUP_IDS
from .mapping import KNOWN_LABELS, collapse

logger = get_logger()

# Stage name (lower-cased, spaces collapsed) -> the round label it means.
# A stage that is not here, not in ASSIST_STAGES and not already a known
# label is reported.
ASSIST_STAGE_LABELS: dict[str, str] = {}


class AssistStage(BaseModel):
    """What one named assist stage is filed as in missing-table (SB-1871)."""

    competition: str = Field(..., description="Competition to send")
    round_key: str | None = Field(
        default=None,
        description="Round key for every fixture; None means a knockout "
        "stage, whose round comes from each fixture's knockout_level",
    )
    group: bool = Field(
        default=False, description="The bracket name is the group (group_stage)"
    )
    bracket_in_competition: bool = Field(
        default=False,
        description="Several brackets per age: the bracket name is appended to "
        "the competition, so missing-table files each bracket on its own",
    )
    skip: bool = Field(
        default=False,
        description="Not club matches (all-star selections): counted and "
        "never sent, as missing-table has no team for either side",
    )


# Read off Fest 2026 (mls-next-fest-allstate-homegrown-division) on
# 2026-11-28. "Showcase" is round-robin groups of four ("Group 17"), filed as
# a group stage so missing-table keeps the group (SB-1872).
ASSIST_STAGES: dict[str, AssistStage] = {
    "showcase": AssistStage(
        competition="Showcase", round_key="group_stage", group=True
    ),
    "showcase h2h": AssistStage(competition="Showcase H2H", round_key="showcase"),
    "showcase consolation": AssistStage(
        competition="Showcase Consolation", round_key="consolation"
    ),
    "ad cup": AssistStage(competition="AD Cup", bracket_in_competition=True),
    "ad cup showcase": AssistStage(competition="AD Cup Showcase", round_key="showcase"),
    "ga cup qualifier u15": AssistStage(
        competition="GA Cup Qualifier", round_key="group_stage", group=True
    ),
    "ga cup qualifier u16 groups": AssistStage(
        competition="GA Cup Qualifier", round_key="group_stage", group=True
    ),
    "ga cup qualifier u16": AssistStage(
        competition="GA Cup Qualifier", bracket_in_competition=True
    ),
    "ga cup qualifier u16 placement": AssistStage(
        competition="GA Cup Qualifier", round_key="placement_final"
    ),
    "ga cup showcase": AssistStage(
        competition="GA Cup Showcase", round_key="showcase", bracket_in_competition=True
    ),
    "pro player pathway": AssistStage(
        competition="Pro Player Pathway", round_key="showcase"
    ),
    # All-star selections ("Best of East" v "Best of West"), not clubs: no MT
    # team can own them, so every send failed ingest on every run.
    "best of east/west": AssistStage(
        competition="Best of East/West", round_key="showcase", skip=True
    ),
    # Renamed by the feed between 2026-11-29 and 2026-12-01 (SB-1926). Each
    # files exactly as the stage it replaced, so MT keeps one competition per
    # stage whichever name the feed uses. The old names above stay as aliases.
    # "Group Play" must be listed: it is also a known label, so without an
    # entry it falls through silently to the feed's "Fest - Showcase".
    "group play": AssistStage(
        competition="Showcase", round_key="group_stage", group=True
    ),
    "showcase group play": AssistStage(
        competition="Showcase", round_key="group_stage", group=True
    ),
    "group play - finals": AssistStage(
        competition="Showcase H2H", round_key="showcase"
    ),
    "group play - consolation": AssistStage(
        competition="Showcase Consolation", round_key="consolation"
    ),
    "mls u15 ga cup qualifier": AssistStage(
        competition="GA Cup Qualifier", round_key="group_stage", group=True
    ),
    "mlsnp u16 ga cup qualifier": AssistStage(
        competition="GA Cup Qualifier", round_key="group_stage", group=True
    ),
    "mls u16 ga cup qualifier": AssistStage(
        competition="GA Cup Qualifier", bracket_in_competition=True
    ),
    "mlsnp u16 ga cup qualifier finals": AssistStage(
        competition="GA Cup Qualifier", round_key="placement_final"
    ),
    "mlsnp u16 ga cup qualifier consolation": AssistStage(
        competition="GA Cup Qualifier", round_key="consolation"
    ),
}

# Fixtures with no bracket at all, by the feed's competition name. Fest 2026's
# 14 U15 games on 12-11 sit in no bracket; the official site calls them
# "GA Cup Qualifier U15 Crossover" (SB-1878).
ASSIST_BRACKETLESS: dict[str, AssistStage] = {
    "fest - ga cup qualifier": AssistStage(
        competition="GA Cup Qualifier", round_key="crossover"
    ),
}

# knockout_level -> round key: the number of rounds still to come.
KNOCKOUT_LEVEL_ROUNDS: dict[int, str] = {
    0: "final",
    1: "semifinal",
    2: "quarterfinal",
    3: "round_of_16",
    4: "round_of_32",
}

_KNOWN_LABELS_BY_LOWER = {label.lower(): label for label in KNOWN_LABELS}
_AGE = re.compile(r"^U\d{2}\b")


class AssistBracket(BaseModel):
    """Where a fixture sits in a v2 standings document."""

    stage: str | None = Field(default=None, description="Name of the enclosing stage")
    name: str | None = Field(default=None, description="Bracket name")
    age_group: str | None = Field(default=None, description="The bracket's age group")


def stage_round_label(stage: str | None) -> str | None:
    """The round label a stage name stands for, or None when it is not known.

    THE open seam of this adapter (see the module docstring). Recognises only
    what is certain: a stage named exactly like a label the mapping knows, or
    one listed in :data:`ASSIST_STAGE_LABELS`.

    >>> stage_round_label("round of 16")
    'Round of 16'
    >>> stage_round_label("Knockout Stage") is None
    True
    """
    key = collapse(stage).lower()
    if not key:
        return None
    return ASSIST_STAGE_LABELS.get(key) or _KNOWN_LABELS_BY_LOWER.get(key)


def brackets_by_event(payload: dict) -> dict[int, AssistBracket]:
    """Event id -> its bracket, for every fixture of a v2 document that has one."""
    season = payload.get("competition_season") or {}
    ages = {age.get("id"): age.get("name") for age in season.get("age_groups") or []}
    brackets: dict[int, AssistBracket] = {}
    for stage in season.get("competition_season_stages") or []:
        for bracket in stage_brackets(stage):
            brackets[bracket.get("id")] = AssistBracket(
                stage=stage.get("name"),
                name=bracket.get("name"),
                age_group=(bracket.get("age_group") or {}).get("name")
                or ages.get(bracket.get("age_group_id")),
            )
    return {
        raw["id"]: brackets[raw.get("competition_bracket_id")]
        for raw in season.get("events") or []
        if raw.get("id") is not None and raw.get("competition_bracket_id") in brackets
    }


class AssistEventSource:
    """All matches of one assist competition season, as tournament matches."""

    name = "assist"
    # The league path sends the bare game_key; a tournament does the same.
    id_prefix = ""

    def __init__(
        self,
        key: str,
        *,
        timezone_name: str = "America/Phoenix",
        save_raw: Path | None = None,
        client: AssistClient | None = None,
    ) -> None:
        self.key = key
        self.timezone_name = timezone_name
        self.save_raw = save_raw
        self._client = client
        self.failures: dict[str, str] = {}
        self.unmapped: dict[str, int] = {}
        # Fixtures whose teams are not decided yet: expected before a knockout
        # round, so a count for the summary, never a finding (SB-1878).
        self.undecided = 0
        # Fixtures in a skip stage (all-star games): a count, never a finding.
        self.exhibition = 0
        # Feed-shape checks: what a changed feed would look like (SB-1878).
        self.checks: dict[str, int] = {}

    async def fetch(
        self, age_groups: Sequence[str], start: date, end: date
    ) -> list[TournamentMatch]:
        """Every match for ``age_groups``; a feed that cannot be read fails them all."""
        self.failures = {}
        self.unmapped = {}
        self.undecided = 0
        self.exhibition = 0
        self.checks = {}
        client = self._client or AssistClient()
        try:
            payload = await client._standings_doc(self.key)
            schedule = AssistSchedule.from_standings(payload)
            if schedule is None:
                # A v1 standings document carries no fixtures or stages; the
                # schedule feed has the fixtures, with nothing to place them.
                payload = await client._fetch_json(SCHEDULE_URL.format(key=self.key))
                schedule = AssistSchedule.model_validate(payload)
                self._count("standings document has no stages: no group or round")
        except AssistFeedError as exc:
            self.failures = dict.fromkeys(age_groups, str(exc))
            return []
        except Exception as exc:  # a reshaped document, not an outage
            self.failures = dict.fromkeys(
                age_groups, f"feed could not be read: {type(exc).__name__}: {exc}"
            )
            return []
        finally:
            if self._client is None:
                await client.aclose()

        self._save(payload)
        if not schedule.events:
            self._check("feed lists no fixtures at all")
        try:
            return self.tournament_matches(
                schedule.events, brackets_by_event(payload), age_groups, start, end
            )
        except Exception as exc:  # a reshaped fixture: fail loudly, never crash
            self.failures = dict.fromkeys(
                age_groups, f"fixtures could not be read: {type(exc).__name__}: {exc}"
            )
            return []

    def tournament_matches(
        self,
        events: Sequence[AssistEvent],
        brackets: dict[int, AssistBracket],
        age_groups: Sequence[str],
        start: date,
        end: date,
    ) -> list[TournamentMatch]:
        """Convert feed events, keeping the requested ages and dates."""
        wanted = set(age_groups)
        matches: list[TournamentMatch] = []
        for event in sorted(events, key=lambda e: (e.start_time, e.game_key)):
            bracket = brackets.get(event.id, AssistBracket())
            age_group = bracket.age_group or _squad_age(event)
            if age_group is None:
                self._count(f"age group of squad {event.home_squad_name!r}")
                continue
            if age_group not in AGE_GROUP_IDS:
                # Not "an age group nobody asked for": a name this repo does
                # not know ("Under 15"). Dropping it silently would drop the
                # whole feed if that is how the feed names them all.
                self._count(f"age group {age_group!r}")
                continue
            if age_group not in wanted:
                continue
            kickoff_utc, kickoff_local = self._kickoff(event)
            if not start <= kickoff_local.date() <= end:
                continue
            stage = ASSIST_STAGES.get(collapse(bracket.stage).lower())
            if stage is not None and stage.skip:
                self.exhibition += 1
                continue
            home = event.home_organisation.name if event.home_organisation else None
            away = event.away_organisation.name if event.away_organisation else None
            if not home or not away:
                if event.home_squad_id is None or event.away_squad_id is None:
                    self.undecided += 1  # a knockout slot waiting on a result
                else:
                    # Both squads named, yet no club: the club lookup broke.
                    self._check("fixture with squads but no club name")
                continue
            if event.completed and (
                event.home_score is None or event.away_score is None
            ):
                self._check("finished fixture with no score")
            if event.event_location is None:
                self._check("fixture with no field")

            label = stage_round_label(bracket.stage)
            filed = self._stage_filing(event, bracket)
            if bracket.stage and label is None and filed is None:
                self._count(f"stage {collapse(bracket.stage)!r}")
            competition, round_key, group = filed or (
                event.competition.name if event.competition else None,
                None,
                None,
            )
            home_pens, away_pens = event.shootout()
            matches.append(
                TournamentMatch(
                    source_match_id=event.game_key,
                    age_group=age_group,
                    home_team=home,
                    away_team=away,
                    kickoff_local=kickoff_local,
                    kickoff_utc=kickoff_utc,
                    location=event.event_location.name
                    if event.event_location
                    else None,
                    home_score=event.home_score,
                    away_score=event.away_score,
                    home_penalty_score=home_pens,
                    away_penalty_score=away_pens,
                    competition=competition,
                    source_division=bracket.name,
                    source_round_label=label,
                    # round_number exists on the event, but whether it is a
                    # bracket slot is unknown — not sent until it is.
                    bracket_position=None,
                    league=_squad_league(event),
                    round_key=round_key,
                    group=group,
                )
            )
        return matches

    def _stage_filing(
        self, event: AssistEvent, bracket: AssistBracket
    ) -> tuple[str, str | None, str | None] | None:
        """``(competition, round key, group)`` for a stage in ASSIST_STAGES.

        None for a stage that is not listed. A knockout fixture whose level
        is missing or unknown keeps its competition and sends no round, and
        is counted, rather than being guessed into one.
        """
        if bracket.stage is None and bracket.name is None:
            competition_name = event.competition.name if event.competition else None
            stage = ASSIST_BRACKETLESS.get(collapse(competition_name).lower())
        else:
            stage = ASSIST_STAGES.get(collapse(bracket.stage).lower())
        if stage is None:
            return None
        bracket_name = collapse(bracket.name) or None
        competition = stage.competition
        if stage.bracket_in_competition and bracket_name:
            competition = f"{competition} {bracket_name}"
        round_key = stage.round_key
        if round_key is None:
            round_key = KNOCKOUT_LEVEL_ROUNDS.get(event.knockout_level)  # type: ignore[arg-type]
            if round_key is None:
                self._count(
                    f"knockout level {event.knockout_level!r} "
                    f"in stage {collapse(bracket.stage)!r}"
                )
        group = bracket_name if stage.group else None
        return competition, round_key, group

    def _kickoff(self, event: AssistEvent) -> tuple[datetime, datetime]:
        """``(instant in UTC, venue wall clock)`` for one event."""
        aware = event.start_time
        if aware.tzinfo is None:
            aware = aware.replace(tzinfo=timezone.utc)
        if event.local_timezone:
            return aware, event.local_datetime
        # No zone on the event: the tournament's venue zone, not UTC.
        local = aware.astimezone(ZoneInfo(self.timezone_name))
        return aware, local.replace(tzinfo=None)

    def _check(self, what: str) -> None:
        self.checks[what] = self.checks.get(what, 0) + 1

    def _count(self, what: str) -> None:
        self.unmapped[what] = self.unmapped.get(what, 0) + 1

    def _save(self, payload: dict) -> None:
        if self.save_raw is None:
            return
        self.save_raw.mkdir(parents=True, exist_ok=True)
        (self.save_raw / f"assist_{self.key}.json").write_text(json.dumps(payload))


def _squad_league(event: AssistEvent) -> str | None:
    """The side both squads play on, from their names, or None if they differ.

    Fest 2026 names a squad ``U15 AD`` for Academy and ``U15`` for Homegrown,
    and its competitions (``Fest - Showcase``) carry no ``HD``/``AD`` prefix.
    missing-table needs the side to pick between a club's two same-named
    teams (SB-1748); one message has one league, so a Homegrown-against-
    Academy fixture sends none and MT places each name on its own.
    """
    sides = {_side(event.home_squad_name), _side(event.away_squad_name)}
    return sides.pop() if len(sides) == 1 else None


def _side(squad: str | None) -> str | None:
    words = collapse(squad).split(" ")
    if not _AGE.match(words[0]):
        return None
    if len(words) == 1:
        return "Homegrown"
    return "Academy" if words[1:] == ["AD"] else None


def _squad_age(event: AssistEvent) -> str | None:
    """The age group a squad name starts with: ``U14 AD`` -> ``U14``."""
    found = _AGE.match(collapse(event.home_squad_name))
    return found.group(0) if found else None
