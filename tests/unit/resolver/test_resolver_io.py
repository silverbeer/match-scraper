"""The resolver's edges: Slack calls and CLI wiring (SB-2315)."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from src.orchestrator.alert_record import build
from src.resolver import cli
from src.resolver.slack import Slack, SlackError
from src.resolver.state import Action, Diagnosis, ResolverState, Thread


class TestSlack:
    def _patch(self, monkeypatch, body, seen):
        def fake(url, **kwargs):
            seen.append((url, kwargs))
            return httpx.Response(200, json=body, request=httpx.Request("GET", url))

        monkeypatch.setattr(httpx, "get", fake)
        monkeypatch.setattr(httpx, "post", fake)

    def test_history_is_oldest_first(self, monkeypatch):
        seen = []
        self._patch(
            monkeypatch, {"ok": True, "messages": [{"ts": "3"}, {"ts": "1"}]}, seen
        )
        assert [m["ts"] for m in Slack("xoxb").history("C", "0")] == ["1", "3"]
        assert seen[0][1]["params"] == {"channel": "C", "oldest": "0", "limit": 100}
        assert seen[0][1]["headers"] == {"Authorization": "Bearer xoxb"}

    def test_replies_drop_the_parent(self, monkeypatch):
        self._patch(
            monkeypatch, {"ok": True, "messages": [{"ts": "1"}, {"ts": "2"}]}, []
        )
        assert Slack("x").replies("C", "1") == [{"ts": "2"}]

    def test_post_in_thread(self, monkeypatch):
        seen = []
        self._patch(monkeypatch, {"ok": True, "ts": "5"}, seen)
        assert Slack("x").post("C", "hi", thread_ts="1") == "5"
        assert seen[0][1]["json"] == {
            "channel": "C",
            "text": "hi",
            "unfurl_links": False,
            "thread_ts": "1",
        }

    def test_react(self, monkeypatch):
        seen = []
        self._patch(monkeypatch, {"ok": True}, seen)
        Slack("x").react("C", "1.5", "eyes")
        assert seen[0][0].endswith("/reactions.add")
        assert seen[0][1]["json"] == {
            "channel": "C",
            "timestamp": "1.5",
            "name": "eyes",
        }

    def test_react_twice_is_fine(self, monkeypatch):
        self._patch(monkeypatch, {"ok": False, "error": "already_reacted"}, [])
        Slack("x").react("C", "1", "eyes")

    def test_react_other_errors_raise(self, monkeypatch):
        self._patch(monkeypatch, {"ok": False, "error": "missing_scope"}, [])
        with pytest.raises(SlackError, match="missing_scope"):
            Slack("x").react("C", "1", "eyes")

    def test_errors_raise(self, monkeypatch):
        self._patch(monkeypatch, {"ok": False, "error": "not_in_channel"}, [])
        with pytest.raises(SlackError, match="not_in_channel"):
            Slack("x").post("C", "hi")


class TestState:
    def test_old_threads_are_forgotten(self, tmp_path):
        state = ResolverState(
            threads={f"{n}.0": Thread(alert_id="a") for n in range(250)}
        )
        state.save(tmp_path / "s.json")
        again = ResolverState.load(tmp_path / "s.json")
        assert (
            len(again.threads) == 200
            and "249.0" in again.threads
            and "0.0" not in again.threads
        )


def _record_json():
    return build(
        subject="[match-scraper-agent] Run failed",
        message="m",
        kind="run-failed",
        keys=["pipeline"],
        context={"phase": "pipeline"},
    ).model_dump_json()


class TestCli:
    def test_record_cmd_runs_the_script(self, monkeypatch):
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, stdout="BRIEF", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        assert cli._record_cmd("brief", "a-1") == "BRIEF"
        assert seen["argv"][0].endswith("scripts/alert-record.sh")

    def test_record_cmd_failure_raises(self, monkeypatch):
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "No record", ""),
        )
        with pytest.raises(RuntimeError, match="No record"):
            cli._record_cmd("show", "a-1")

    def test_ticket_needs_a_key(self, monkeypatch):
        monkeypatch.delenv("LINEAR_API_KEY", raising=False)
        with pytest.raises(RuntimeError, match="LINEAR_API_KEY"):
            cli._ticket("a-1")

    @pytest.mark.parametrize(
        "outcome",
        [None, SimpleNamespace(action="filed", identifier="SB-1", url="https://l/1")],
    )
    def test_ticket(self, monkeypatch, tmp_path, outcome):
        from src.orchestrator import alert_tickets

        monkeypatch.setenv("LINEAR_API_KEY", "k")
        monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
        monkeypatch.setattr(cli, "_record_cmd", lambda *a: _record_json())
        plans = []
        monkeypatch.setattr(
            alert_tickets,
            "file_or_update",
            lambda r, p, **kw: plans.append(p) or outcome,
        )
        if outcome is None:
            with pytest.raises(RuntimeError, match="nothing was filed"):
                cli._ticket("a-1")
        else:
            assert cli._ticket("a-1") == "<https://l/1|SB-1> (new ticket)"
        assert plans[0].fingerprint == "run-failed:pipeline"

    def test_ticket_for_a_kind_with_no_plan(self, monkeypatch, tmp_path):
        from src.orchestrator import alert_tickets

        record = build(
            subject="[match-scraper-agent] Official results not in MT",
            message="m",
            kind="results-missing",
            keys=["46959"],
            context={"placeholder": ["46959"]},
        )
        monkeypatch.setenv("LINEAR_API_KEY", "k")
        monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
        monkeypatch.setattr(cli, "_record_cmd", lambda *a: record.model_dump_json())
        plans = []
        monkeypatch.setattr(
            alert_tickets,
            "file_or_update",
            lambda r, p, **kw: plans.append(p)
            or SimpleNamespace(action="commented", identifier="SB-2", url=""),
        )
        assert cli._ticket("a-1") == "SB-2 (seen again)"
        assert plans[0].fingerprint == "results-missing:46959"
        assert "asked for a ticket" in plans[0].why

    def test_deps_need_a_token(self, monkeypatch):
        monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
        with pytest.raises(Exception, match="SLACK_BOT_TOKEN"):
            cli._deps()

    def test_deps_wiring(self, monkeypatch):
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb")
        monkeypatch.setenv("RESOLVER_USERS", "U1,U2")
        monkeypatch.setattr(cli, "_record_cmd", lambda *a: "BRIEF " + a[1])
        calls = []
        monkeypatch.setattr(
            cli.diagnose,
            "diagnose",
            lambda brief, **kw: calls.append((brief, kw)) or "D",
        )
        deps = cli._deps()
        assert deps.allowed_users == frozenset({"U1", "U2"})
        assert deps.channel == "C0CDUDR6N6N"
        assert deps.brief("a-1") == "BRIEF a-1"
        assert deps.diagnose("B", ["n"]) == "D" and calls[0][1]["notes"] == ["n"]
        assert deps.allowed("rm -rf /") is None

    def test_run_once_polls_and_saves(self, monkeypatch, tmp_path):
        monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
        monkeypatch.setattr(cli, "_deps", lambda: "DEPS")
        ticks = []
        monkeypatch.setattr(
            cli,
            "tick",
            lambda state, deps: ticks.append(deps) or setattr(state, "cursor", "7.0"),
        )
        result = CliRunner().invoke(cli.app, ["run", "--once"])
        assert result.exit_code == 0 and ticks == ["DEPS"]
        assert ResolverState.load(tmp_path / "state.json").cursor == "7.0"

    def test_a_failed_poll_is_survived(self, monkeypatch, tmp_path):
        monkeypatch.setattr(cli, "STATE_DIR", tmp_path)
        monkeypatch.setattr(cli, "_deps", lambda: "DEPS")

        def boom(state, deps):
            raise RuntimeError("slack down")

        monkeypatch.setattr(cli, "tick", boom)
        result = CliRunner().invoke(cli.app, ["run", "--once"])
        assert result.exit_code == 0 and "poll failed: slack down" in result.output

    def test_diagnose_command_prints(self, monkeypatch):
        monkeypatch.setattr(cli, "_record_cmd", lambda *a: "BRIEF")
        d = Diagnosis(what_happened="w", why="y", action=Action(), decider="agent")
        monkeypatch.setattr(cli.diagnose, "diagnose", lambda brief, **kw: d)
        result = CliRunner().invoke(cli.app, ["diagnose", "a-1"])
        assert json.loads(result.output)["what_happened"] == "w"
