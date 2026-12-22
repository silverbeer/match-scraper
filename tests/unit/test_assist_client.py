"""Unit tests for the Kitman assist feed client (SB-818)."""

from datetime import date, datetime, timezone

import httpx
import pytest
from freezegun import freeze_time

from src.scraper.assist_client import (
    PLACEHOLDER_MIN_FIXTURES,
    AssistClient,
    AssistEvent,
    AssistFeedError,
    AssistIndex,
    AssistSchedule,
    feed_key,
    fetch_matches,
    league_feeds,
    season_suffix,
)

# Field-for-field copies of live payloads captured on 2026-08-24, trimmed to the
# teams and fixtures each test needs.

STANDINGS_PAYLOAD = {
    "competition_season": {
        "name": "League 26/27",
        "key": "mls-next-league-26-27",
        "competition_brackets": [
            {
                "id": 69,
                "name": "Florida",
                "age_group": {"id": 37, "name": "U14"},
                "standings": [
                    {
                        "position": 1,
                        "team": {
                            "organisation_id": 1367,
                            "squad_id": 5946,
                            "name": "Athletum FC Academy",
                        },
                    },
                    {
                        "position": 2,
                        "team": {
                            "organisation_id": 1345,
                            "squad_id": 5748,
                            "name": "South Florida Football Academy",
                        },
                    },
                ],
            },
            {
                "id": 68,
                "name": "Florida",
                "age_group": {"id": 36, "name": "U13"},
                "standings": [
                    {"team": {"squad_id": 5945, "name": "Athletum FC Academy"}},
                    {"team": {"squad_id": 5747, "name": "South Florida FA"}},
                ],
            },
            {
                "id": 41,
                "name": "Northeast",
                "age_group": {"id": 37, "name": "U14"},
                "standings": [
                    {"team": {"squad_id": 6001, "name": "Oakwood SC"}},
                    {"team": {"squad_id": 6002, "name": "IFA"}},
                ],
            },
        ],
    }
}

# Two Florida U14 fixtures a month apart, one Florida U13, one Northeast U14.
SCHEDULE_PAYLOAD = {
    "synced_at": "2026-08-24T11:50:08Z",
    "linked_competition_seasons": [
        {"name": "League 26/27", "key": "mls-next-league-26-27"}
    ],
    "events": [
        {
            "id": 5737160,
            "game_key": "26030",
            "start_time": "2026-09-05T13:00:00Z",
            "local_timezone": "America/New_York",
            "home_squad_id": 5748,
            "away_squad_id": 5946,
            "home_squad_name": "U14",
            "away_squad_name": "U14",
            "competition": {"id": 1605, "name": "League"},
            "competition_bracket_id": None,
            "completed": False,
            "home_organisation": {
                "id": 1345,
                "name": "South Florida Football Academy",
                "logo_full_path": "https://kitman.imgix.net/southfloridafa/crest.png",
            },
            "away_organisation": {
                "id": 1367,
                "name": "Athletum FC Academy",
                "logo_full_path": "https://kitman.imgix.net/athletumfc/logo.png",
            },
            "home_score": None,
            "away_score": None,
            "home_penalty_shootout_score": None,
            "away_penalty_shootout_score": None,
            "event_location": {"id": 279, "name": "Loggers Run Park - Field # 1"},
            "division": {"id": 2, "name": "MLS Next"},
            "round_number": None,
        },
        {
            "id": 5737999,
            "game_key": "26099",
            "start_time": "2026-10-10T16:00:00Z",
            "local_timezone": "America/New_York",
            "home_squad_id": 5946,
            "away_squad_id": 5748,
            "home_squad_name": "U14",
            "away_squad_name": "U14",
            "competition": {"id": 1605, "name": "League"},
            "completed": True,
            "home_organisation": {"id": 1367, "name": "Athletum FC Academy"},
            "away_organisation": {
                "id": 1345,
                "name": "South Florida Football Academy",
            },
            "home_score": 3,
            "away_score": 1,
            "event_location": {"id": 280, "name": "Loggers Run Park - Field # 2"},
            "division": {"id": 2, "name": "MLS Next"},
        },
        {
            "id": 5737161,
            "game_key": "26029",
            "start_time": "2026-09-05T13:00:00Z",
            "local_timezone": "America/New_York",
            "home_squad_id": 5747,
            "away_squad_id": 5945,
            "home_squad_name": "U13",
            "away_squad_name": "U13",
            "competition": {"id": 1605, "name": "League"},
            "completed": False,
            "home_organisation": {"id": 1345, "name": "South Florida FA"},
            "away_organisation": {"id": 1367, "name": "Athletum FC Academy"},
            "home_score": None,
            "away_score": None,
            "event_location": {"id": 279, "name": "Loggers Run Park - Field # 1"},
            "division": {"id": 2, "name": "MLS Next"},
        },
        {
            "id": 5740000,
            "game_key": "27001",
            "start_time": "2026-09-12T15:00:00Z",
            "local_timezone": "America/New_York",
            "home_squad_id": 6001,
            "away_squad_id": 6002,
            "home_squad_name": "U14",
            "away_squad_name": "U14",
            "competition": {"id": 1605, "name": "League"},
            "completed": False,
            "home_organisation": {"id": 900, "name": "Oakwood SC"},
            "away_organisation": {"id": 901, "name": "IFA"},
            "home_score": None,
            "away_score": None,
            "event_location": {"id": 500, "name": "Oakwood Field 1"},
            "division": {"id": 2, "name": "MLS Next"},
        },
    ],
}

