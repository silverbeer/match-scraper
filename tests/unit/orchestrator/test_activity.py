"""What a run changed in MT, posted to #sb-notify (SB-2311)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.orchestrator import cli
from src.orchestrator.activity import (
    MtChange,
    build_activity_report,
    index_rows,
    mt_changes,
    scrape_window,
)
from src.orchestrator.completeness import MtRow
from src.orchestrator.planner import RunPlan, ScrapeAction, ScrapePlan

DAY = date(2026, 12, 19)


def _row(key, *, score=None, day=DAY, league="Homegrown", division="Florida"):
    return MtRow(
        id=int(key),
        match_id=key,
        match_date=day,
        match_status="completed" if score else "scheduled",
        league_name=league,
        division_name=division,
        age_group_name="U15",
        home_score=score[0] if score else None,
        away_score=score[1] if score else None,
    )


def _idx(*rows):
    return index_rows(rows)


class TestMtChanges:
    def test_a_score_on_an_unscored_row_is_a_new_score(self):
        (c,) = mt_changes(_idx(_row("1")), _idx(_row("1", score=(2, 1))), {"1"})
        assert (c.kind, c.league, c.division) == ("new_score", "Homegrown", "Florida")

    def test_a_new_scored_row_is_a_new_score(self):
        (c,) = mt_changes({}, _idx(_row("1", score=(0, 0))), {"1"})
        assert c.kind == "new_score"

    def test_a_new_unscored_row_is_a_new_fixture(self):
        (c,) = mt_changes({}, _idx(_row("1")), {"1"})
        assert c.kind == "new_fixture"

    def test_an_unscored_row_on_another_date_moved(self):
        (c,) = mt_changes(_idx(_row("1")), _idx(_row("1", day=date(2027, 1, 9))), {"1"})
        assert c.kind == "moved"

    def test_a_different_score_is_a_correction(self):
        (c,) = mt_changes(
            _idx(_row("1", score=(1, 1))), _idx(_row("1", score=(2, 1))), {"1"}
        )
        assert c.kind == "score_changed"

    def test_resending_what_mt_has_is_no_change(self):
        # The midweek reconcile, nearly all of it.
        rows = _idx(_row("1", score=(2, 1)), _row("2"))
        assert mt_changes(rows, rows, {"1", "2"}) == []

    def test_only_the_runs_own_game_keys_count(self):
        # Live scoring, or another job, wrote 2 meanwhile.
        before = _idx(_row("1"), _row("2"))
        after = _idx(_row("1"), _row("2", score=(3, 0)))
        assert mt_changes(before, after, {"1"}) == []

    def test_a_key_mt_still_lacks_is_no_change(self):
        assert mt_changes({}, {}, {"1"}) == []


class TestScrapeWindow:
    def _plan(self, *spans):
        return RunPlan(
            plans=[
                ScrapePlan(
                    target_key=f"t{i}",
                    target_label=f"T{i}",
                    action=action,
                    start_date=s,
                    end_date=e,
                )
                for i, (action, s, e) in enumerate(spans)
            ]
        )

    def test_spans_every_scraped_target(self):
        plan = self._plan(
            (ScrapeAction.SCORE_SYNC, date(2026, 12, 18), date(2026, 12, 24)),
            (ScrapeAction.RECONCILE, date(2026, 12, 20), date(2026, 12, 28)),
            (ScrapeAction.SKIP, date(2026, 8, 1), date(2027, 6, 30)),
        )
        assert scrape_window(plan) == (date(2026, 12, 18), date(2026, 12, 28))

    def test_none_when_everything_skips(self):
        plan = self._plan((ScrapeAction.SKIP, date(2026, 8, 1), date(2026, 8, 2)))
        assert scrape_window(plan) is None


def _change(kind, league="Homegrown", division="Florida", key="1"):
    return MtChange(kind=kind, game_key=key, league=league, division=division)


class TestReport:
    NOW = datetime(2026, 12, 24, 13, 0, tzinfo=UTC)

    def test_totals_then_one_line_per_league(self):
        changes = [
            *[_change("new_score", division="Florida") for _ in range(5)],
            *[_change("new_score", division="Mid-Atlantic") for _ in range(4)],
            *[_change("new_score", "Academy", "Pioneer") for _ in range(3)],
            *[_change("new_fixture", "Academy", "Desert") for _ in range(2)],
            _change("moved", "Flex", "Turnpike"),
        ]
        lines = build_activity_report(changes, now=self.NOW).splitlines()

        assert lines[0] == "*Match Scraper* · _8:00 AM EST_"
        assert lines[1] == "MT updated: 12 new scores, 2 new fixtures, 1 moved"
        assert lines[2] == "  Homegrown: 9 scores \\(Florida 5, Mid\\-Atlantic 4\\)"
        assert lines[3] == "  Academy: 3 scores \\(Pioneer\\), 2 fixtures"
        assert lines[4] == "  Flex: 1 moved \\(Turnpike\\)"
        assert len(lines) == 5

    def test_many_conferences_are_capped(self):
        changes = [_change("new_score", division=f"D{i}") for i in range(7)]
        report = build_activity_report(changes, now=self.NOW)
        assert "\\+3 more" in report

    def test_singular_nouns(self):
        report = build_activity_report([_change("score_changed")], now=self.NOW)
        assert "MT updated: 1 score corrected" in report


def _ctx(keys=("1",)):
    return SimpleNamespace(
        missing_table_api_url="http://mt",
        missing_table_api_key="k",
        _run_matches=[{"external_match_id": k} for k in keys],
    )


def _settings(**kw):
    base = {"activity_summary": True, "activity_settle_seconds": 30.0, "dry_run": False}
    return SimpleNamespace(**{**base, **kw})


WINDOW = (date(2026, 12, 18), date(2026, 12, 24))


class TestSendActivitySummary:
    def _send(self, reads, *, submitted=1, settings=None, before=None):
        alert = MagicMock(return_value=True)
        with (
            patch.object(cli, "_read_activity_rows", side_effect=reads),
            patch.object(cli, "_send_alert", alert),
            patch("time.sleep"),
        ):
            cli._send_activity_summary(
                settings or _settings(),
                _ctx(),
                SimpleNamespace(matches_submitted=submitted),
                (WINDOW, {}) if before is None else before,
            )
        return alert

    def test_posts_what_changed_as_a_notification(self):
        alert = self._send([[_row("1", score=(2, 1))]] * 3)
        alert.assert_called_once()
        assert alert.call_args.kwargs["kind"] == "notify"
        assert "1 new score" in alert.call_args.args[1]

    def test_nothing_changed_posts_nothing(self):
        before = (WINDOW, _idx(_row("1", score=(2, 1))))
        alert = self._send([[_row("1", score=(2, 1))]] * 3, before=before)
        alert.assert_not_called()

    def test_waits_for_the_worker_until_two_reads_agree(self):
        # First read: the worker has not written yet. Then it lands.
        reads = [[], [_row("1", score=(2, 1))], [_row("1", score=(2, 1))]]
        alert = self._send(reads)
        assert "1 new score" in alert.call_args.args[1]

    def test_nothing_submitted_reads_nothing(self):
        reads = MagicMock()
        with patch.object(cli, "_read_activity_rows", reads):
            cli._send_activity_summary(
                _settings(), _ctx(), SimpleNamespace(matches_submitted=0), (WINDOW, {})
            )
        reads.assert_not_called()

    def test_a_failed_read_costs_only_the_summary(self):
        alert = self._send(RuntimeError("504"))
        alert.assert_not_called()

    def test_no_snapshot_means_no_summary(self):
        alert = MagicMock()
        with patch.object(cli, "_send_alert", alert):
            cli._send_activity_summary(
                _settings(), _ctx(), SimpleNamespace(matches_submitted=5), None
            )
        alert.assert_not_called()


class TestActivitySnapshot:
    def _plan(self):
        return RunPlan(
            plans=[
                ScrapePlan(
                    target_key="t",
                    target_label="T",
                    action=ScrapeAction.SCORE_SYNC,
                    start_date=WINDOW[0],
                    end_date=WINDOW[1],
                )
            ]
        )

    def test_reads_the_run_window(self):
        with patch.object(cli, "_read_activity_rows", return_value=[_row("1")]) as r:
            window, rows = cli._activity_snapshot(_settings(), _ctx(), self._plan())
        assert window == WINDOW
        assert set(rows) == {"1"}
        assert r.call_args.args[1] == WINDOW

    def test_off_or_dry_run_reads_nothing(self):
        with patch.object(cli, "_read_activity_rows") as r:
            assert (
                cli._activity_snapshot(
                    _settings(activity_summary=False), _ctx(), self._plan()
                )
                is None
            )
            assert (
                cli._activity_snapshot(_settings(dry_run=True), _ctx(), self._plan())
                is None
            )
        r.assert_not_called()

    def test_a_failed_read_is_no_snapshot(self):
        with patch.object(cli, "_read_activity_rows", side_effect=RuntimeError("x")):
            assert cli._activity_snapshot(_settings(), _ctx(), self._plan()) is None
