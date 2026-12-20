"""Tests for the pipeline engine, modifiers, and run_pipeline."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from src.orchestrator.deps import RunContext
from src.orchestrator.engine import (
    _filter_live_scored_protection,
    _filter_reconcile,
    apply_modifiers,
    error_retry,
    execute_plan,
    run_pipeline,
)
from src.orchestrator.journal import RunJournal, TargetEntry, build_journal
from src.orchestrator.planner import RunPlan, ScrapeAction, ScrapePlan
from src.orchestrator.result import AgentResult


def _make_ctx(*, dry_run: bool = False) -> RunContext:
    """Create a RunContext with a mocked queue client."""
    queue_client = MagicMock()
    queue_client.submit_match.return_value = "task-id-123"
    return RunContext(
        queue_client=queue_client,
        missing_table_api_url="http://localhost:8000",
        missing_table_api_key="test-key",
        dry_run=dry_run,
    )


def _make_plan(
    action: ScrapeAction = ScrapeAction.FULL_SYNC,
    target_key: str = "u14-hg",
    reason: str = "test",
) -> ScrapePlan:
    """Create a ScrapePlan for testing."""
    return ScrapePlan(
        target_key=target_key,
        target_label="U14 Homegrown Northeast",
        action=action,
        start_date=date(2026, 3, 20),
        end_date=date(2026, 6, 30),
        reason=reason,
        scraper_params={
            "age_group": "U14",
            "league": "Homegrown",
            "division": "Northeast",
        },
    )


def _make_journal_entry(
    target: str = "U14 HG Northeast",
    matches_found: int = 10,
    missing_scores: int = 0,
    errors: int = 0,
) -> TargetEntry:
    return TargetEntry(
        target=target,
        matches_found=matches_found,
        missing_scores=missing_scores,
        errors=errors,
    )


class TestErrorRetry:
    def test_upgrades_skip_to_full_sync_on_errors(self) -> None:
        sp = _make_plan(action=ScrapeAction.SKIP, reason="Up to date")
        entry = _make_journal_entry(errors=2)
        result = error_retry(sp, entry)
        assert result.action == ScrapeAction.FULL_SYNC
        assert "Retrying after 2 error(s)" in result.reason

    def test_no_change_when_no_errors(self) -> None:
        sp = _make_plan(action=ScrapeAction.SKIP)
        entry = _make_journal_entry(errors=0)
        result = error_retry(sp, entry)
        assert result.action == ScrapeAction.SKIP

    def test_no_change_for_non_skip(self) -> None:
        sp = _make_plan(action=ScrapeAction.FULL_SYNC)
        entry = _make_journal_entry(errors=2)
        result = error_retry(sp, entry)
        assert result.action == ScrapeAction.FULL_SYNC

    def test_no_change_when_no_entry(self) -> None:
        sp = _make_plan(action=ScrapeAction.SKIP)
        result = error_retry(sp, None)
        assert result.action == ScrapeAction.SKIP


class TestApplyModifiers:
    def test_returns_plan_unchanged_without_journal(self) -> None:
        plan = RunPlan(plans=[_make_plan()])
        result = apply_modifiers(plan, None)
        assert result.plans[0].action == ScrapeAction.FULL_SYNC

    def test_score_sync_survives_a_journal_with_nothing_missing(self) -> None:
        """MT says a score is due; the last run's journal cannot overrule it."""
        plan = RunPlan(plans=[_make_plan(action=ScrapeAction.SCORE_SYNC)])
        journal = RunJournal(
            timestamp="2026-03-20T00:00:00Z",
            run_id="test-123",
            targets=[_make_journal_entry(missing_scores=0)],
        )
        result = apply_modifiers(plan, journal)
        assert result.plans[0].action == ScrapeAction.SCORE_SYNC

    def test_applies_error_retry(self) -> None:
        plan = RunPlan(plans=[_make_plan(action=ScrapeAction.SKIP)])
        journal = RunJournal(
            timestamp="2026-03-20T00:00:00Z",
            run_id="test-123",
            targets=[_make_journal_entry(errors=1)],
        )
        result = apply_modifiers(plan, journal)
        assert result.plans[0].action == ScrapeAction.FULL_SYNC


