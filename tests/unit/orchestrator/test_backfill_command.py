"""`match-scraper-agent backfill`, with a fake feed, MT and queue (SB-1786)."""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest
from freezegun import freeze_time
from typer.testing import CliRunner

from src.orchestrator import cli
from src.orchestrator.completeness import FeedEvent, FeedRead, MtReadError, MtRow
from src.scraper.models import Match

pytestmark = pytest.mark.usefixtures("no_network")

runner = CliRunner()

PLACEHOLDER = date(2027, 6, 8)


def _event(
    game_key: str,
    *,
    league="Flex",
    division="Southeast",
    completed=True,
    day=date(2026, 9, 13),
    on_placeholder=False,
):
    match = Match(
        match_id=game_key,
        match_datetime=datetime(day.year, day.month, day.day, 10, 0),
        home_team="Queen City Mutiny FC",
        # One opponent per game key: two events with the same teams, bracket
        # and date are one fixture listed twice (SB-2308).
        away_team=f"Nashville United Soccer Academy {game_key}",
        home_score=1 if completed else None,
        away_score=1 if completed else None,
        home_penalty_score=4 if completed else None,
        away_penalty_score=2 if completed else None,
        postponed=on_placeholder,
    )
    return FeedEvent(
        game_key=game_key,
        league=league,
        match_type="Flex" if league == "Flex" else "League",
        division=division,
        age_group="U16",
        match_date=day,
        completed=completed,
        on_placeholder=on_placeholder,
        match=match,
    )


def _row(match_id: str, mt_id: int = 1) -> MtRow:
    return MtRow(
        id=mt_id,
        match_id=match_id,
        match_date=date(2026, 9, 13),
        match_status="completed",
        match_type_name="Flex",
        league_name="Flex",
    )


class FakeQueue:
    instances: list[FakeQueue] = []
    reachable = True
    fail_on: set[str] = set()

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.submitted: list[dict] = []
        FakeQueue.instances.append(self)

    def check_connection(self):
        return FakeQueue.reachable

    def submit_match(self, match_data):
        if match_data["external_match_id"] in FakeQueue.fail_on:
            raise RuntimeError("broker said no")
        self.submitted.append(match_data)
        # The worker "lands" it, so the confirming re-read finds it.
        World.landed.add(match_data["external_match_id"])
        return "task-id"


class World:
    """What the fake feed and the fake MT hold."""

    events: list[FeedEvent] = []
    rows: list[MtRow] = []
    landed: set[str] = set()
    land_on_submit = True
    alerts: list[str] = []
    notes: list[str] = []
    # The record fields of each alert: alert_kind, keys, context (SB-2313).
    meta: list[dict] = []
    mt_reads = 0
    # Raise on these reads (1-based): an MT outage.
    fail_reads: set[int] = set()


def _fake_read_feed(client, leagues):
    async def run():
        events = [e for e in World.events if e.league in leagues]
        return FeedRead(
            events=events,
            placeholders=frozenset({PLACEHOLDER}),
            game_keys=frozenset(e.game_key for e in events),
        )

    return run()