# The SPA shell an unknown competition-season key answers with — a 200, not a 404.
SPA_SHELL = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8"/>'
    "<title>League Viewer</title></head><body><div id=root></div></body></html>"
)


def make_client(handler, **kwargs) -> AssistClient:
    """An AssistClient wired to an in-process transport."""
    transport = httpx.MockTransport(handler)
    http = httpx.AsyncClient(transport=transport)
    return AssistClient(season_year=2026, client=http, **kwargs)


def feed_handler(calls: list[str] | None = None):
    """Serve both live feeds, recording every path requested."""

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.path)
        if "/data/standings/" in request.url.path:
            return httpx.Response(200, json=STANDINGS_PAYLOAD)
        if "/data/schedule/" in request.url.path:
            return httpx.Response(200, json=SCHEDULE_PAYLOAD)
        return httpx.Response(404)

    return handler


class TestSeasonKeys:
    """Feed keys are derived from the season, never pinned."""

    @pytest.mark.parametrize(
        ("year", "expected"),
        [(2026, "26-27"), (2027, "27-28"), (2029, "29-30"), (2099, "99-00")],
    )
    def test_season_suffix(self, year: int, expected: str) -> None:
        assert season_suffix(year) == expected

    def test_feed_keys_match_live_platform(self) -> None:
        assert feed_key("league", 2026) == "mls-next-league-26-27"
        # Flex is a stage of the league document since v2 (SB-1492).
        assert feed_key("flex", 2026) == "mls-next-league-26-27"
        assert feed_key("academy", 2026) == "mls-next-2-academy-division-26-27"

    def test_unknown_feed_rejected(self) -> None:
        with pytest.raises(AssistFeedError, match="Unknown feed"):
            feed_key("reserves", 2026)

    def test_league_feeds(self) -> None:
        assert league_feeds("Homegrown") == ("league",)
        assert league_feeds("Academy") == ("academy",)

    def test_unknown_league_rejected(self) -> None:
        with pytest.raises(AssistFeedError, match="Unknown league"):
            league_feeds("Sunday Beer League")


class TestAssistIndex:
    """The standings feed is the only source of conference membership."""

    def test_brackets_keyed_by_division_and_age(self) -> None:
        index = AssistIndex.from_standings("k", STANDINGS_PAYLOAD)
        assert index.squads("Florida", "U14") == frozenset({5748, 5946})
        assert index.squads("Florida", "U13") == frozenset({5747, 5945})
        assert index.squads("Northeast", "U14") == frozenset({6001, 6002})

    def test_unknown_bracket_is_empty_not_an_error(self) -> None:
        index = AssistIndex.from_standings("k", STANDINGS_PAYLOAD)
        assert index.squads("Florida", "U19") == frozenset()
        assert index.squads("Atlantis", "U14") == frozenset()

    def test_divisions_and_age_groups(self) -> None:
        index = AssistIndex.from_standings("k", STANDINGS_PAYLOAD)
        assert index.divisions() == ["Florida", "Northeast"]
        assert index.age_groups() == ["U13", "U14"]
        assert index.age_groups("Northeast") == ["U14"]

    def test_a_squad_may_sit_in_two_brackets(self) -> None:
        """FC Dallas U17 is in both Frontier and Southeast (Pro Player Pathway)."""
        payload = {
            "competition_season": {
                "competition_brackets": [
                    {
                        "name": "Frontier",
                        "age_group": {"name": "U17"},
                        "standings": [{"team": {"squad_id": 5804}}],
                    },
                    {
                        "name": "Southeast (Pro Player Pathway)",
                        "age_group": {"name": "U17"},
                        "standings": [{"team": {"squad_id": 5804}}],
                    },
                ]
            }
        }
        index = AssistIndex.from_standings("k", payload)
        assert 5804 in index.squads("Frontier", "U17")
        assert 5804 in index.squads("Southeast (Pro Player Pathway)", "U17")

    def test_bracketless_standings_rejected(self) -> None:
        with pytest.raises(AssistFeedError, match="declared no brackets"):
            AssistIndex.from_standings("k", {"competition_season": {}})

    def test_incomplete_brackets_skipped(self) -> None:
        payload = {
            "competition_season": {
                "competition_brackets": [
                    {"name": "Florida", "standings": [{"team": {"squad_id": 1}}]},
                    {"age_group": {"name": "U14"}, "standings": []},
                    {
                        "name": "Northeast",
                        "age_group": {"name": "U14"},
                        "standings": [{"team": {"squad_id": 2}}, {"team": {}}],
                    },
                ]
            }
        }
        index = AssistIndex.from_standings("k", payload)
        assert index.divisions() == ["Northeast"]
        assert index.squads("Northeast", "U14") == frozenset({2})