class TestExecutePlan:
    def test_skip_action_produces_skip_entry(self) -> None:
        ctx = _make_ctx()
        plan = RunPlan(
            plans=[_make_plan(action=ScrapeAction.SKIP, reason="Up to date")]
        )
        result = asyncio.run(execute_plan(plan, ctx))
        assert isinstance(result, AgentResult)
        assert len(result.actions) == 1
        assert result.actions[0].action == "skip"
        assert result.matches_found == 0

    def test_full_sync_scrapes_and_submits(self) -> None:
        ctx = _make_ctx()
        plan = RunPlan(plans=[_make_plan(action=ScrapeAction.FULL_SYNC)])

        mock_scrape = AsyncMock(return_value="Found 5 matches")
        mock_submit = AsyncMock(return_value="Submitted 5 matches to queue (0 errors).")

        def scrape_side_effect(ctx_arg, **kwargs):
            ctx_arg._scraped_matches = [
                {"home_team": f"T{i}", "away_team": f"T{i + 1}"} for i in range(5)
            ]
            return mock_scrape(ctx_arg, **kwargs)

        with (
            patch(
                "src.orchestrator.engine.scrape_matches", side_effect=scrape_side_effect
            ),
            patch("src.orchestrator.engine.submit_matches", mock_submit),
        ):
            result = asyncio.run(execute_plan(plan, ctx))

        assert result.matches_found == 5
        assert len(result.actions) == 2  # scrape + submit
        assert result.actions[0].action == "scrape"
        assert result.actions[1].action == "submit"

    def test_dry_run_flag_propagated(self) -> None:
        ctx = _make_ctx(dry_run=True)
        plan = RunPlan(plans=[_make_plan(action=ScrapeAction.FULL_SYNC)])

        mock_scrape = AsyncMock(return_value="Found 1 match")
        mock_submit = AsyncMock(
            return_value="[DRY RUN] Would submit 1 matches to queue."
        )

        def scrape_side_effect(ctx_arg, **kwargs):
            ctx_arg._scraped_matches = [{"home_team": "A", "away_team": "B"}]
            return mock_scrape(ctx_arg, **kwargs)

        with (
            patch(
                "src.orchestrator.engine.scrape_matches", side_effect=scrape_side_effect
            ),
            patch("src.orchestrator.engine.submit_matches", mock_submit),
        ):
            result = asyncio.run(execute_plan(plan, ctx))

        assert result.actions[0].dry_run is True


class TestFilterLiveScoredProtection:
    def test_unscored_match_is_protected(self) -> None:
        matches = [
            {
                "home_team": "IFA",
                "away_team": "Team B",
                "home_score": None,
                "away_score": None,
                "match_status": "scheduled",
            },
        ]
        to_submit, protected = _filter_live_scored_protection(matches)
        assert to_submit == []
        assert len(protected) == 1
        assert protected[0]["home_team"] == "IFA"

    def test_scored_match_is_submitted(self) -> None:
        matches = [
            {
                "home_team": "IFA",
                "away_team": "Team B",
                "home_score": 2,
                "away_score": 1,
                "match_status": "completed",
            },
        ]
        to_submit, protected = _filter_live_scored_protection(matches)
        assert len(to_submit) == 1
        assert protected == []

    def test_mixed_matches_split_correctly(self) -> None:
        matches = [
            {
                "home_team": "A",
                "away_team": "B",
                "home_score": 2,
                "away_score": 0,
                "match_status": "completed",
            },
            {
                "home_team": "C",
                "away_team": "D",
                "home_score": None,
                "away_score": None,
                "match_status": "scheduled",
            },
            {
                "home_team": "E",
                "away_team": "F",
                "home_score": 1,
                "away_score": 1,
                "match_status": "completed",
            },
        ]
        to_submit, protected = _filter_live_scored_protection(matches)
        assert len(to_submit) == 2
        assert len(protected) == 1
        assert protected[0]["home_team"] == "C"

    def test_zero_score_match_is_submitted(self) -> None:
        """A 0-0 draw has home_score=0, which is not None — should be submitted."""
        matches = [
            {
                "home_team": "A",
                "away_team": "B",
                "home_score": 0,
                "away_score": 0,
                "match_status": "completed",
            },
        ]
        to_submit, protected = _filter_live_scored_protection(matches)
        assert len(to_submit) == 1
        assert protected == []

    def test_postponed_match_is_submitted(self) -> None:
        """A postponement is the news a score sync is waiting for (SB-1136)."""
        matches = [
            {
                "home_team": "FC Greater Boston Bolts",
                "away_team": "IFA",
                "home_score": None,
                "away_score": None,
                "match_status": "postponed",
            },
        ]
        to_submit, protected = _filter_live_scored_protection(matches)
        assert len(to_submit) == 1
        assert protected == []

    def test_empty_input_returns_empty_lists(self) -> None:
        to_submit, protected = _filter_live_scored_protection([])
        assert to_submit == []
        assert protected == []


