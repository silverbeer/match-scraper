"""The assist tournament source (SB-1746).

No tournament has been published on the assist platform, so there is no real
payload to save. ``FEST`` below has the shape of the live v2 league document
(``V2_STANDINGS`` in test_assist_client.py) with invented stage and bracket
names — which is exactly the part that cannot be known yet, and what the
"unknown stage" tests pin down.
"""

from datetime import date, datetime, timezone

import httpx
import pytest

from src.models.tournament import TournamentContext, TournamentMatch
from src.scraper.assist_client import AssistClient
from src.scraper.tournament import assist_event
from src.scraper.tournament.assist_event import (
    AssistEventSource,
    brackets_by_event,
    stage_round_label,
)

pytestmark = pytest.mark.usefixtures("no_network")

KEY = "mls-next-fest-26-27"
START, END = date(2026, 8, 1), date(2027, 7, 15)
ALL_AGES = ["U13", "U14", "U15", "U16", "U17", "U19"]
CTX = TournamentContext(tournament_id=12)
NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)


def _event(event_id, game_key, bracket_id, **overrides) -> dict:
    event = {
        "id": event_id,
        "game_key": game_key,
        "start_time": "2026-12-05T16:30:00Z",
        "local_timezone": "America/Phoenix",
        "home_squad_id": 100,
        "away_squad_id": 101,
        "home_squad_name": "U15",
        "away_squad_name": "U15",
        "competition_id": 1,
        "competition_bracket_id": bracket_id,
        "completed": True,
        "home_organisation_id": 10,
        "away_organisation_id": 11,
        "home_score": 2,
        "away_score": 1,
        "home_penalty_shootout_score": 0,
        "away_penalty_shootout_score": 0,
        "event_location_id": 95,
    }
    event.update(overrides)
    return event


FEST = {
    "version": 2,
    "synced_at": "2026-12-06T01:20:09Z",
    "competition_season": {
        "name": "Fest 26/27",
        "key": KEY,
        "competitions": [
            {"id": 1, "name": "HD Group Play"},
            {"id": 2, "name": "GA Cup Qualifier"},
        ],
        "age_groups": [{"id": 43, "name": "U13"}, {"id": 44, "name": "U15"}],
        "organisations": [
            {"id": 10, "name": "Miami Futbol Academy Rush", "logo_url": None},
            {"id": 11, "name": "The Football Academy", "logo_url": None},
        ],
        "event_locations": [{"id": 95, "name": "9 - Arizona Athletic Grounds"}],
        "competition_season_stages": [
            {
                "id": 1,
                "name": "Group Play",
                "competition_brackets": [
                    {
                        "id": 501,
                        "name": "A",
                        "age_group_id": 43,
                        "standings": [{"squad_id": 100}, {"squad_id": 101}],
                    }
                ],
            },
            {
                "id": 2,
                "name": "Round of 16",
                "competition_brackets": [
                    {"id": 502, "name": "Playoff", "age_group_id": 44, "standings": []}
                ],
            },
            {
                # A name nobody has seen: the seam under test.
                "id": 3,
                "name": "Knockout Stage",
                "competition_brackets": [
                    {"id": 503, "name": "Playoff", "age_group_id": 44, "standings": []}
                ],
            },
        ],
        "events": [
            _event(1, "40001", 501, home_squad_name="U13", away_squad_name="U13"),
            _event(
                2,
                "40002",
                502,
                competition_id=2,
                start_time="2026-12-12T01:00:00Z",
                home_score=1,
                away_score=1,
                home_penalty_shootout_score=4,
                away_penalty_shootout_score=3,
            ),
            _event(3, "40003", 503, competition_id=2),
            _event(
                4,
                "40004",
                501,
                home_squad_name="U13",
                away_squad_name="U13",
                start_time="2026-12-13T17:00:00Z",
                completed=False,
                home_score=None,
                away_score=None,
            ),
        ],
    },
}