def _fake_fetch(api_url, api_key, pages, expect_days=(), client=None):
    World.mt_reads += 1
    if World.mt_reads in World.fail_reads:
        raise MtReadError("/api/matches returned no rows")
    landed = World.landed if World.land_on_submit else set()
    return World.rows + [_row(key, 1000 + i) for i, key in enumerate(sorted(landed))]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    World.events, World.rows, World.landed = [], [], set()
    World.land_on_submit, World.alerts, World.mt_reads = True, [], 0
    World.notes = []
    World.meta = []
    World.fail_reads = set()
    FakeQueue.instances, FakeQueue.reachable, FakeQueue.fail_on = [], True, set()
    monkeypatch.setenv(
        "AGENT_RABBITMQ_URL", "amqp://u:s3cret-pw@mq.example.test:5672//"
    )
    monkeypatch.setenv("AGENT_QUEUE_NAME", "matches.prod")
    monkeypatch.setenv("AGENT_MISSING_TABLE_API_URL", "https://api.missingtable.com")
    monkeypatch.setenv("AGENT_COMPLETENESS_STATE_PATH", str(tmp_path / "gaps.json"))
    monkeypatch.setenv("AGENT_OPEN_ITEMS_PATH", str(tmp_path / "open-items.json"))
    monkeypatch.delenv("AGENT_EXCHANGE_NAME", raising=False)
    monkeypatch.setattr("src.celery.queue_client.MatchQueueClient", FakeQueue)
    monkeypatch.setattr("src.orchestrator.completeness.read_feed", _fake_read_feed)
    monkeypatch.setattr("src.orchestrator.completeness.fetch_mt_rows", _fake_fetch)
    # The season, pinned, so the default window does not move with the clock.
    monkeypatch.setattr("src.orchestrator.tools.SEASON_START", date(2026, 8, 1))
    monkeypatch.setattr(
        cli,
        "_send_alert",
        lambda settings, message, subject, kind="alert", **record: (
            World.alerts.append(message)
            if kind == "alert"
            else World.notes.append(message)
        )
        or World.meta.append(record)
        or True,
    )
    with freeze_time("2026-11-26 12:00:00"):
        yield


def _run(*args):
    """The default, full-scope run — the one the CronJob makes."""
    return runner.invoke(cli.app, ["backfill", *args])


def _submit(*args):
    return _run("--submit", "--confirm-wait", "0", *args)


def _published() -> list[dict]:
    return [m for q in FakeQueue.instances for m in q.submitted]


def _state(tmp_path) -> dict:
    return json.loads((tmp_path / "gaps.json").read_text())


class TestDryRun:
    def test_never_publishes_and_never_alerts(self, tmp_path):
        World.events = [_event("26329"), _event("26330")]

        result = _run()

        assert result.exit_code == 10, result.output
        assert FakeQueue.instances == []
        assert World.alerts == []
        assert not (tmp_path / "gaps.json").exists()
        assert "DRY RUN" in result.output

    def test_prints_the_target_counts_and_one_line_per_gap(self):
        World.events = [_event("26329"), _event("26330"), _event("1", completed=False)]
        World.rows = [_row("26330")]

        result = _run()

        assert "MT API: api.missingtable.com" in result.output
        assert "broker mq.example.test:5672, queue 'matches.prod'" in result.output
        assert "s3cret-pw" not in result.output
        assert "Official results not in MT: 1" in result.output
        assert "1  Flex Southeast U16" in result.output
        assert "26329  2026-09-13  Flex Southeast U16" in result.output
        assert "1-1 (p 4-2)  action=create" in result.output
        assert "26330  2026" not in result.output

    def test_nothing_missing_exits_clean(self):
        World.events = [_event("26329")]
        World.rows = [_row("26329")]

        result = _run()

        assert result.exit_code == 0, result.output
        assert "Nothing missing." in result.output

    def test_league_filter(self):
        World.events = [_event("26329"), _event("30000", league="Homegrown")]

        result = _run("--league", "Homegrown")

        assert "30000" in result.output
        assert "26329" not in result.output

    def test_an_unknown_league_is_refused(self):
        result = _run("--league", "ECNL")
        assert result.exit_code == 1

    def test_academy_is_backfilled(self):
        # Academy joined the nightly check in SB-2307.
        World.events = [_event("26329"), _event("40000", league="Academy")]

        result = _run("--league", "Academy")

        assert result.exit_code == 10, result.output
        assert "40000" in result.output
        assert "26329" not in result.output

    def test_the_default_includes_academy(self):
        World.events = [_event("40000", league="Academy", division="Desert")]

        result = _run()

        assert "40000" in result.output