class TestScoreSyncProtection:
    """Integration tests: SCORE_SYNC withholds unscored matches, FULL_SYNC does not."""

    def test_score_sync_protects_unscored_matches(self) -> None:
        ctx = _make_ctx()
        plan = RunPlan(plans=[_make_plan(action=ScrapeAction.SCORE_SYNC)])

        mock_scrape = AsyncMock(return_value="Found 2 matches")
        mock_submit = AsyncMock(return_value="Submitted 1 matches to queue (0 errors).")

        def scrape_side_effect(ctx_arg, **kwargs):
            ctx_arg._scraped_matches = [
                {
                    "home_team": "IFA",
                    "away_team": "B",
                    "home_score": None,
                    "away_score": None,
                    "match_status": "scheduled",
                },
                {
                    "home_team": "C",
                    "away_team": "D",
                    "home_score": 2,
                    "away_score": 1,
                    "match_status": "completed",
                },
            ]
            return mock_scrape(ctx_arg, **kwargs)

        with (
            patch(
                "src.orchestrator.engine.scrape_matches", side_effect=scrape_side_effect
            ),
            patch("src.orchestrator.engine.submit_matches", mock_submit),
        ):
            result = asyncio.run(execute_plan(plan, ctx))

        # Only the scored match should be submitted
        assert len(ctx._scraped_matches) == 1
        assert ctx._scraped_matches[0]["home_team"] == "C"
        # The unscored match should be protected
        assert len(ctx._protected_matches) == 1
        assert ctx._protected_matches[0]["home_team"] == "IFA"
        assert result.matches_found == 2  # total_found counts before filter

    def test_score_sync_all_unscored_skips_submit(self) -> None:
        ctx = _make_ctx()
        plan = RunPlan(plans=[_make_plan(action=ScrapeAction.SCORE_SYNC)])

        mock_scrape = AsyncMock(return_value="Found 1 match")
        mock_submit = AsyncMock(return_value="Submitted 0 matches")

        def scrape_side_effect(ctx_arg, **kwargs):
            ctx_arg._scraped_matches = [
                {
                    "home_team": "IFA",
                    "away_team": "B",
                    "home_score": None,
                    "away_score": None,
                    "match_status": "scheduled",
                },
            ]
            return mock_scrape(ctx_arg, **kwargs)

        with (
            patch(
                "src.orchestrator.engine.scrape_matches", side_effect=scrape_side_effect
            ),
            patch("src.orchestrator.engine.submit_matches", mock_submit) as mock_sub,
        ):
            asyncio.run(execute_plan(plan, ctx))

        # submit_matches should NOT be called when nothing passes the filter
        mock_sub.assert_not_called()
        assert len(ctx._protected_matches) == 1

    def test_full_sync_does_not_filter_unscored_matches(self) -> None:
        ctx = _make_ctx()
        plan = RunPlan(plans=[_make_plan(action=ScrapeAction.FULL_SYNC)])

        mock_scrape = AsyncMock(return_value="Found 1 match")
        mock_submit = AsyncMock(return_value="Submitted 1 matches to queue (0 errors).")

        def scrape_side_effect(ctx_arg, **kwargs):
            ctx_arg._scraped_matches = [
                {
                    "home_team": "A",
                    "away_team": "B",
                    "home_score": None,
                    "away_score": None,
                    "match_status": "scheduled",
                },
            ]
            return mock_scrape(ctx_arg, **kwargs)

        with (
            patch(
                "src.orchestrator.engine.scrape_matches", side_effect=scrape_side_effect
            ),
            patch("src.orchestrator.engine.submit_matches", mock_submit),
        ):
            asyncio.run(execute_plan(plan, ctx))

        # FULL_SYNC: unscored matches still submitted, nothing protected
        assert len(ctx._protected_matches) == 0
        mock_submit.assert_called_once()

    def test_protected_matches_accumulate_across_targets(self) -> None:
        ctx = _make_ctx()
        plan = RunPlan(
            plans=[
                _make_plan(action=ScrapeAction.SCORE_SYNC, target_key="u14-hg"),
                ScrapePlan(
                    target_key="u15-hg",
                    target_label="U15 Homegrown Northeast",
                    action=ScrapeAction.SCORE_SYNC,
                    start_date=date(2026, 3, 20),
                    end_date=date(2026, 6, 30),
                    reason="test",
                    scraper_params={
                        "age_group": "U15",
                        "league": "Homegrown",
                        "division": "Northeast",
                    },
                ),
            ]
        )

        call_count = 0

        async def scrape_side_effect(ctx_arg, **kwargs):
            nonlocal call_count
            call_count += 1
            ctx_arg._scraped_matches = [
                {
                    "home_team": f"Team{call_count}A",
                    "away_team": f"Team{call_count}B",
                    "home_score": None,
                    "away_score": None,
                    "match_status": "scheduled",
                },
            ]
            return f"Found 1 match (call {call_count})"

        mock_submit = AsyncMock(return_value="Submitted 0 matches")

        with (
            patch(
                "src.orchestrator.engine.scrape_matches", side_effect=scrape_side_effect
            ),
            patch("src.orchestrator.engine.submit_matches", mock_submit),
        ):
            asyncio.run(execute_plan(plan, ctx))

        # Both targets contributed a protected match
        assert len(ctx._protected_matches) == 2