def _source(payload=FEST, calls=None, **kwargs) -> AssistEventSource:
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.path)
        if isinstance(payload, httpx.Response):
            return payload
        if callable(payload):
            return payload(request)
        return httpx.Response(200, json=payload)

    client = AssistClient(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    return AssistEventSource(KEY, client=client, **kwargs)


async def _by_key(source=None, ages=ALL_AGES, start=START, end=END):
    source = source or _source()
    matches = await source.fetch(ages, start, end)
    return source, {m.source_match_id: m for m in matches}


class TestStageSeam:
    @pytest.mark.parametrize(
        ("stage", "label"),
        [
            ("Group Play", "Group Play"),
            ("round of 16", "Round of 16"),
            ("  Semi-Final ", "Semi-Final"),
            ("QUARTERFINAL", "QuarterFinal"),
        ],
    )
    def test_a_stage_named_like_a_known_label_is_that_label(self, stage, label):
        assert stage_round_label(stage) == label

    @pytest.mark.parametrize(
        "stage", ["Knockout Stage", "League", "Flex", "Playoffs", "", None]
    )
    def test_any_other_stage_is_not_guessed(self, stage):
        assert stage_round_label(stage) is None

    def test_a_stage_can_be_taught(self, monkeypatch):
        monkeypatch.setitem(
            assist_event.ASSIST_STAGE_LABELS, "knockout - last 16", "Round of 16"
        )
        assert stage_round_label("Knockout -  Last 16") == "Round of 16"

    def test_nothing_is_taught_yet(self):
        # Filled in from the first real tournament feed, not before.
        assert assist_event.ASSIST_STAGE_LABELS == {}


class TestFetch:
    async def test_it_reads_the_standings_document_for_the_key(self):
        calls: list[str] = []
        await _source(calls=calls).fetch(ALL_AGES, START, END)
        assert calls == [f"/data/standings/{KEY}.json"]

    async def test_a_match_in_full(self):
        _, matches = await _by_key()
        assert matches["40002"].model_dump() == {
            "source_match_id": "40002",
            "age_group": "U15",
            "home_team": "Miami Futbol Academy Rush",
            "away_team": "The Football Academy",
            # 01:00Z on the 12th is 18:00 on the 11th in Mesa.
            "kickoff_local": datetime(2026, 12, 11, 18, 0),
            "kickoff_utc": datetime(2026, 12, 12, 1, 0, tzinfo=timezone.utc),
            "location": "9 - Arizona Athletic Grounds",
            "home_score": 1,
            "away_score": 1,
            "home_penalty_score": 4,
            "away_penalty_score": 3,
            "competition": "GA Cup Qualifier",
            "source_division": "Playoff",
            "source_round_label": "Round of 16",
            "bracket_position": None,
            # Both squads are named bare "U15": Homegrown.
            "league": "Homegrown",
            "round_key": None,
            "group": None,
        }

    async def test_group_and_round_come_from_bracket_and_stage(self):
        _, matches = await _by_key()
        message = matches["40001"].to_message(CTX, now=NOW)
        # Fest 2026 names its Showcase groups stage "Group Play" (SB-1926).
        assert message.competition == "Showcase"
        assert message.tournament_group == "A"
        assert message.tournament_round == "group_stage"
        assert message.league == "Homegrown"
        assert message.external_match_id == "40001"

    async def test_zeros_are_no_shootout(self):
        _, matches = await _by_key()
        assert matches["40001"].home_penalty_score is None

    async def test_an_unplayed_fixture(self):
        _, matches = await _by_key()
        message = matches["40004"].to_message(
            CTX, now=datetime(2026, 12, 13, 16, 0, tzinfo=timezone.utc)
        )
        assert message.match_status == "scheduled"
        assert message.home_score is None
        assert message.scheduled_kickoff == datetime(
            2026, 12, 13, 17, 0, tzinfo=timezone.utc
        )

    async def test_an_unknown_stage_sends_no_round_and_is_reported(self):
        source, matches = await _by_key()
        match = matches["40003"]
        assert match.source_round_label is None
        assert match.source_division == "Playoff"
        assert match.to_message(CTX, now=NOW).tournament_round is None
        assert source.unmapped == {"stage 'Knockout Stage'": 1}
        # ...and the mapping says so too, in the command's summary.
        assert match.mapped().unmapped[0].startswith("no round")

    async def test_age_groups_are_filtered(self):
        _, matches = await _by_key(ages=["U13"])
        assert sorted(matches) == ["40001", "40004"]

    async def test_the_window_is_the_venues_local_date(self):
        # 40002 kicks off 01:00Z on the 12th: the 11th in Mesa.
        _, on_the_11th = await _by_key(start=date(2026, 12, 11), end=date(2026, 12, 11))
        _, on_the_12th = await _by_key(start=date(2026, 12, 12), end=date(2026, 12, 12))
        assert sorted(on_the_11th) == ["40002"]
        assert on_the_12th == {}

    async def test_an_event_with_no_zone_uses_the_tournaments(self):
        payload = {
            "competition_season": {
                **FEST["competition_season"],
                "events": [
                    _event(
                        2,
                        "40002",
                        502,
                        start_time="2026-12-12T01:00:00Z",
                        local_timezone=None,
                    )
                ],
            }
        }
        _, matches = await _by_key(_source(payload))
        assert matches["40002"].kickoff_local == datetime(2026, 12, 11, 18, 0)

    async def test_the_age_group_falls_back_to_the_squad_name(self):
        season = FEST["competition_season"]
        payload = {
            "competition_season": {
                **season,
                "events": [
                    *season["events"],
                    # In a competition the stages know, but in no bracket.
                    _event(
                        9,
                        "40009",
                        None,
                        home_squad_name="U16 AD",
                        away_squad_name="U16 AD",
                    ),
                ],
            }
        }
        source, matches = await _by_key(_source(payload))
        assert matches["40009"].age_group == "U16"
        assert matches["40009"].source_division is None
        assert matches["40009"].to_message(CTX, now=NOW).tournament_round is None

    @pytest.mark.parametrize("name", ["Under 15", "U-13"])
    async def test_an_age_group_named_differently_is_reported_not_dropped(self, name):
        season = FEST["competition_season"]
        payload = {
            "competition_season": {
                **season,
                "age_groups": [{"id": 43, "name": name}, {"id": 44, "name": name}],
            }
        }
        source, matches = await _by_key(_source(payload))
        assert matches == {}
        assert source.unmapped[f"age group {name!r}"] == 4

    async def test_a_known_age_group_that_was_not_asked_for_is_not_a_finding(self):
        source, matches = await _by_key(ages=["U19"])
        assert matches == {}
        assert source.unmapped == {}

    async def test_a_feed_that_is_not_published_fails_every_age_group(self):
        shell = httpx.Response(200, text="<!doctype html><html></html>")
        source = _source(shell)
        assert await source.fetch(["U13", "U15"], START, END) == []
        assert set(source.failures) == {"U13", "U15"}
        assert "not published" in source.failures["U13"]

    async def test_a_document_without_stages_still_gives_fixtures(self):
        season = FEST["competition_season"]
        organisations = {o["id"]: o for o in season["organisations"]}

        def handler(request: httpx.Request) -> httpx.Response:
            if "/data/standings/" in request.url.path:
                return httpx.Response(
                    200, json={"competition_season": {"competition_brackets": []}}
                )
            raw = season["events"][0]
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            **raw,
                            "competition": {"id": 1, "name": "HD Group Play"},
                            "home_organisation": organisations[10],
                            "away_organisation": organisations[11],
                        }
                    ]
                },
            )

        source, matches = await _by_key(_source(handler))
        assert sorted(matches) == ["40001"]
        assert matches["40001"].source_division is None
        assert source.unmapped == {
            "standings document has no stages: no group or round": 1
        }

    async def test_the_document_can_be_kept(self, tmp_path):
        await _source(save_raw=tmp_path).fetch(ALL_AGES, START, END)
        assert (tmp_path / f"assist_{KEY}.json").exists()

    def test_brackets_by_event(self):
        brackets = brackets_by_event(FEST)
        assert brackets[2].model_dump() == {
            "stage": "Round of 16",
            "name": "Playoff",
            "age_group": "U15",
        }

    def test_the_bare_game_key_is_the_id(self):
        assert AssistEventSource(KEY).id_prefix == ""
        assert AssistEventSource(KEY).name == "assist"