class TestPublishGuard:
    def test_a_prod_queue_with_a_local_api_is_refused_before_anything(
        self, monkeypatch
    ):
        monkeypatch.setenv("AGENT_MISSING_TABLE_API_URL", "http://localhost:8000")
        World.events = [_event("26329")]

        result = _run("--submit")

        assert result.exit_code == 1
        assert "Refusing to publish" in result.output
        assert FakeQueue.instances == []
        assert World.mt_reads == 0

    def test_a_prod_api_with_a_local_queue_is_refused(self, monkeypatch):
        monkeypatch.setenv("AGENT_QUEUE_NAME", "matches.local")

        result = _run("--submit")

        assert result.exit_code == 1
        assert FakeQueue.instances == []

    def test_an_unreachable_broker_stops_the_run(self):
        FakeQueue.reachable = False

        result = _submit()

        assert result.exit_code == 1
        assert World.mt_reads == 0


class TestSubmit:
    def test_sends_each_gap_through_the_shared_builder(self):
        World.events = [_event("26329"), _event("26330")]
        World.rows = [_row("26330")]

        result = _submit()

        assert result.exit_code == 10, result.output
        (sent,) = _published()
        assert sent["external_match_id"] == "26329"
        assert sent["match_type"] == "Flex"
        assert sent["league"] == "Flex"
        assert sent["division"] == "Southeast"
        assert (sent["home_penalty_score"], sent["away_penalty_score"]) == (4, 2)
        assert "Sent but still not in MT: 0" in result.output

    def test_a_gap_sent_and_landed_is_a_notification(self):
        # Nothing for a person to do: #sb-notify, not #sb-alerts (SB-2312).
        World.events = [_event("26329")]

        _submit()

        assert World.alerts == []
        (note,) = World.notes
        assert "were not in MT" in note
        assert "26329" in note
        assert "Southeast U16: 1" in note

    def test_a_gap_that_does_not_land_alerts(self):
        World.events = [_event("26329")]
        World.land_on_submit = False

        _submit()

        (alert,) = World.alerts
        assert "26329" in alert

    def test_records_state_for_the_next_run_and_the_digest(self, tmp_path):
        World.events = [_event("26329")]
        World.land_on_submit = False

        _submit()

        state = json.loads((tmp_path / "gaps.json").read_text())
        assert state["found"] == ["26329"]
        assert state["still_missing"] == ["26329"]

    def test_a_gap_missing_on_two_runs_in_a_row_is_louder(self):
        World.events = [_event("26329")]
        World.land_on_submit = False

        _submit()
        _submit()

        first, second = World.alerts
        assert "still not in MT after a backfill" not in first
        assert "still not in MT after a backfill" in second

    def test_a_clean_run_clears_the_state(self, tmp_path):
        World.events = [_event("26329")]
        World.rows = [_row("26329")]

        result = _submit()

        assert result.exit_code == 0
        assert World.alerts == []
        state = json.loads((tmp_path / "gaps.json").read_text())
        assert state["still_missing"] == []

    def test_an_mt_only_result_is_listed_never_deleted(self):
        World.events = [_event("26329")]
        World.rows = [_row("26329"), _row("77777", mt_id=2)]

        result = _submit()

        assert "MT results the feed does not have (never deleted): 1" in result.output
        assert "77777" in result.output
        assert _published() == []


class TestMaxChanges:
    def test_over_the_limit_publishes_nothing(self):
        World.events = [_event(str(26000 + i)) for i in range(3)]

        result = _submit("--max-changes", "2")

        assert result.exit_code == 1
        assert _published() == []
        assert "more than --max-changes 2" in result.output
        (alert,) = World.alerts
        assert "Not sent" in alert

    def test_at_the_limit_publishes(self):
        World.events = [_event(str(26000 + i)) for i in range(2)]

        result = _submit("--max-changes", "2")

        assert result.exit_code == 10, result.output
        assert len(_published()) == 2

    def test_a_dry_run_says_submit_would_refuse(self):
        World.events = [_event(str(26000 + i)) for i in range(3)]

        result = _run("--max-changes", "2")

        assert result.exit_code == 10
        assert "--submit would refuse" in result.output
        assert FakeQueue.instances == []