class TestRunPipeline:
    def test_end_to_end_with_skip(self) -> None:
        ctx = _make_ctx()
        plan = RunPlan(
            plans=[_make_plan(action=ScrapeAction.SKIP, reason="Up to date")]
        )
        result = asyncio.run(run_pipeline(plan, ctx, journal=None))
        assert isinstance(result, AgentResult)
        assert result.matches_found == 0
        assert len(result.actions) == 1
        assert result.actions[0].action == "skip"

    def test_modifiers_applied_with_journal(self) -> None:
        plan = RunPlan(plans=[_make_plan(action=ScrapeAction.SKIP)])
        journal = RunJournal(
            timestamp="2026-03-20T00:00:00Z",
            run_id="test-123",
            targets=[_make_journal_entry(errors=1)],
        )
        with patch(
            "src.orchestrator.engine.scrape_matches",
            AsyncMock(return_value="No matches found"),
        ):
            result = asyncio.run(run_pipeline(plan, _make_ctx(), journal))
        assert [a.action for a in result.actions] == ["scrape"]

    def test_unscored_targets_are_scraped_on_every_run(self) -> None:
        """Two targets awaiting scores used to take turns being skipped (SB-2257)."""
        plans = []
        for ag in ("U13", "U14"):
            sp = _make_plan(action=ScrapeAction.SCORE_SYNC)
            params = {**sp.scraper_params, "age_group": ag}
            plans.append(sp.model_copy(update={"scraper_params": params}))
        plan = RunPlan(plans=plans)

        async def scrape(ctx_arg, **kwargs):
            base = {
                "home_team": "A",
                "away_team": "B",
                "age_group": kwargs["age_group"],
                "league": "Homegrown",
                "division": "Northeast",
            }
            ctx_arg._scraped_matches = [
                {**base, "match_date": "2026-03-07", "match_status": "tbd"},
                {**base, "match_date": "2026-06-08", "match_status": "postponed"},
            ]
            return "Found 2 matches"

        journal = None
        for _ in range(2):
            ctx = _make_ctx()
            with (
                patch("src.orchestrator.engine.scrape_matches", side_effect=scrape),
                patch("src.orchestrator.engine.submit_matches", AsyncMock()),
            ):
                result = asyncio.run(run_pipeline(plan, ctx, journal))
            assert "skip" not in [a.action for a in result.actions]
            journal = build_journal(
                run_id="r",
                result=result,
                scraped_matches=ctx._run_matches,
                submission_errors=[],
                target=None,
                dry_run=False,
                now=datetime(2026, 3, 8, 15, 0, tzinfo=UTC),
            )
            assert {t.target: t.missing_scores for t in journal.targets} == {
                "U13 HG Northeast": 1,
                "U14 HG Northeast": 1,
            }