# The payloads below were captured on 2026-08-24 and carry that week's fixture
# dates. Match.match_status is computed against the wall clock, so without a
# frozen one these assertions decay from "scheduled" to "tbd" the moment those
# dates pass — which is exactly what happened on 2026-09-05 (SB-1017). Freeze
# to the capture date so the tests keep asking the question they were written
# to ask.
@freeze_time("2026-08-24T12:00:00Z")
class TestAssistEvent:
    """Field mapping onto the scraper's Match model."""

    def test_local_datetime_uses_venue_timezone(self) -> None:
        event = AssistEvent.model_validate(SCHEDULE_PAYLOAD["events"][0])
        # 13:00 UTC in New York in September is 9am EDT.
        assert event.local_datetime == datetime(2026, 9, 5, 9, 0)
        assert event.local_datetime.tzinfo is None

    def test_unknown_timezone_falls_back_to_utc(self) -> None:
        raw = dict(SCHEDULE_PAYLOAD["events"][0], local_timezone="Mars/Olympus")
        assert AssistEvent.model_validate(raw).local_datetime == datetime(
            2026, 9, 5, 13, 0
        )

    def test_missing_timezone_falls_back_to_utc(self) -> None:
        raw = dict(SCHEDULE_PAYLOAD["events"][0], local_timezone=None)
        assert AssistEvent.model_validate(raw).local_datetime == datetime(
            2026, 9, 5, 13, 0
        )

    def test_to_match_uses_game_key_as_match_id(self) -> None:
        match = AssistEvent.model_validate(SCHEDULE_PAYLOAD["events"][0]).to_match()
        assert match.match_id == "26030"
        assert match.home_team == "South Florida Football Academy"
        assert match.away_team == "Athletum FC Academy"
        assert match.location == "Loggers Run Park - Field # 1"
        assert match.competition == "League"
        assert match.home_score is None
        assert match.match_status == "scheduled"

    def test_to_match_carries_scores(self) -> None:
        raw = dict(SCHEDULE_PAYLOAD["events"][1], start_time="2020-10-10T16:00:00Z")
        match = AssistEvent.model_validate(raw).to_match()
        assert (match.home_score, match.away_score) == (3, 1)
        assert match.has_score()
        assert match.match_status == "completed"

    def test_a_played_fixture_still_dated_ahead_reads_as_scheduled(self) -> None:
        """Match.match_status is driven by the clock, not the feed's ``completed``."""
        match = AssistEvent.model_validate(SCHEDULE_PAYLOAD["events"][1]).to_match()
        assert match.has_score()
        assert match.match_status == "scheduled"

    def test_to_match_rejects_a_fixture_with_no_club(self) -> None:
        raw = dict(SCHEDULE_PAYLOAD["events"][0], away_organisation=None)
        with pytest.raises(AssistFeedError, match="missing a club name"):
            AssistEvent.model_validate(raw).to_match()

    def test_to_match_carries_the_utc_kickoff(self) -> None:
        """SB-1203: San Diego FC home, 9am PDT is 16:00 UTC."""
        raw = dict(
            SCHEDULE_PAYLOAD["events"][0],
            start_time="2026-10-03T16:00:00Z",
            local_timezone="America/Los_Angeles",
        )
        match = AssistEvent.model_validate(raw).to_match()
        assert match.match_datetime == datetime(2026, 10, 3, 9, 0)
        assert match.scheduled_kickoff() == "2026-10-03T16:00:00Z"

    def test_postponed_fixture_sends_no_kickoff(self) -> None:
        match = AssistEvent.model_validate(SCHEDULE_PAYLOAD["events"][0]).to_match(
            postponed=True
        )
        assert match.scheduled_kickoff() is None

    def test_unknown_upstream_fields_are_ignored(self) -> None:
        raw = dict(SCHEDULE_PAYLOAD["events"][0], broadcast_partner="Apple TV")
        assert AssistEvent.model_validate(raw).game_key == "26030"