class TestOpenItems:
    """A finding only a person can settle alerts once, then the digest has it."""

    PARKED = staticmethod(lambda: _event("28249", day=PLACEHOLDER, on_placeholder=True))

    def _ledger(self, tmp_path) -> dict:
        return json.loads((tmp_path / "open-items.json").read_text())["items"]

    def test_alerts_the_first_night_only(self, tmp_path):
        World.events = [self.PARKED()]

        _submit()
        assert len(World.alerts) == 1
        assert "28249" in World.alerts[0]

        World.alerts = []
        _submit()
        assert World.alerts == []
        assert World.notes == []
        assert "results:28249" in self._ledger(tmp_path)

    def test_a_known_item_is_left_out_of_an_alert_for_something_else(self, tmp_path):
        World.events = [self.PARKED()]
        _submit()
        World.alerts = []

        World.events = [self.PARKED(), _event("26329")]
        World.land_on_submit = False
        _submit()

        (alert,) = World.alerts
        assert "26329" in alert
        assert "28249" not in alert

    def test_a_resolved_item_drops_off(self, tmp_path):
        World.events = [self.PARKED()]
        _submit()
        World.events = []
        _submit()
        assert self._ledger(tmp_path) == {}

    def test_a_narrowed_run_does_not_touch_the_ledger(self, tmp_path):
        World.events = [self.PARKED()]
        _submit("--league", "Flex")
        assert not (tmp_path / "open-items.json").exists()


class TestNeedsAPerson:
    def test_a_placeholder_result_is_listed_not_sent(self, tmp_path):
        World.events = [
            _event("26329"),
            _event("28249", day=PLACEHOLDER, on_placeholder=True),
        ]

        result = _submit()

        assert [m["external_match_id"] for m in _published()] == ["26329"]
        assert "needs a person: result on placeholder date" in result.output
        (alert,) = World.alerts
        assert "Needs a person, result on placeholder date" in alert
        assert "28249" in alert
        # The record names the problem: the kind and the parked key (SB-2313).
        (meta,) = World.meta
        assert meta["alert_kind"] == "results-missing"
        assert meta["keys"] == ["28249"]
        assert meta["context"]["placeholder"] == ["28249"]
        state = _state(tmp_path)
        assert state["submitted"] == ["26329"]
        assert state["still_missing"] == ["28249"]

    def test_a_placeholder_result_is_listed_in_the_dry_run(self):
        World.events = [_event("28249", day=PLACEHOLDER, on_placeholder=True)]

        result = _run()

        assert "Needs a person: result on placeholder date: 1" in result.output
        assert "Dry run: 0 would be sent" in result.output

    def test_a_result_with_no_bracket_is_listed_not_sent(self, tmp_path):
        World.events = [_event("26329", division=None)]

        result = _submit()

        assert _published() == []
        assert "not sendable: no bracket" in result.output
        (alert,) = World.alerts
        assert "Not sendable, no bracket" in alert
        assert _state(tmp_path)["submitted"] == []


