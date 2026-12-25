"""One Linear ticket per code-shaped problem, never two (SB-2314)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.orchestrator import alert_record, alert_tickets
from src.orchestrator.alert_tickets import Ledger, due, file_or_update, marker

NOW = datetime(2026, 12, 25, 3, 40, tzinfo=UTC)
TODAY = NOW.date()


def _rec(kind="run-failed", keys=("pipeline",), context=None, now=NOW, **kw):
    return alert_record.build(
        subject=f"[match-scraper-agent] {kind}",
        message="boom",
        kind=kind,
        keys=keys,
        context={"phase": "pipeline"} if context is None else context,
        now=now,
        **kw,
    )


class FakeLinear:
    """Linear, as far as filing needs it: issues searchable by description."""

    def __init__(self):
        self.issues: list[dict] = []
        self.comments: list[tuple[str, str]] = []
        self.updates: list[tuple[str, str]] = []
        self.calls: list[str] = []
        self.search_lags = False
        self.down = False

    def add(self, description, state="unstarted", completed_at=None):
        n = len(self.issues) + 1
        issue = {
            "id": f"id-{n}",
            "identifier": f"SB-{9000 + n}",
            "url": f"https://linear.app/x/issue/SB-{9000 + n}",
            "description": description,
            "state": {"type": state},
            "completedAt": completed_at,
            "createdAt": f"2026-12-{n:02d}T00:00:00Z",
        }
        self.issues.append(issue)
        return issue

    def __call__(self, query, variables):
        if self.down:
            raise alert_tickets.LinearError("503")
        op = re.search(
            r"(issueCreate|commentCreate|issueUpdate|issues\(|teams\(|issue\(id)", query
        ).group(1)
        self.calls.append(op)
        if op == "issues(":
            hits = (
                []
                if self.search_lags
                else [i for i in self.issues if variables["marker"] in i["description"]]
            )
            return {"issues": {"nodes": hits}}
        if op == "issue(id":
            return {"issue": next(i for i in self.issues if i["id"] == variables["id"])}
        if op == "teams(":
            return {
                "viewer": {"id": "me"},
                "teams": {
                    "nodes": [
                        {
                            "id": "team-sb",
                            "states": {
                                "nodes": [
                                    {
                                        "id": "st-todo",
                                        "name": "Todo",
                                        "type": "unstarted",
                                    },
                                    {
                                        "id": "st-backlog",
                                        "name": "Backlog",
                                        "type": "backlog",
                                    },
                                ]
                            },
                        }
                    ]
                },
                "issueLabels": {
                    "nodes": [
                        {"id": "lab-ms", "name": "MS", "team": None},
                        {"id": "lab-adhoc", "name": "adhoc", "team": {"key": "SB"}},
                        {"id": "lab-other", "name": "adhoc", "team": {"key": "XX"}},
                    ]
                },
            }
        if op == "issueCreate":
            self.created_input = variables["input"]
            issue = self.add(variables["input"]["description"])
            return {"issueCreate": {"success": True, "issue": issue}}
        if op == "commentCreate":
            self.comments.append((variables["id"], variables["body"]))
            return {"commentCreate": {"success": True}}
        if op == "issueUpdate":
            self.updates.append((variables["id"], variables["state"]))
            for i in self.issues:
                if i["id"] == variables["id"]:
                    i["state"] = {"type": "unstarted"}
            return {"issueUpdate": {"success": True}}
        raise AssertionError(op)


@pytest.fixture
def linear():
    return FakeLinear()


def _file(record, linear, ledger, today=TODAY):
    plan = alert_tickets.ticket_plan(record)
    return file_or_update(record, plan, transport=linear, ledger=ledger, today=today)


class TestWhichAlertsAreCodeShaped:
    def test_a_pipeline_crash_is_due_at_once(self):
        assert due(_rec(), []).fingerprint == "run-failed:pipeline"

    def test_an_outage_needs_a_second_occurrence(self):
        first = _rec(context={"phase": "planning"}, now=NOW - timedelta(hours=6))
        second = _rec(context={"phase": "planning"})
        assert due(first, []) is None
        assert due(second, [first, second]).fingerprint == "run-failed:planning"

    def test_old_occurrences_do_not_count(self):
        first = _rec(context={"phase": "planning"}, now=NOW - timedelta(days=3))
        assert due(_rec(context={"phase": "planning"}), [first]) is None

    def test_a_placeholder_result_is_a_persons_call(self):
        record = _rec(
            "results-missing", ["46959"], {"placeholder": ["46959"], "repeats": []}
        )
        assert due(record, []) is None

    def test_results_that_did_not_land_twice_are_due(self):
        record = _rec("results-missing", ["2", "1"], {"repeats": ["2", "1"]})
        plan = due(record, [])
        assert plan.fingerprint == "results-not-landing:1,2"
        assert "1, 2" in plan.title

    def test_rejected_team_names_are_an_alias_not_a_ticket(self):
        record = _rec("run-needs-attention", ["team:Metro North Bolts"], {})
        assert alert_tickets.ticket_plan(record) is None

    def test_publish_errors_need_two_runs(self):
        a = _rec(
            "run-needs-attention",
            ["publish-error", "team:X"],
            {},
            now=NOW - timedelta(hours=6),
        )
        b = _rec("run-needs-attention", ["publish-error"], {})
        assert due(a, [a]) is None
        assert due(b, [a, b]).fingerprint == "run-publish-error"

    @pytest.mark.parametrize(
        "kind", ["reconcile-disagree", "fixtures-missing", "fest-scrape-failed"]
    )
    def test_judgement_and_unknown_kinds_never_file(self, kind):
        assert alert_tickets.ticket_plan(_rec(kind, ["1"], {})) is None

    def test_a_failing_job_files_on_its_second_night(self):
        a = _rec("reconcile-failed", [], {"reason": "x"}, now=NOW - timedelta(days=1))
        b = _rec("reconcile-failed", [], {"reason": "y"})
        assert due(b, [a]).fingerprint == "reconcile-failed"


class TestNeverADuplicate:
    def test_files_once_with_marker_labels_and_assignee(self, linear, tmp_path):
        outcome = _file(_rec(), linear, Ledger(tmp_path / "t.json"))
        assert outcome.action == "filed" and outcome.identifier == "SB-9001"
        sent = linear.created_input
        assert marker("run-failed:pipeline") in sent["description"]
        assert "/investigate-alert" in sent["description"]
        assert sent["assigneeId"] == "me"
        assert sent["labelIds"] == ["lab-ms", "lab-adhoc"]
        assert sent["stateId"] == "st-todo"
        assert sent["estimate"] == 2
        assert sent["title"].startswith("[alert] Scrape run failed in pipeline")

    def test_the_same_alert_twice_is_one_ticket_and_one_comment(self, linear, tmp_path):
        ledger = Ledger(tmp_path / "t.json")
        _file(_rec(), linear, ledger)
        second = _file(
            _rec(now=NOW + timedelta(days=1)),
            linear,
            ledger,
            today=TODAY + timedelta(days=1),
        )
        third = _file(
            _rec(now=NOW + timedelta(days=1, hours=6)),
            linear,
            ledger,
            today=TODAY + timedelta(days=1),
        )
        assert len(linear.issues) == 1
        assert (second.action, third.action) == ("commented", "seen")
        assert len(linear.comments) == 1  # at most one comment a day

    def test_a_wiped_ledger_still_files_no_duplicate(self, linear, tmp_path):
        _file(_rec(), linear, Ledger(tmp_path / "t.json"))
        (tmp_path / "t.json").unlink()
        outcome = _file(_rec(), linear, Ledger(tmp_path / "t.json"))
        assert outcome.action == "commented"
        assert len(linear.issues) == 1

    def test_search_lag_is_covered_by_the_ledger(self, linear, tmp_path):
        ledger = Ledger(tmp_path / "t.json")
        _file(_rec(), linear, ledger)
        linear.search_lags = True
        outcome = _file(_rec(), linear, Ledger(tmp_path / "t.json"))
        assert outcome.identifier == "SB-9001"
        assert len(linear.issues) == 1

    def test_linear_down_files_nothing(self, linear, tmp_path):
        linear.down = True
        assert _file(_rec(), linear, Ledger(tmp_path / "t.json")) is None
        assert linear.issues == []

    def test_a_failed_search_does_not_fall_through_to_create(self, linear, tmp_path):
        calls = []

        def flaky(query, variables):
            calls.append(query)
            if "issues(" in query:
                raise TimeoutError("read timeout")
            return linear(query, variables)

        plan = alert_tickets.ticket_plan(_rec())
        assert (
            file_or_update(
                _rec(), plan, transport=flaky, ledger=Ledger(tmp_path / "t.json")
            )
            is None
        )
        assert not any("issueCreate" in q for q in calls)

    def test_an_open_ticket_wins_over_a_closed_one(self, linear, tmp_path):
        key = marker("run-failed:pipeline")
        linear.add(f"old {key}", state="completed", completed_at="2026-01-01T00:00:00Z")
        open_one = linear.add(f"new {key}", state="started")
        outcome = _file(_rec(), linear, Ledger(tmp_path / "t.json"))
        assert outcome.identifier == open_one["identifier"]
        assert outcome.action == "commented"

    def test_a_different_problem_gets_its_own_ticket(self, linear, tmp_path):
        ledger = Ledger(tmp_path / "t.json")
        _file(_rec(), linear, ledger)
        _file(_rec("results-missing", ["1"], {"repeats": ["1"]}), linear, ledger)
        assert len(linear.issues) == 2


class TestClosedTickets:
    def test_fixed_recently_and_back_is_reopened(self, linear, tmp_path):
        issue = linear.add(
            f"x {marker('run-failed:pipeline')}",
            state="completed",
            completed_at=(NOW - timedelta(days=5)).isoformat().replace("+00:00", "Z"),
        )
        outcome = _file(_rec(), linear, Ledger(tmp_path / "t.json"))
        assert outcome.action == "reopened"
        assert linear.updates == [(issue["id"], "st-todo")]
        assert "Came back after the fix" in linear.comments[0][1]
        assert len(linear.issues) == 1

    def test_fixed_long_ago_is_commented_not_reopened(self, linear, tmp_path):
        linear.add(
            f"x {marker('run-failed:pipeline')}",
            state="completed",
            completed_at="2026-06-01T00:00:00Z",
        )
        outcome = _file(_rec(), linear, Ledger(tmp_path / "t.json"))
        assert outcome.action == "commented"
        assert linear.updates == []
        assert "after this was closed" in linear.comments[0][1]

    @pytest.mark.parametrize("state", ["canceled", "duplicate"])
    def test_a_persons_decision_stands(self, linear, tmp_path, state):
        linear.add(f"x {marker('run-failed:pipeline')}", state=state)
        outcome = _file(_rec(), linear, Ledger(tmp_path / "t.json"))
        assert outcome.action == "decided"
        assert (
            linear.comments == [] and linear.updates == [] and len(linear.issues) == 1
        )


class TestMarker:
    def test_is_plain_and_stable(self):
        m = marker("ingest:team:Bolts & Co's_*U15*")
        assert re.fullmatch(r"alert-fp-[0-9a-f]{16}", m)
        assert m == marker("ingest:team:Bolts & Co's_*U15*")
        assert m != marker("ingest:team:Bolts")

    def test_ticket_line(self):
        line = alert_tickets.ticket_line(
            alert_tickets.TicketOutcome(
                action="reopened", identifier="SB-1", url="https://l/SB-1"
            )
        )
        assert (
            line
            == r"Ticket: [SB\-1](https://l/SB-1) \(reopened, the fix did not hold\)"
        )


class TestLedger:
    def test_unreadable_reads_empty(self, tmp_path):
        (tmp_path / "t.json").write_text("{nope")
        assert Ledger(tmp_path / "t.json").get("k") == {}

    def test_no_volume_no_write(self, tmp_path):
        ledger = Ledger(tmp_path / "missing" / "t.json")
        ledger.put("k", id="1")
        assert ledger.get("k") == {"id": "1"}
        assert not (tmp_path / "missing").exists()


class TestSendAlert:
    def _settings(self, tmp_path, **over):
        (tmp_path / "state").mkdir(exist_ok=True)
        base = {
            "alert_channel": "slack",
            "slack_bot_token": "x",
            "slack_alert_channel": "A",
            "slack_notify_channel": "N",
            "alert_records": True,
            "alert_records_path": str(tmp_path / "state" / "alerts"),
            "alert_tickets": True,
            "alert_tickets_path": str(tmp_path / "state" / "t.json"),
            "linear_api_key": "lin_test",
        }
        return SimpleNamespace(**{**base, **over})

    def _send(self, settings, linear):
        from src.orchestrator.cli import _send_alert

        slack = MagicMock(return_value=True)
        with (
            patch("src.orchestrator.cli._send_slack_message", slack),
            patch.object(alert_tickets, "http_transport", return_value=linear),
        ):
            _send_alert(
                settings,
                "boom",
                subject="[match-scraper-agent] Run failed",
                alert_kind="run-failed",
                keys=["pipeline"],
                context={"phase": "pipeline"},
            )
        return slack.call_args.args[1]

    def test_the_alert_names_its_ticket_and_the_record_keeps_it(self, linear, tmp_path):
        settings = self._settings(tmp_path)
        text = self._send(settings, linear)
        assert "Investigate: `/investigate-alert a-" in text
        assert (
            "Ticket: <https://linear.app/x/issue/SB-9001|SB-9001> (new ticket)" in text
        )
        (record,) = alert_record.list_records(settings.alert_records_path, days=1)
        assert record.ticket == "SB-9001"

    def test_twice_is_still_one_ticket(self, linear, tmp_path):
        settings = self._settings(tmp_path)
        self._send(settings, linear)
        text = self._send(settings, linear)
        assert len(linear.issues) == 1
        assert "(seen again)" in text

    def test_no_key_no_ticket(self, linear, tmp_path):
        text = self._send(self._settings(tmp_path, linear_api_key=""), linear)
        assert "Ticket" not in text and linear.calls == []

    def test_linear_down_still_sends_the_alert(self, linear, tmp_path):
        linear.down = True
        text = self._send(self._settings(tmp_path), linear)
        assert "Investigate" in text and "Ticket" not in text