class TestTargetConfigSelection:
    """Which leagues a run plans for (SB-1024)."""

    @staticmethod
    def _settings(**kwargs):
        from src.orchestrator.settings import AgentSettings

        return AgentSettings(_env_file=None, **kwargs)

    def test_academy_is_left_out_by_default(self):
        from unittest.mock import patch

        from src.orchestrator import cli

        with patch.object(cli, "load_targets") as load:
            load.return_value = _completed({})
            cli._target_config(self._settings())

        assert load.call_args.kwargs["leagues"] == ["Homegrown", "Flex"]

    def test_academy_joins_when_asked_for(self):
        from unittest.mock import patch

        from src.orchestrator import cli

        with patch.object(cli, "load_targets") as load:
            load.return_value = _completed({})
            cli._target_config(self._settings(academy_targets=True))

        assert load.call_args.kwargs["leagues"] == ["Homegrown", "Flex", "Academy"]

    def test_named_conferences_bring_in_only_those_academy_targets(self):
        from unittest.mock import patch

        from src.orchestrator import cli

        declared = {
            "u14-hg": {
                "league": "Homegrown",
                "division": "Northeast",
                "age_group": "U14",
            },
            "u13-academy": {
                "league": "Academy",
                "conference": "New England",
                "age_group": "U13",
            },
            "u19-academy": {
                "league": "Academy",
                "conference": "New England",
                "age_group": "U19",
            },
            "u13-academy-south": {
                "league": "Academy",
                "conference": "South",
                "age_group": "U13",
            },
        }
        with patch.object(cli, "load_targets") as load:
            load.return_value = declared  # AsyncMock: load_targets is async
            targets = cli._target_config(
                self._settings(academy_conferences=" New England , ")
            )

        assert load.call_args.kwargs["leagues"] == ["Homegrown", "Flex", "Academy"]
        assert sorted(targets) == ["u13-academy", "u14-hg", "u19-academy"]

    def test_academy_targets_still_takes_every_conference(self):
        from unittest.mock import patch

        from src.orchestrator import cli

        declared = {
            "u13-academy": {
                "league": "Academy",
                "conference": "New England",
                "age_group": "U13",
            },
            "u13-academy-south": {
                "league": "Academy",
                "conference": "South",
                "age_group": "U13",
            },
        }
        with patch.object(cli, "load_targets") as load:
            load.return_value = declared  # AsyncMock: load_targets is async
            targets = cli._target_config(
                self._settings(academy_targets=True, academy_conferences="New England")
            )

        assert sorted(targets) == ["u13-academy", "u13-academy-south"]


def _completed(value):
    """A coroutine already holding its result, for asyncio.run to unwrap."""

    async def _coro():
        return value

    return _coro()


class TestReconcileProtection:
    """RECONCILE lets future fixtures through so a moved date reaches MT, and
    holds back unscored ones that may have been live-scored (SB-1348)."""

    TODAY = date(2026, 10, 15)

    @staticmethod
    def _m(match_date: str, home_score: int | None, status: str = "scheduled"):
        return {
            "home_team": f"{match_date}-{home_score}",
            "match_date": match_date,
            "home_score": home_score,
            "away_score": home_score,
            "match_status": status,
        }

    def test_a_played_fixture_is_submitted(self) -> None:
        submit, held = _filter_reconcile([self._m("2026-10-14", 1)], self.TODAY)
        assert len(submit) == 1 and held == []

    def test_an_upcoming_fixture_is_submitted_so_its_new_date_lands(self) -> None:
        submit, held = _filter_reconcile([self._m("2026-10-17", None)], self.TODAY)
        assert len(submit) == 1 and held == []

    def test_an_unscored_past_fixture_is_held(self) -> None:
        submit, held = _filter_reconcile([self._m("2026-10-14", None)], self.TODAY)
        assert submit == [] and len(held) == 1

    def test_an_unscored_fixture_today_is_held(self) -> None:
        """It may be being live-scored in MT right now."""
        submit, held = _filter_reconcile([self._m("2026-10-15", None)], self.TODAY)
        assert submit == [] and len(held) == 1

    def test_a_postponement_is_submitted(self) -> None:
        submit, _ = _filter_reconcile(
            [self._m("2027-06-08", None, "postponed")], self.TODAY
        )
        assert len(submit) == 1

    def test_reconcile_runs_the_filter_in_execute_plan(self) -> None:
        ctx = _make_ctx()
        plan = RunPlan(plans=[_make_plan(action=ScrapeAction.RECONCILE)])
        mock_submit = AsyncMock(return_value="Submitted 2 matches")

        async def scrape_side_effect(ctx_arg, **kwargs):
            ctx_arg._scraped_matches = [
                self._m("2000-01-01", None),  # past, unscored: held
                self._m("2000-01-01", 3),  # past, scored: sent
                self._m("2999-01-01", None),  # future: sent
            ]
            return "Found 3 matches"

        with (
            patch(
                "src.orchestrator.engine.scrape_matches", side_effect=scrape_side_effect
            ),
            patch("src.orchestrator.engine.submit_matches", mock_submit),
        ):
            asyncio.run(execute_plan(plan, ctx))

        assert [m["match_date"] for m in ctx._scraped_matches] == [
            "2000-01-01",
            "2999-01-01",
        ]
        assert len(ctx._protected_matches) == 1
        mock_submit.assert_awaited_once()
