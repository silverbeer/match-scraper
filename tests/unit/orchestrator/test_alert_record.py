"""Alert records: an ID per #sb-alerts message, openable by a coding agent (SB-2313)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from src.orchestrator import alert_record
from src.orchestrator.cli import _send_alert, app

NOW = datetime(2026, 12, 24, 3, 40, tzinfo=UTC)


def _record(**overrides):
    fields = {
        "subject": "[match-scraper-agent] Official results not in MT",
        "message": "⚠️ 1 official result(s) were not in MT",
        "kind": "results-missing",
        "keys": ["46959"],
        "context": {"placeholder": ["46959"]},
        "now": NOW,
    }
    return alert_record.build(**{**fields, **overrides})


class TestFingerprint:
    def test_order_and_repeats_do_not_change_it(self):
        assert alert_record.fingerprint("k", ["b", "a", "b"]) == "k:a,b"
        assert alert_record.fingerprint("k", ["a", "b"]) == alert_record.fingerprint(
            "k", ["b", "a"]
        )

    def test_no_keys_is_the_kind_alone(self):
        assert alert_record.fingerprint("watchdog-stale") == "watchdog-stale"
        assert alert_record.fingerprint("k", ["", "  "]) == "k"

    def test_numbers_and_strings_agree(self):
        assert alert_record.fingerprint("k", [46959]) == "k:46959"

    def test_a_long_key_list_is_hashed_stably(self):
        keys = [str(n) for n in range(40000, 40100)]
        fp = alert_record.fingerprint("results-missing", keys)
        assert fp.startswith("results-missing:100keys:")
        assert len(fp) < 60
        assert fp == alert_record.fingerprint("results-missing", reversed(keys))

    def test_two_nights_of_one_problem_share_it_not_the_id(self):
        first = _record()
        second = _record(now=NOW + timedelta(days=1))
        assert first.fingerprint == second.fingerprint == "results-missing:46959"
        assert first.id != second.id


class TestIds:
    def test_shape(self):
        record = _record()
        assert record.id.startswith("a-20261224-0340-")
        assert alert_record.valid_id(record.id)

    @pytest.mark.parametrize(
        "bad", ["", "a-2026-1", "../etc/passwd", "a-20261224-0340-zzzz", "x" * 30]
    )
    def test_anything_else_is_refused(self, bad):
        assert not alert_record.valid_id(bad)
        assert alert_record.load("/nowhere", bad) is None

    def test_kind_from_subject(self):
        assert (
            alert_record.kind_for("[match-scraper-agent] Official results not in MT")
            == "official-results-not-in-mt"
        )
        assert alert_record.kind_for("") == "alert"


class TestPodAndJob:
    def test_from_hostname(self, monkeypatch):
        monkeypatch.setenv("HOSTNAME", "match-scraper-completeness-29968060-cz4ck")
        record = _record()
        assert record.pod == "match-scraper-completeness-29968060-cz4ck"
        assert record.job == "match-scraper-completeness-29968060"

    def test_a_laptop_hostname_is_no_job(self, monkeypatch):
        monkeypatch.setenv("HOSTNAME", "mini")
        assert _record().job == ""


class TestSaveAndLoad:
    def test_round_trip(self, tmp_path):
        record = _record()
        assert alert_record.save(tmp_path / "alerts", record)
        loaded = alert_record.load(tmp_path / "alerts", record.id)
        assert loaded == record

    def test_without_the_volume_nothing_is_saved(self, tmp_path):
        # A job without the PVC: saving into the container would print an ID
        # nobody can open.
        assert not alert_record.save(tmp_path / "missing" / "alerts", _record())
        assert not (tmp_path / "missing").exists()

    def test_an_unwritable_directory_is_no_crash(self, tmp_path):
        (tmp_path / "alerts").write_text("a file, not a directory")
        assert not alert_record.save(tmp_path / "alerts", _record())

    def test_old_records_are_pruned(self, tmp_path):
        root = tmp_path / "alerts"
        old = _record(now=NOW - timedelta(days=alert_record.KEEP_DAYS + 1))
        alert_record.save(root, old)
        alert_record.save(root, _record())
        assert alert_record.load(root, old.id) is None
        assert len(list(root.glob("a-*.json"))) == 1

    def test_a_runaway_job_cannot_fill_the_volume(self, tmp_path, monkeypatch):
        monkeypatch.setattr(alert_record, "MAX_RECORDS", 3)
        root = tmp_path / "alerts"
        for minute in range(5):
            alert_record.save(root, _record(now=NOW + timedelta(minutes=minute)))
        names = sorted(p.name for p in root.glob("a-*.json"))
        assert len(names) == 3
        assert names[0].startswith("a-20261224-0342-")

    def test_a_huge_context_is_bounded(self, tmp_path):
        record = _record(context={"keys": ["x" * 100] * 500})
        assert record.context["truncated"] is True
        assert len(record.model_dump_json()) < 20_000

    def test_corrupt_records_are_skipped_in_lists(self, tmp_path):
        root = tmp_path / "alerts"
        good = _record(now=datetime.now(tz=UTC))
        alert_record.save(root, good)
        (root / "a-20991231-0000-0000.json").write_text("{not json")
        assert [r.id for r in alert_record.list_records(root)] == [good.id]

    def test_list_is_newest_first_within_the_window(self, tmp_path):
        root = tmp_path / "alerts"
        now = datetime.now(tz=UTC)
        ids = []
        for days in (10, 2, 1):
            r = _record(now=now - timedelta(days=days))
            alert_record.save(root, r)
            ids.append(r.id)
        assert [r.id for r in alert_record.list_records(root, days=7)] == [
            ids[2],
            ids[1],
        ]
        assert alert_record.list_records(tmp_path / "none") == []


class TestBrief:
    def test_has_what_an_agent_needs(self, monkeypatch):
        monkeypatch.setenv("HOSTNAME", "match-scraper-completeness-29968060-cz4ck")
        text = alert_record.brief(_record())
        assert "# Investigate match-scraper alert a-20261224-0340-" in text
        assert "runbook section `results-missing`" in text
        assert "logs match-scraper-completeness-29968060-cz4ck" in text
        assert '"placeholder"' in text
        assert alert_record.marker("results-missing:46959") in text
        assert "dry run first" in text

    def test_repeats_are_called_out(self):
        earlier = _record(now=NOW - timedelta(days=1))
        text = alert_record.brief(_record(), also_seen=[earlier])
        assert "Seen before" in text and "23 Dec" in text

    def test_no_pod_no_log_command(self, monkeypatch):
        monkeypatch.delenv("HOSTNAME", raising=False)
        assert "kubectl" not in alert_record.brief(_record())


def _settings(tmp_path, **overrides):
    (tmp_path / "state").mkdir(exist_ok=True)
    base = {
        "alert_channel": "slack",
        "slack_bot_token": "xoxb",
        "slack_alert_channel": "C-ALERTS",
        "slack_notify_channel": "C-NOTIFY",
        "telegram_bot_token": "t",
        "telegram_chat_id": "c",
        "alert_records": True,
        "alert_records_path": str(tmp_path / "state" / "alerts"),
    }
    return SimpleNamespace(**{**base, **overrides})


class TestSendAlert:
    def _send(self, settings, message="⚠️ boom", **kwargs):
        slack = MagicMock(return_value=True)
        with patch("src.orchestrator.cli._send_slack_message", slack):
            assert _send_alert(
                settings, message, subject="[match-scraper-agent] Run failed", **kwargs
            )
        return slack.call_args.args[1]

    def _saved(self, settings):
        return alert_record.list_records(settings.alert_records_path)

    def test_an_alert_carries_its_id_and_is_saved(self, tmp_path):
        settings = _settings(tmp_path)
        text = self._send(
            settings,
            alert_kind="run-failed",
            keys=["planning"],
            context={"phase": "planning"},
        )
        (record,) = self._saved(settings)
        assert text.endswith(f"Investigate: `/investigate-alert {record.id}`")
        assert record.kind == "run-failed"
        assert record.fingerprint == "run-failed:planning"
        assert record.context == {"phase": "planning"}
        assert record.message == "⚠️ boom"  # the Slack text, without the footer

    def test_the_kind_defaults_from_the_subject(self, tmp_path):
        settings = _settings(tmp_path)
        self._send(settings)
        (record,) = self._saved(settings)
        assert record.kind == "run-failed"

    def test_a_notification_carries_no_id(self, tmp_path):
        settings = _settings(tmp_path)
        text = self._send(settings, kind="notify")
        assert "Investigate" not in text
        assert self._saved(settings) == []

    def test_records_off_means_no_id(self, tmp_path):
        settings = _settings(tmp_path, alert_records=False)
        assert "Investigate" not in self._send(settings)

    def test_an_unsaved_record_means_no_id(self, tmp_path):
        settings = _settings(tmp_path, alert_records_path=str(tmp_path / "x" / "y"))
        assert "Investigate" not in self._send(settings)

    def test_a_schedule_release_is_news_not_a_problem(self, tmp_path):
        settings = _settings(tmp_path)
        slack = MagicMock(return_value=True)
        with patch("src.orchestrator.cli._send_slack_message", slack):
            _send_alert(
                settings,
                "live",
                subject="[match-scraper-agent] MLS Next schedule published",
            )
        assert "Investigate" not in slack.call_args.args[1]
        assert self._saved(settings) == []


class TestBriefTicket:
    def test_a_filed_ticket_is_named(self):
        record = _record()
        record.ticket = "SB-9001"
        assert "tracked in SB-9001" in alert_record.brief(record)


class TestCli:
    def _seed(self, tmp_path):
        root = tmp_path / "alerts"
        now = datetime.now(tz=UTC)
        first = _record(now=now - timedelta(days=1))
        second = _record(now=now)
        alert_record.save(root, first)
        alert_record.save(root, second)
        return root, first, second

    def test_show(self, tmp_path):
        root, _, second = self._seed(tmp_path)
        result = CliRunner().invoke(
            app, ["alert", "show", second.id, "--path", str(root)]
        )
        assert result.exit_code == 0
        assert json.loads(result.output)["fingerprint"] == "results-missing:46959"

    def test_brief_lists_the_earlier_one(self, tmp_path):
        root, first, second = self._seed(tmp_path)
        result = CliRunner().invoke(
            app, ["alert", "brief", second.id, "--path", str(root)]
        )
        assert result.exit_code == 0
        assert "Seen before** with the same fingerprint (1)" in result.output

    def test_list(self, tmp_path):
        root, first, second = self._seed(tmp_path)
        result = CliRunner().invoke(app, ["alert", "list", "--path", str(root)])
        assert result.output.splitlines()[0].startswith(second.id)
        assert first.id in result.output

    def test_unknown_and_malformed_ids(self, tmp_path):
        root, _, _ = self._seed(tmp_path)
        missing = CliRunner().invoke(
            app, ["alert", "show", "a-20200101-0000-abcd", "--path", str(root)]
        )
        assert missing.exit_code == 1 and "kept 60 days" in missing.output
        bad = CliRunner().invoke(app, ["alert", "show", "../x", "--path", str(root)])
        assert bad.exit_code == 2

    def test_empty_list(self, tmp_path):
        result = CliRunner().invoke(app, ["alert", "list", "--path", str(tmp_path)])
        assert "No alerts in the last 7 days" in result.output