class TestSameOutputAsModular11:
    """Swap the source and the message does not change, bar the id."""

    async def test_the_same_fixture_from_either_source(self):
        _, matches = await _by_key()
        from_assist = matches["40002"].to_message(CTX, now=NOW)

        from_modular11 = TournamentMatch(
            source_match_id="16416",
            age_group="U15",
            home_team="Miami Futbol Academy Rush",
            away_team="The Football Academy",
            kickoff_local=datetime(2026, 12, 11, 18, 0),
            location="9 - Arizona Athletic Grounds",
            home_score=1,
            away_score=1,
            home_penalty_score=4,
            away_penalty_score=3,
            competition="GA Cup Qualifier",
            source_division="Playoff",
            source_round_label="Round of 16",
        ).to_message(TournamentContext(tournament_id=12, id_prefix="m11-75-"), now=NOW)

        left = from_assist.model_dump(mode="json")
        right = from_modular11.model_dump(mode="json")
        assert left.pop("external_match_id") == "40002"
        assert right.pop("external_match_id") == "m11-75-16416"
        # assist names the side per squad ("U15"); modular11 has no such field.
        assert left.pop("league") == "Homegrown"
        assert right.pop("league") is None
        assert left == right


# MLS NEXT Fest 2026's real shape for its Showcase stage (SB-1851): brackets
# one level down, per age group, under competition_stage_categories, and
# without an age_group_id of their own.
NESTED = {
    **FEST,
    "competition_season": {
        **FEST["competition_season"],
        "competitions": [
            *FEST["competition_season"]["competitions"],
            {"id": 3, "name": "Fest - Showcase"},
        ],
        "competition_season_stages": [
            *FEST["competition_season"]["competition_season_stages"],
            {
                "id": 4,
                "name": "Showcase",
                "competition_stage_categories": [
                    {
                        "id": 33,
                        "name": "U15",
                        "age_group_id": 44,
                        "competition_brackets": [
                            {"id": 601, "name": "Group 1", "gender": "male"}
                        ],
                    }
                ],
            },
        ],
        "events": [
            *FEST["competition_season"]["events"],
            _event(5, "66319", 601, competition_id=3, completed=False),
        ],
    },
}