@pytest.mark.asyncio
class TestAssistClient:
    """Fetching, filtering and caching against a mocked transport."""

    async def test_filters_to_the_requested_bracket(self) -> None:
        async with make_client(feed_handler()) as client:
            matches = await client.get_matches(division="Florida", age_group="U14")
        assert [m.match_id for m in matches] == ["26030", "26099"]

    async def test_other_divisions_and_age_groups_excluded(self) -> None:
        async with make_client(feed_handler()) as client:
            northeast = await client.get_matches(division="Northeast", age_group="U14")
            u13 = await client.get_matches(division="Florida", age_group="U13")
        assert [m.match_id for m in northeast] == ["27001"]
        assert [m.match_id for m in u13] == ["26029"]

    async def test_date_window_is_inclusive_and_local(self) -> None:
        async with make_client(feed_handler()) as client:
            window = await client.get_matches(
                division="Florida",
                age_group="U14",
                start_date=date(2026, 9, 5),
                end_date=date(2026, 9, 5),
            )
        assert [m.match_id for m in window] == ["26030"]

    async def test_window_excludes_fixtures_outside_it(self) -> None:
        async with make_client(feed_handler()) as client:
            empty = await client.get_matches(
                division="Florida",
                age_group="U14",
                start_date=date(2026, 9, 6),
                end_date=date(2026, 10, 9),
            )
        assert empty == []

    async def test_open_ended_window(self) -> None:
        async with make_client(feed_handler()) as client:
            from_october = await client.get_matches(
                division="Florida", age_group="U14", start_date=date(2026, 10, 1)
            )
            until_september = await client.get_matches(
                division="Florida", age_group="U14", end_date=date(2026, 9, 30)
            )
        assert [m.match_id for m in from_october] == ["26099"]
        assert [m.match_id for m in until_september] == ["26030"]

    async def test_results_sorted_by_kickoff(self) -> None:
        async with make_client(feed_handler()) as client:
            matches = await client.get_matches(division="Florida", age_group="U14")
        assert [m.match_datetime for m in matches] == sorted(
            m.match_datetime for m in matches
        )

    async def test_feeds_downloaded_once_per_client(self) -> None:
        calls: list[str] = []
        async with make_client(feed_handler(calls)) as client:
            await client.get_matches(division="Florida", age_group="U14")
            await client.get_matches(division="Florida", age_group="U13")
            await client.get_matches(division="Northeast", age_group="U14")
        assert len(calls) == 2, calls

    async def test_unknown_bracket_returns_nothing(self) -> None:
        async with make_client(feed_handler()) as client:
            assert await client.get_matches(division="Atlantis", age_group="U14") == []

    async def test_academy_league_uses_the_academy_feed(self) -> None:
        calls: list[str] = []
        async with make_client(feed_handler(calls)) as client:
            await client.get_matches(
                division="Florida", age_group="U14", league="Academy"
            )
        assert all("academy-division-26-27" in path for path in calls), calls

    async def test_explicit_feeds_override_the_league(self) -> None:
        calls: list[str] = []
        async with make_client(feed_handler(calls)) as client:
            await client.get_matches(
                division="Florida", age_group="U14", league="Academy", feeds=["league"]
            )
        assert all("mls-next-league-26-27" in path for path in calls), calls

    async def test_synced_at_exposed_for_release_detection(self) -> None:
        async with make_client(feed_handler()) as client:
            assert await client.synced_at("league") == datetime(
                2026, 8, 24, 11, 50, 8, tzinfo=timezone.utc
            )

    async def test_html_shell_is_a_loud_failure(self) -> None:
        """An unknown season key answers 200 with the SPA, not a 404."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=SPA_SHELL)

        async with make_client(handler) as client:
            with pytest.raises(AssistFeedError, match="did not return JSON"):
                await client.index("league")

    async def test_html_shell_is_not_retried(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return httpx.Response(200, text=SPA_SHELL)

        async with make_client(handler) as client:
            with pytest.raises(AssistFeedError):
                await client.index("league")
        assert len(calls) == 1

    async def test_transport_errors_retried_then_raised(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return httpx.Response(503)

        client = make_client(handler)
        client.RETRY_DELAY_BASE = 0.0
        async with client:
            with pytest.raises(AssistFeedError, match="failed after 3 attempts"):
                await client.index("league")
        assert len(calls) == 3

    async def test_a_transient_failure_recovers(self) -> None:
        attempts: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            attempts.append(1)
            if "/data/standings/" in request.url.path and len(attempts) == 1:
                return httpx.Response(500)
            if "/data/standings/" in request.url.path:
                return httpx.Response(200, json=STANDINGS_PAYLOAD)
            return httpx.Response(200, json=SCHEDULE_PAYLOAD)

        client = make_client(handler)
        client.RETRY_DELAY_BASE = 0.0
        async with client:
            matches = await client.get_matches(division="Florida", age_group="U14")
        assert [m.match_id for m in matches] == ["26030", "26099"]

    async def test_one_bad_fixture_does_not_sink_the_target(self) -> None:
        broken = dict(SCHEDULE_PAYLOAD)
        broken["events"] = [
            dict(SCHEDULE_PAYLOAD["events"][0], home_organisation=None),
            SCHEDULE_PAYLOAD["events"][1],
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            if "/data/standings/" in request.url.path:
                return httpx.Response(200, json=STANDINGS_PAYLOAD)
            return httpx.Response(200, json=broken)

        async with make_client(handler) as client:
            matches = await client.get_matches(division="Florida", age_group="U14")
        assert [m.match_id for m in matches] == ["26099"]

    async def test_concurrent_targets_share_one_download(self) -> None:
        import asyncio

        calls: list[str] = []
        async with make_client(feed_handler(calls)) as client:
            await asyncio.gather(
                client.get_matches(division="Florida", age_group="U14"),
                client.get_matches(division="Florida", age_group="U13"),
                client.get_matches(division="Northeast", age_group="U14"),
            )
        assert len(calls) == 2, calls

    async def test_fetch_matches_wrapper(self, monkeypatch) -> None:
        transport = httpx.MockTransport(feed_handler())
        real_init = httpx.AsyncClient.__init__

        def patched_init(self, *args, **kwargs):
            kwargs["transport"] = transport
            real_init(self, *args, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "__init__", patched_init)
        matches = await fetch_matches("Florida", "U14", season_year=2026)
        assert [m.match_id for m in matches] == ["26030", "26099"]


@freeze_time("2026-09-06T12:00:00Z")
class TestShootout:
    """MLS NEXT Flex fixtures cannot end level — a draw goes to penalties (SB-1019)."""

    @staticmethod
    def _event(**overrides) -> AssistEvent:
        raw = dict(
            SCHEDULE_PAYLOAD["events"][1],
            start_time="2026-09-05T13:00:00Z",
            **overrides,
        )
        return AssistEvent.model_validate(raw)

    def test_a_shootout_after_a_draw_is_carried(self) -> None:
        match = self._event(
            home_score=1,
            away_score=1,
            home_penalty_shootout_score=4,
            away_penalty_shootout_score=2,
        ).to_match()
        assert (match.home_score, match.away_score) == (1, 1)
        assert (match.home_penalty_score, match.away_penalty_score) == (4, 2)

    def test_feed_zeros_mean_no_shootout(self) -> None:
        """The feed says 'never went to penalties' with zeros, not nulls."""
        match = self._event(
            home_score=1,
            away_score=1,
            home_penalty_shootout_score=0,
            away_penalty_shootout_score=0,
        ).to_match()
        assert (match.home_penalty_score, match.away_penalty_score) == (None, None)

    def test_a_decided_match_carries_no_penalties(self) -> None:
        """missing-table's CHECK constraint rejects penalties on a non-draw."""
        match = self._event(
            home_score=3,
            away_score=1,
            home_penalty_shootout_score=5,
            away_penalty_shootout_score=4,
        ).to_match()
        assert (match.home_penalty_score, match.away_penalty_score) == (None, None)

    def test_an_unplayed_fixture_carries_no_penalties(self) -> None:
        match = self._event(
            home_score=None,
            away_score=None,
            home_penalty_shootout_score=None,
            away_penalty_shootout_score=None,
        ).to_match()
        assert (match.home_penalty_score, match.away_penalty_score) == (None, None)