class TestRepeats:
    def test_only_what_was_sent_last_run_can_repeat(self):
        # Never sent (no bracket), so missing again is not "a send that did
        # not land".
        World.events = [_event("26329", division=None)]

        _submit()
        _submit()

        assert all("after a backfill" not in alert for alert in World.alerts)

    def test_a_failed_send_is_reported_and_does_not_repeat(self, tmp_path):
        World.events = [_event("26329"), _event("26330")]
        FakeQueue.fail_on = {"26330"}

        result = _submit()

        assert "26330  send failed" in result.output
        (alert,) = World.alerts
        assert "Send failed" in alert
        state = _state(tmp_path)
        assert state["submitted"] == ["26329"]
        assert state["still_missing"] == ["26330"]

        _submit()
        assert "after a backfill" not in World.alerts[1]

    def test_naming_every_league_is_full_scope(self, tmp_path):
        # The nightly CronJob passes --league for each league; it must still
        # write state, or the repeat alert and the digest line never fire.
        World.events = [_event("26329")]
        World.land_on_submit = False

        _submit("--league", "Homegrown", "--league", "Flex", "--league", "Academy")

        state = json.loads((tmp_path / "gaps.json").read_text())
        assert state["found"] == ["26329"]

    def test_leaving_out_academy_is_a_narrowed_run(self, tmp_path):
        # The CronJob named Homegrown and Flex before SB-2307. Run that way
        # now, it covers only part of the scope and must not write state.
        World.events = [_event("26329")]
        World.land_on_submit = False

        _submit("--league", "Homegrown", "--league", "Flex")

        assert not (tmp_path / "gaps.json").exists()

    def test_a_narrowed_run_writes_no_state(self, tmp_path):
        World.events = [_event("26329")]
        World.land_on_submit = False

        _submit("--league", "Flex")
        _submit("--from", "2026-09-01")

        assert not (tmp_path / "gaps.json").exists()
        assert len(_published()) == 2


class TestMtOutage:
    def test_a_failed_read_sends_nothing_and_alerts(self):
        World.events = [_event("26329")]
        World.fail_reads = {1}

        result = _submit()

        assert result.exit_code == 1
        assert _published() == []
        (alert,) = World.alerts
        assert "could not read missing" in alert

    def test_a_failed_confirm_is_not_everything_missing(self, tmp_path):
        World.events = [_event("26329")]
        World.fail_reads = {2}

        result = _submit()

        assert "Could not re-read missing-table to confirm" in result.output
        (alert,) = World.alerts
        assert "Could not re" in alert
        assert "still not in MT" not in alert

    def test_a_confirm_that_recovers_is_used(self, monkeypatch):
        monkeypatch.setattr("time.sleep", lambda seconds: None)
        World.events = [_event("26329")]
        World.fail_reads = {2}

        result = _submit("--confirm-wait", "60")

        assert "Sent but still not in MT: 0" in result.output


# --- `match-scraper-agent fixtures` (SB-2304) ------------------------------
#
# Same fake feed, MT and queue. The clock is frozen at 2026-11-26.

SPRING = date(2027, 3, 13)


def _fixtures(*args):
    return runner.invoke(cli.app, ["fixtures", *args])


def _fixtures_submit(*args):
    return _fixtures("--submit", "--confirm-wait", "0", *args)