class TestNestedBrackets:
    def test_stage_brackets_reads_both_levels(self):
        from src.scraper.assist_client import stage_brackets

        stage = NESTED["competition_season"]["competition_season_stages"][-1]
        assert stage_brackets(stage) == [
            {"id": 601, "name": "Group 1", "gender": "male", "age_group_id": 44}
        ]

    def test_a_bracket_keeps_its_own_age_group(self):
        from src.scraper.assist_client import stage_brackets

        stage = {
            "competition_stage_categories": [
                {
                    "age_group_id": 44,
                    "competition_brackets": [{"id": 1, "age_group_id": 43}],
                }
            ]
        }
        assert stage_brackets(stage)[0]["age_group_id"] == 43

    def test_brackets_by_event_places_a_nested_fixture(self):
        placed = brackets_by_event(NESTED)[5]
        assert (placed.stage, placed.name, placed.age_group) == (
            "Showcase",
            "Group 1",
            "U15",
        )

    async def test_a_nested_fixture_is_read(self):
        _, matches = await _by_key(_source(NESTED))
        assert matches["66319"].age_group == "U15"
        assert matches["66319"].competition == "Showcase"
        assert matches["66319"].group == "Group 1"
        assert matches["66319"].source_division == "Group 1"

    def test_the_index_sees_nested_brackets(self):
        from src.scraper.assist_client import AssistIndex

        index = AssistIndex.from_standings(KEY, NESTED)
        assert index.bracket_ids[601] == ("Group 1", "U15")


class TestSquadLeague:
    """Fest 2026 states the side per squad, not per competition (SB-1851)."""

    @pytest.mark.parametrize(
        ("home", "away", "league"),
        [
            ("U15", "U15", "Homegrown"),
            ("U15 AD", "U15 AD", "Academy"),
            ("U15 AD", "U15", None),  # one message, one league: send none
            ("U15B", "U15B", None),
            (None, "U15", None),
        ],
    )
    async def test_the_side_comes_from_the_squad_names(self, home, away, league):
        payload = {
            **FEST,
            "competition_season": {
                **FEST["competition_season"],
                "events": [
                    # GA Cup Qualifier: no HD/AD prefix to fall back on.
                    _event(
                        1,
                        "50001",
                        502,
                        competition_id=2,
                        home_squad_name=home,
                        away_squad_name=away,
                    )
                ],
            },
        }
        source = _source(payload)
        matches = await source.fetch(["U15"], START, END)
        assert matches[0].league == league
        message = matches[0].to_message(CTX, now=NOW)
        assert message.league == league

    def test_the_squad_league_wins_over_the_competition_prefix(self):
        match = TournamentMatch(
            source_match_id="1",
            age_group="U15",
            home_team="A",
            away_team="B",
            kickoff_local=datetime(2026, 12, 5, 9, 30),
            competition="HD Group Play",
            league="Academy",
        )
        assert match.to_message(CTX, now=NOW).league == "Academy"