# ── postponements parked on the placeholder date (SB-1136) ───────────

PLACEHOLDER = "2027-06-08"  # a Tuesday


def _parked(i: int, **overrides) -> dict:
    """A filler fixture from some other bracket, parked on the placeholder."""
    event = {
        "id": 9_000_000 + i,
        "game_key": str(90_000 + i),
        "start_time": f"{PLACEHOLDER}T14:00:00Z",
        "local_timezone": "America/New_York",
        "home_squad_id": 8000 + 2 * i,
        "away_squad_id": 8001 + 2 * i,
        "completed": False,
        "home_organisation": {"id": 1, "name": f"Home {i}"},
        "away_organisation": {"id": 2, "name": f"Away {i}"},
    }
    event.update(overrides)
    return event


def placeholder_schedule(
    fillers: int = PLACEHOLDER_MIN_FIXTURES - 1, day: str = PLACEHOLDER
) -> dict:
    """SCHEDULE_PAYLOAD with Florida U14 fixture 26030 postponed onto ``day``."""
    moved = dict(SCHEDULE_PAYLOAD["events"][0], start_time=f"{day}T13:00:00Z")
    others = [_parked(i, start_time=f"{day}T14:00:00Z") for i in range(fillers)]
    return dict(
        SCHEDULE_PAYLOAD, events=[moved, *SCHEDULE_PAYLOAD["events"][1:], *others]
    )