class TestFixturesCommand:
    def test_dry_run_lists_and_never_publishes(self):
        World.events = [_event("47001", completed=False, day=SPRING)]

        result = _fixtures()

        assert result.exit_code == 10, result.output
        assert "DRY RUN" in result.output
        assert "Upcoming fixtures not in MT: 1" in result.output
        assert "47001  2027-03-13  Flex Southeast U16" in result.output
        assert "Dry run: 1 would be sent with --submit." in result.output
        assert FakeQueue.instances == []
        assert World.alerts == []

    def test_sends_unscored_and_stays_quiet_when_it_lands(self):
        World.events = [
            _event("47001", completed=False, day=SPRING),
            _event("47002", completed=False, day=SPRING),
        ]
        World.rows = [_row("47002")]

        result = _fixtures_submit()

        assert result.exit_code == 10, result.output
        (sent,) = _published()
        assert sent["external_match_id"] == "47001"
        assert sent["home_score"] is None and sent["away_score"] is None
        assert sent["match_status"] == "scheduled"
        assert "Sent but still not in MT: 0" in result.output
        assert World.alerts == []

    def test_a_result_dated_ahead_goes_in_unscored(self):
        World.events = [_event("47938", completed=True, day=SPRING)]

        result = _fixtures_submit()

        (sent,) = _published()
        assert sent["home_score"] is None
        assert sent["home_penalty_score"] is None
        assert "sent unscored: 47938" in result.output

    def test_played_results_are_not_its_business(self):
        World.events = [_event("26329")]  # completed, 2026-09-13

        result = _fixtures_submit()

        assert result.exit_code == 0, result.output
        assert "Nothing missing." in result.output
        assert _published() == []

    def test_defaults_to_all_three_leagues(self):
        World.events = [
            _event(
                "1", league="Academy", division="Desert", completed=False, day=SPRING
            ),
            _event("2", league="Homegrown", completed=False, day=SPRING),
        ]

        result = _fixtures()

        assert "2  2027-03-13  Homegrown" in result.output
        assert "1  2027-03-13  Academy Desert U16" in result.output

    def test_academy_on_request(self):
        World.events = [
            _event(
                "1", league="Academy", division="Desert", completed=False, day=SPRING
            )
        ]

        result = _fixtures("--league", "Academy")

        assert "1  2027-03-13  Academy Desert U16" in result.output

    def test_an_unknown_league_is_refused(self):
        result = _fixtures("--league", "ECNL")
        assert result.exit_code == 1

    def test_a_feed_duplicate_is_listed_not_sent_or_alerted(self):
        # Same fixture, two game keys: MT has it under 39016 (SB-2308).
        twin = _event("39016", completed=False, day=SPRING)
        World.events = [
            twin,
            twin.model_copy(update={"game_key": "6514"}),
        ]
        World.rows = [_row("39016")]

        result = _fixtures_submit()

        assert result.exit_code == 0, result.output
        assert "Feed duplicates of a fixture MT has, not sent: 6514" in result.output
        assert _published() == []
        assert World.alerts == []

    def test_over_the_limit_publishes_nothing_and_alerts(self):
        World.events = [
            _event(str(n), completed=False, day=SPRING) for n in range(47001, 47004)
        ]

        result = _fixtures_submit("--max-changes", "2")

        assert result.exit_code == 1
        assert _published() == []
        (alert,) = World.alerts
        assert "more than \\-\\-max\\-changes 2" in alert

    def test_a_raised_limit_loads_the_backlog(self):
        World.events = [
            _event(str(n), completed=False, day=SPRING) for n in range(47001, 47004)
        ]

        result = _fixtures_submit("--max-changes", "3")

        assert result.exit_code == 10, result.output
        assert len(_published()) == 3

    def test_a_fixture_that_does_not_land_alerts(self):
        World.land_on_submit = False
        World.events = [_event("47001", completed=False, day=SPRING)]

        result = _fixtures_submit()

        assert "Sent but still not in MT: 1" in result.output
        (alert,) = World.alerts
        assert "47001" in alert

    def test_no_bracket_is_listed_not_sent_and_alerts(self):
        World.events = [_event("47001", completed=False, day=SPRING, division=None)]

        result = _fixtures_submit()

        assert _published() == []
        assert "not sendable: no bracket" in result.output
        (alert,) = World.alerts
        assert "no bracket" in alert

    def test_a_failed_read_sends_nothing_and_alerts(self):
        World.events = [_event("47001", completed=False, day=SPRING)]
        World.fail_reads = {1}

        result = _fixtures_submit()

        assert result.exit_code == 1
        assert _published() == []
        (alert,) = World.alerts
        assert "could not read missing" in alert

    def test_a_prod_queue_with_a_local_api_is_refused(self, monkeypatch):
        monkeypatch.setenv("AGENT_MISSING_TABLE_API_URL", "http://localhost:8000")
        World.events = [_event("47001", completed=False, day=SPRING)]

        result = _fixtures_submit()

        assert result.exit_code == 1
        assert FakeQueue.instances == []