def _stages_payload(stages: list[dict], events: list[dict]) -> dict:
    return {
        **FEST,
        "competition_season": {
            **FEST["competition_season"],
            "competitions": [
                *FEST["competition_season"]["competitions"],
                {"id": 4, "name": "Fest - GA Cup Qualifier"},
                {"id": 5, "name": "Fest - AD Cup"},
                {"id": 6, "name": "Fest - Showcase"},
            ],
            "competition_season_stages": stages,
            "events": events,
        },
    }


def _stage(stage_id, name, fmt, brackets) -> dict:
    return {
        "id": stage_id,
        "name": name,
        "format": fmt,
        "competition_stage_categories": [
            {
                "id": stage_id * 10,
                "name": "U15",
                "age_group_id": 44,
                "competition_brackets": [
                    {"id": bid, "name": bname, "gender": "male"}
                    for bid, bname in brackets
                ],
            }
        ],
    }


# Fest 2026's other stages, as the feed names them on 2026-11-28 (SB-1871).
FEST_STAGES = _stages_payload(
    [
        _stage(37, "Showcase", "group_play", [(701, "Group 12")]),
        _stage(42, "GA Cup Qualifier U15", "ranking", [(702, "Group C")]),
        _stage(40, "AD Cup", "knockout", [(703, "Bracket A"), (704, "Bracket B")]),
        _stage(39, "Showcase Consolation", "ranking", [(705, "Showcase Consolation")]),
        _stage(48, "Pro Player Pathway", "ranking", [(706, "Pro Player Pathway")]),
        _stage(43, "Somewhere New", "ranking", [(707, "Group Z")]),
    ],
    [
        _event(1, "66001", 701, competition_id=6),
        _event(2, "65355", 702, competition_id=4),
        _event(3, "66003", 703, competition_id=5, knockout_level=3),
        _event(4, "66004", 704, competition_id=5, knockout_level=0),
        _event(5, "66005", 703, competition_id=5, knockout_level=None),
        _event(6, "66006", 705, competition_id=6),
        _event(7, "66007", 706, competition_id=6),
        _event(8, "66008", 707, competition_id=4),
    ],
)


class TestFestStages:
    """Every Fest 2026 stage files with a round, not only Showcase (SB-1871)."""

    @pytest.fixture
    async def read(self):
        source, matches = await _by_key(_source(FEST_STAGES), ages=["U15"])
        return source, {k: m.to_message(CTX, now=NOW) for k, m in matches.items()}

    @pytest.mark.parametrize(
        ("game_key", "competition", "group", "round_key"),
        [
            # Showcase is groups of four: MT stores "Showcase · Group 12".
            ("66001", "Showcase", "Group 12", "group_stage"),
            # Group play: MT stores "GA Cup Qualifier · Group C".
            ("65355", "GA Cup Qualifier", "Group C", "group_stage"),
            # Knockout: the round from knockout_level, the bracket kept apart.
            ("66003", "AD Cup Bracket A", None, "round_of_16"),
            ("66004", "AD Cup Bracket B", None, "final"),
            ("66006", "Showcase Consolation", None, "consolation"),
            ("66007", "Pro Player Pathway", None, "showcase"),
        ],
    )
    async def test_each_stage_files_with_a_round(
        self, read, game_key, competition, group, round_key
    ):
        _, messages = read
        message = messages[game_key]
        assert (
            message.competition,
            message.tournament_group,
            message.tournament_round,
        ) == (competition, group, round_key)

    async def test_a_knockout_fixture_without_a_level_sends_no_round(self, read):
        source, messages = read
        assert messages["66005"].tournament_round is None
        assert messages["66005"].competition == "AD Cup Bracket A"
        assert source.unmapped["knockout level None in stage 'AD Cup'"] == 1

    async def test_an_unlisted_stage_is_reported_not_guessed(self, read):
        source, messages = read
        assert messages["66008"].tournament_round is None
        assert messages["66008"].competition == "Fest - GA Cup Qualifier"
        assert source.unmapped["stage 'Somewhere New'"] == 1

    async def test_no_round_order_without_a_bracket_position(self, read):
        _, messages = read
        assert messages["66004"].tournament_round_order is None

    def test_every_knockout_level_key_is_a_known_round(self):
        from src.scraper.tournament.mapping import MT_ROUND_KEYS

        keys = set(assist_event.KNOCKOUT_LEVEL_ROUNDS.values())
        keys |= {s.round_key for s in assist_event.ASSIST_STAGES.values()} - {None}
        assert keys <= MT_ROUND_KEYS

    async def test_a_bracketless_ga_cup_fixture_is_the_crossover(self):
        payload = _stages_payload(
            [_stage(42, "GA Cup Qualifier U15", "ranking", [(702, "Group C")])],
            [
                _event(2, "65355", 702, competition_id=4),
                _event(9, "66385", None, competition_id=4),
            ],
        )
        source, matches = await _by_key(_source(payload), ages=["U15"])
        message = matches["66385"].to_message(CTX, now=NOW)
        assert (message.competition, message.tournament_round) == (
            "GA Cup Qualifier",
            "crossover",
        )
        assert source.unmapped == {}

    async def test_another_bracketless_fixture_still_sends_no_round(self):
        payload = _stages_payload(
            [_stage(40, "AD Cup", "knockout", [(703, "Bracket A")])],
            [
                _event(3, "66003", 703, competition_id=5, knockout_level=3),
                _event(9, "66386", None, competition_id=5),
            ],
        )
        _, matches = await _by_key(_source(payload), ages=["U15"])
        assert matches["66386"].to_message(CTX, now=NOW).tournament_round is None