def placeholder_handler(schedule: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        if "/data/standings/" in request.url.path:
            return httpx.Response(200, json=STANDINGS_PAYLOAD)
        if "/data/schedule/" in request.url.path:
            return httpx.Response(200, json=schedule)
        return httpx.Response(404)

    return handler


class TestPlaceholderDates:
    def test_a_crowded_unplayed_tuesday_is_the_placeholder(self) -> None:
        schedule = AssistSchedule.model_validate(placeholder_schedule())
        assert schedule.placeholder_dates() == frozenset({date(2027, 6, 8)})

    def test_below_the_threshold_is_just_a_midweek_date(self) -> None:
        schedule = AssistSchedule.model_validate(
            placeholder_schedule(fillers=PLACEHOLDER_MIN_FIXTURES - 2)
        )
        assert schedule.placeholder_dates() == frozenset()

    def test_a_crowded_weekend_is_a_matchday(self) -> None:
        schedule = AssistSchedule.model_validate(
            placeholder_schedule(day="2027-06-05")  # a Saturday
        )
        assert schedule.placeholder_dates() == frozenset()

    def test_a_result_parked_there_does_not_hide_the_placeholder(self) -> None:
        """The live placeholder holds 13 scored fixtures among its 103."""
        payload = placeholder_schedule()
        payload["events"][-1] = dict(
            payload["events"][-1], completed=True, home_score=2, away_score=0
        )
        schedule = AssistSchedule.model_validate(payload)
        assert schedule.placeholder_dates() == frozenset({date(2027, 6, 8)})


@pytest.mark.asyncio
@freeze_time("2026-09-28T12:00:00Z")
class TestPostponedFixtures:
    async def test_returned_outside_the_window_and_flagged(self) -> None:
        async with make_client(placeholder_handler(placeholder_schedule())) as client:
            matches = await client.get_matches(
                division="Florida",
                age_group="U14",
                start_date=date(2026, 9, 25),
                end_date=date(2026, 9, 28),
            )
        assert [(m.match_id, m.match_status) for m in matches] == [
            ("26030", "postponed")
        ]

    async def test_other_brackets_on_the_placeholder_stay_out(self) -> None:
        async with make_client(placeholder_handler(placeholder_schedule())) as client:
            matches = await client.get_matches(division="Northeast", age_group="U14")
        assert [m.match_id for m in matches] == ["27001"]

    async def test_a_scored_fixture_on_the_placeholder_is_not_pulled_in(self) -> None:
        payload = placeholder_schedule()
        payload["events"][0] = dict(
            payload["events"][0], completed=True, home_score=2, away_score=0
        )
        async with make_client(placeholder_handler(payload)) as client:
            matches = await client.get_matches(
                division="Florida",
                age_group="U14",
                start_date=date(2026, 9, 25),
                end_date=date(2026, 9, 28),
            )
        assert matches == []

    async def test_no_placeholder_changes_nothing(self) -> None:
        async with make_client(feed_handler()) as client:
            matches = await client.get_matches(
                division="Florida",
                age_group="U14",
                start_date=date(2026, 9, 25),
                end_date=date(2026, 9, 28),
            )
        assert matches == []

    async def test_get_events_keeps_to_its_window(self) -> None:
        """The release probe counts fixtures in a window; postponements are not."""
        async with make_client(placeholder_handler(placeholder_schedule())) as client:
            events = await client.get_events(
                division="Florida",
                age_group="U14",
                start_date=date(2026, 9, 25),
                end_date=date(2026, 9, 28),
            )
        assert events == []


# ---------------------------------------------------------------------------
# v2 standings document (SB-1492)
#
# Since 2026-11-01 the league standings document carries League and Flex as
# stages, names age groups by ID, and holds the fixtures with live scores. The
# schedule feed froze at 2026-10-29T17:20Z and the flex key answers with the
# SPA shell. Shapes below are trimmed copies of the live payload.
# ---------------------------------------------------------------------------

V2_STANDINGS = {
    "version": 2,
    "synced_at": "2026-11-02T01:20:09.134334Z",
    "competition_season": {
        "name": "League 26/27",
        "key": "mls-next-league-26-27",
        "competitions": [
            {"id": 1605, "name": "League"},
            {"id": 1606, "name": "League (Pro Player Pathway)"},
            {"id": 1607, "name": "MLS NEXT Flex"},
        ],
        "age_groups": [{"id": 44, "name": "U15"}, {"id": 43, "name": "U14"}],
        "organisations": [
            {"id": 10, "name": "FA Euro New York", "logo_url": "https://x/euro.png"},
            {"id": 11, "name": "TSF Academy", "logo_url": None},
        ],
        "event_locations": [{"id": 95, "name": "New Utrecht High School"}],
        "competition_season_stages": [
            {
                "id": 1,
                "name": "League",
                "competition_brackets": [
                    {
                        "id": 41,
                        "name": "Northeast",
                        "age_group_id": 44,
                        "standings": [
                            {"position": 1, "squad_id": 100, "organisation_id": 10},
                            {"position": 2, "squad_id": 101, "organisation_id": 11},
                        ],
                    }
                ],
            },
            {
                "id": 2,
                "name": "Flex",
                "competition_brackets": [
                    {
                        "id": 184,
                        "name": "Empire",
                        "age_group_id": 44,
                        "competition_ids": [1607],
                        "standings": [{"squad_id": 100}, {"squad_id": 101}],
                    }
                ],
            },
        ],
        "events": [
            {
                "id": 1,
                "game_key": "29278",
                "start_time": "2026-10-31T21:30:00Z",
                "local_timezone": "America/New_York",
                "home_squad_id": 100,
                "away_squad_id": 101,
                "home_squad_name": "U15",
                "away_squad_name": "U15",
                "competition_id": 1605,
                "competition_bracket_id": 41,
                "completed": True,
                "home_organisation_id": 10,
                "away_organisation_id": 11,
                "home_score": 3,
                "away_score": 3,
                "home_penalty_shootout_score": 0,
                "away_penalty_shootout_score": 0,
                "event_location_id": 95,
            },
            {
                # Same squads, Flex competition: must stay out of League.
                "id": 2,
                "game_key": "26207",
                "start_time": "2026-10-31T12:00:00Z",
                "local_timezone": "America/New_York",
                "home_squad_id": 101,
                "away_squad_id": 100,
                "competition_id": 1607,
                "competition_bracket_id": 184,
                "completed": True,
                "home_organisation_id": 11,
                "away_organisation_id": 10,
                "home_score": 1,
                "away_score": 1,
                "home_penalty_shootout_score": 4,
                "away_penalty_shootout_score": 3,
                "event_location_id": 95,
            },
            {
                # Bracketless League fixture: placed by its competition.
                "id": 3,
                "game_key": "29999",
                "start_time": "2026-11-07T15:00:00Z",
                "local_timezone": "America/New_York",
                "home_squad_id": 100,
                "away_squad_id": 101,
                "competition_id": 1605,
                "completed": False,
                "home_organisation_id": 10,
                "away_organisation_id": 11,
                "event_location_id": None,
            },
        ],
    },
}

# What the frozen v1 schedule feed still serves: stale, unscored.
STALE_SCHEDULE = {
    "synced_at": "2026-10-29T17:20:07Z",
    "events": [
        dict(
            SCHEDULE_PAYLOAD["events"][3],
            game_key="29278",
            home_squad_id=100,
            away_squad_id=101,
        )
    ],
}


def v2_handler(calls: list[str] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request.url.path)
        path = request.url.path
        if path.endswith("/standings/mls-next-league-26-27.json"):
            return httpx.Response(200, json=V2_STANDINGS)
        if path.endswith("/schedule/mls-next-league-26-27.json"):
            return httpx.Response(200, json=STALE_SCHEDULE)
        return httpx.Response(200, text=SPA_SHELL)

    return handler


class TestV2Index:
    def test_league_stage_brackets(self) -> None:
        index = AssistIndex.from_standings("k", V2_STANDINGS, "League")
        assert index.squads("Northeast", "U15") == frozenset({100, 101})
        assert index.divisions() == ["Northeast"]

    def test_flex_stage_brackets(self) -> None:
        index = AssistIndex.from_standings("k", V2_STANDINGS, "Flex")
        assert index.divisions() == ["Empire"]
        assert index.age_groups() == ["U15"]

    def test_no_stage_reads_every_stage(self) -> None:
        index = AssistIndex.from_standings("k", V2_STANDINGS)
        assert index.divisions() == ["Empire", "Northeast"]

    def test_unknown_stage_rejected(self) -> None:
        with pytest.raises(AssistFeedError, match="stage 'Cup'"):
            AssistIndex.from_standings("k", V2_STANDINGS, "Cup")


class TestV2Schedule:
    def test_v1_document_yields_none(self) -> None:
        assert AssistSchedule.from_standings(STANDINGS_PAYLOAD, "League") is None

    def test_league_stage_excludes_flex_fixtures(self) -> None:
        schedule = AssistSchedule.from_standings(V2_STANDINGS, "League")
        assert [e.game_key for e in schedule.events] == ["29278", "29999"]

    def test_flex_stage_excludes_league_fixtures(self) -> None:
        schedule = AssistSchedule.from_standings(V2_STANDINGS, "Flex")
        assert [e.game_key for e in schedule.events] == ["26207"]

    def test_ids_joined_back_to_names(self) -> None:
        schedule = AssistSchedule.from_standings(V2_STANDINGS, "League")
        match = schedule.events[0].to_match()
        assert match.home_team == "FA Euro New York"
        assert match.away_team == "TSF Academy"
        assert (match.home_score, match.away_score) == (3, 3)
        assert match.location == "New Utrecht High School"
        assert match.competition == "League"
        assert schedule.synced_at == datetime(
            2026, 11, 2, 1, 20, 9, 134334, tzinfo=timezone.utc
        )

    def test_flex_shootout_carried(self) -> None:
        schedule = AssistSchedule.from_standings(V2_STANDINGS, "Flex")
        match = schedule.events[0].to_match()
        assert (match.home_penalty_score, match.away_penalty_score) == (4, 3)
        assert match.competition == "MLS NEXT Flex"

    def test_fixture_without_match_id_is_skipped_not_fatal(self) -> None:
        # SB-1653: six future Academy U19 fixtures had no game_key yet, and
        # one such row used to fail validation for the whole feed.
        import copy

        doc = copy.deepcopy(V2_STANDINGS)
        events = doc["competition_season"]["events"]
        keyless = copy.deepcopy(events[0])
        keyless.pop("game_key")
        keyless["id"] = keyless["id"] + 1_000_000
        events.append(keyless)

        schedule = AssistSchedule.from_standings(doc, "League")
        assert [e.game_key for e in schedule.events] == ["29278", "29999"]

    def test_display_name_is_sent_instead_of_the_club(self) -> None:
        """SB-2299: mlssoccer.com shows the alias, so MT must get the alias.

        Live example: organisation 1834 "Northern Virginia Alliance" plays the
        Academy Division as "Loudoun Soccer Club" (match 44956).
        """
        import copy

        doc = copy.deepcopy(V2_STANDINGS)
        event = doc["competition_season"]["events"][0]
        event["home_alias"] = {
            "name": "Loudoun Soccer Club",
            "logo_url": "https://x/loudoun.png",
        }

        schedule = AssistSchedule.from_standings(doc, "League")
        match = schedule.events[0].to_match()
        assert match.home_team == "Loudoun Soccer Club"
        assert match.away_team == "TSF Academy"  # no alias: the club's name
        # The club stays reachable for anything keyed on the organisation.
        assert schedule.events[0].home_organisation.name == "FA Euro New York"

    @pytest.mark.parametrize("alias", [None, {}, {"name": None}, {"name": "  "}])
    def test_empty_display_name_falls_back_to_the_club(self, alias) -> None:
        import copy

        doc = copy.deepcopy(V2_STANDINGS)
        doc["competition_season"]["events"][0]["home_alias"] = alias

        schedule = AssistSchedule.from_standings(doc, "League")
        assert schedule.events[0].to_match().home_team == "FA Euro New York"

    def test_display_name_rescues_a_fixture_with_no_club(self) -> None:
        raw = dict(
            SCHEDULE_PAYLOAD["events"][0],
            away_organisation=None,
            away_alias={"name": "Dallas Hornets East"},
        )
        assert AssistEvent.model_validate(raw).to_match().away_team == (
            "Dallas Hornets East"
        )

    def test_v1_feed_skips_fixture_without_match_id(self) -> None:
        schedule = AssistSchedule.model_validate(
            {"events": [{"id": 1, "start_time": "2026-11-08T14:00:00Z"}]}
        )
        assert schedule.events == []


class TestV2Client:
    async def test_scores_come_from_standings_not_the_frozen_schedule(self) -> None:
        calls: list[str] = []
        async with make_client(v2_handler(calls)) as client:
            matches = await client.get_matches(
                division="Northeast",
                age_group="U15",
                start_date=date(2026, 10, 31),
                end_date=date(2026, 10, 31),
            )
        assert [(m.match_id, m.home_score, m.away_score) for m in matches] == [
            ("29278", 3, 3)
        ]
        assert not any("/schedule/" in path for path in calls), calls

    async def test_league_and_flex_share_one_download(self) -> None:
        calls: list[str] = []
        async with make_client(v2_handler(calls)) as client:
            await client.get_matches(division="Northeast", age_group="U15")
            flex = await client.get_matches(
                division="Empire", age_group="U15", league="Flex"
            )
        assert [m.match_id for m in flex] == ["26207"]
        assert calls == ["/data/standings/mls-next-league-26-27.json"], calls

    async def test_synced_at_reads_the_live_document(self) -> None:
        async with make_client(v2_handler()) as client:
            assert (await client.synced_at("flex")).date() == date(2026, 11, 2)