# The same stages as the feed renamed them by 2026-12-01 (SB-1926).
FEST_STAGES_RENAMED = _stages_payload(
    [
        _stage(51, "Group Play", "group_play", [(801, "Group 12")]),
        _stage(52, "Showcase Group Play", "group_play", [(802, "Group 40")]),
        _stage(53, "Group Play - Finals", "ranking", [(803, "Group Play - Finals")]),
        _stage(
            54,
            "Group Play - Consolation",
            "ranking",
            [(804, "Group Play - Consolation")],
        ),
        _stage(55, "MLS U15 GA Cup Qualifier", "ranking", [(805, "Group C")]),
        _stage(56, "MLS U16 GA Cup Qualifier", "knockout", [(806, "Bracket D")]),
        _stage(57, "MLSNP U16 GA Cup Qualifier", "ranking", [(807, "Group A")]),
        _stage(58, "MLSNP U16 GA Cup Qualifier Finals", "ranking", [(808, "Final 1")]),
        _stage(
            59,
            "MLSNP U16 GA Cup Qualifier Consolation",
            "ranking",
            [(809, "MLSNP U16 GA Cup Qualifier Consolation")],
        ),
    ],
    [
        _event(1, "67001", 801, competition_id=6),
        _event(2, "67002", 802, competition_id=6),
        _event(3, "67003", 803, competition_id=6),
        _event(4, "67004", 804, competition_id=6),
        _event(5, "67005", 805, competition_id=4),
        _event(6, "67006", 806, competition_id=4, knockout_level=2),
        _event(7, "67007", 807, competition_id=4),
        _event(8, "67008", 808, competition_id=4),
        _event(9, "67009", 809, competition_id=4),
    ],
)


class TestFestStagesRenamed:
    """The renamed stages file exactly as the ones they replaced (SB-1926)."""

    @pytest.fixture
    async def read(self):
        source, matches = await _by_key(_source(FEST_STAGES_RENAMED), ages=["U15"])
        return source, {k: m.to_message(CTX, now=NOW) for k, m in matches.items()}

    @pytest.mark.parametrize(
        ("game_key", "competition", "group", "round_key"),
        [
            # "Group Play" is also a known label: it must not fall through to
            # the feed's own "Fest - Showcase".
            ("67001", "Showcase", "Group 12", "group_stage"),
            ("67002", "Showcase", "Group 40", "group_stage"),
            ("67003", "Showcase H2H", None, "showcase"),
            ("67004", "Showcase Consolation", None, "consolation"),
            ("67005", "GA Cup Qualifier", "Group C", "group_stage"),
            ("67006", "GA Cup Qualifier Bracket D", None, "quarterfinal"),
            ("67007", "GA Cup Qualifier", "Group A", "group_stage"),
            ("67008", "GA Cup Qualifier", None, "placement_final"),
            ("67009", "GA Cup Qualifier", None, "consolation"),
        ],
    )
    async def test_each_renamed_stage_files_as_before(
        self, read, game_key, competition, group, round_key
    ):
        _, messages = read
        message = messages[game_key]
        assert (
            message.competition,
            message.tournament_group,
            message.tournament_round,
        ) == (competition, group, round_key)

    async def test_nothing_is_reported(self, read):
        source, _ = read
        assert source.unmapped == {}


BEST_OF = _stages_payload(
    [
        _stage(61, "Showcase", "group_play", [(811, "Group 3")]),
        _stage(62, "Best of East/West", "ranking", [(812, "Game 1")]),
    ],
    [
        _event(1, "68001", 811, competition_id=6),
        _event(2, "68002", 812, competition_id=6),
        # Not played yet: still skipped, never counted as undecided.
        _event(3, "68003", 812, competition_id=6, completed=False),
    ],
)


class TestAllStarGamesSkipped:
    """Best of East v Best of West are selections, not clubs: never sent."""

    async def test_only_the_club_match_is_sent(self):
        _, matches = await _by_key(_source(BEST_OF), ages=["U15"])
        assert set(matches) == {"68001"}

    async def test_counted_not_reported(self):
        source, _ = await _by_key(_source(BEST_OF), ages=["U15"])
        assert source.exhibition == 2
        assert source.undecided == 0
        assert source.unmapped == {}

    async def test_count_resets_each_fetch(self):
        source = _source(BEST_OF)
        await source.fetch(["U15"], START, END)
        await source.fetch(["U15"], START, END)
        assert source.exhibition == 2


def _with_events(*events, **season) -> dict:
    return {
        **FEST,
        "competition_season": {
            **FEST["competition_season"],
            **season,
            "events": list(events),
        },
    }


class TestFeedChecks:
    """What a changed feed would look like is a finding, never silence (SB-1878)."""

    async def test_an_undecided_fixture_is_counted_not_reported(self):
        source = _source(
            _with_events(
                _event(
                    1,
                    "1",
                    501,
                    home_squad_id=None,
                    away_squad_id=None,
                    home_organisation_id=None,
                    away_organisation_id=None,
                    home_squad_name="U13",
                    away_squad_name="U13",
                )
            )
        )
        assert await source.fetch(ALL_AGES, START, END) == []
        assert source.undecided == 1
        assert source.unmapped == {} and source.checks == {}

    async def test_squads_without_a_club_is_a_check(self):
        source = _source(
            _with_events(
                _event(1, "1", 501, away_organisation_id=999, home_squad_name="U13")
            )
        )
        await source.fetch(ALL_AGES, START, END)
        assert source.checks == {"fixture with squads but no club name": 1}
        assert source.undecided == 0

    async def test_a_finished_fixture_without_a_score_is_a_check(self):
        source = _source(
            _with_events(
                _event(
                    1,
                    "1",
                    501,
                    home_squad_name="U13",
                    away_squad_name="U13",
                    home_score=None,
                    away_score=None,
                )
            )
        )
        matches = await source.fetch(ALL_AGES, START, END)
        assert len(matches) == 1  # still sent, with no score
        assert source.checks == {"finished fixture with no score": 1}

    async def test_a_fixture_without_a_field_is_a_check(self):
        source = _source(
            _with_events(
                _event(
                    1,
                    "1",
                    501,
                    home_squad_name="U13",
                    away_squad_name="U13",
                    event_location_id=None,
                )
            )
        )
        await source.fetch(ALL_AGES, START, END)
        assert source.checks == {"fixture with no field": 1}

    async def test_a_feed_with_no_fixtures_is_a_check(self):
        source = _source(_with_events())
        assert await source.fetch(ALL_AGES, START, END) == []
        assert source.checks == {"feed lists no fixtures at all": 1}

    async def test_a_reshaped_fixture_fails_every_age_instead_of_crashing(self):
        broken = _event(1, "1", 501)
        del broken["start_time"]  # game_key-less rows are skipped on purpose
        source = _source(_with_events(broken))

        assert await source.fetch(["U13", "U15"], START, END) == []
        assert set(source.failures) == {"U13", "U15"}
        assert "could not be read" in source.failures["U15"]

    async def test_the_real_fest_fixtures_pass_every_check(self):
        source = _source(FEST)
        await source.fetch(ALL_AGES, START, END)
        assert source.checks == {}
