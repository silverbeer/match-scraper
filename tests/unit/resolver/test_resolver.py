"""The alert resolver: diagnose in the thread, act only on an allowed reply (SB-2315)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from src.resolver import actions, diagnose
from src.resolver.loop import Deps, format_diagnosis, tick
from src.resolver.state import Action, Diagnosis, ResolverState

ME = "U0CDSGDBKGW"
CH = "C-ALERTS"
MT = Path("/mt/backend")
ALERT_TEXT = "⚠️ boom\n\nInvestigate: `/investigate-alert a-20261225-0340-abcd`"
RERUN = "kubectl --context rancher-desktop -n match-scraper create job fix-1 --from=cronjob/match-scraper-completeness"


class TestAllowlist:
    def test_a_cronjob_rerun(self):
        ok = actions.allowed(RERUN, mt_backend=MT)
        assert ok.argv[-1] == "--from=cronjob/match-scraper-completeness"
        assert ok.label == "re-run CronJob match-scraper-completeness"

    def test_command_prefix_is_fine(self):
        assert actions.allowed("command " + RERUN, mt_backend=MT) is not None

    def test_an_alias(self):
        ok = actions.allowed(
            'mt --env prod team alias add 1013 --alias "Metro North Bolts" --league Academy',
            mt_backend=MT,
        )
        assert ok.argv[0] == "/mt/backend/.venv/bin/mt"
        assert ok.argv[1:] == [
            "--env",
            "prod",
            "team",
            "alias",
            "add",
            "1013",
            "--alias",
            "Metro North Bolts",
            "--league",
            "Academy",
        ]
        assert ok.cwd == "/mt/backend"

    @pytest.mark.parametrize(
        "command",
        [
            "rm -rf /",
            "kubectl --context rancher-desktop -n match-scraper delete job x",
            "kubectl --context lke560651-ctx -n match-scraper create job x --from=cronjob/match-scraper-agent",
            "kubectl --context rancher-desktop -n sb-agents create job x --from=cronjob/match-scraper-agent",
            "kubectl --context rancher-desktop -n match-scraper create job x --from=cronjob/rabbitmq",
            "kubectl --context rancher-desktop -n match-scraper create job X_bad --from=cronjob/match-scraper-agent",
            RERUN + " --dry-run=server",
            RERUN + "; rm -rf ~",
            "mt --env prod team merge 1 2 --yes",
            'mt --env prod team alias add 1 --alias "x" --league Pro',
            'mt --env prod team alias add 1 --name "x"',
            "mt --env prod team alias add 1 --alias '$(id)'",
            'mt --env prod team alias add 1 --alias "unterminated',
            "",
        ],
    )
    def test_everything_else_is_refused(self, command):
        assert actions.allowed(command, mt_backend=MT) is None

    def test_run_reports_code_and_tail(self, tmp_path):
        ok = actions.Approved(
            argv=["sh", "-c", "seq 1 40; exit 3"], cwd=str(tmp_path), label="x"
        )
        code, out = actions.run(ok)
        assert code == 3
        assert out.splitlines()[0] == "16" and out.splitlines()[-1] == "40"

    def test_a_missing_binary_is_a_failure_not_a_crash(self, tmp_path):
        code, out = actions.run(
            actions.Approved(argv=["/nope/x"], cwd=str(tmp_path), label="x")
        )
        assert code == 1 and "nope" in out


def _diag(command=RERUN, kind="dry-run", question=""):
    return Diagnosis(
        what_happened="The <job> failed & stopped.",
        why="RabbitMQ restarted.",
        action=Action(command=command, kind=kind),
        decider="person",
        question=question,
        cost_usd=0.12,
    )


class FakeSlack:
    def __init__(self):
        self.top: list[dict] = []
        self.threads: dict[str, list[dict]] = {}
        self.posts: list[tuple[str, str]] = []
        self.reactions: list[tuple[str, str]] = []
        self.react_error: Exception | None = None

    def history(self, channel, oldest):
        assert channel == CH
        return [m for m in self.top if float(m["ts"]) > float(oldest)]

    def replies(self, channel, ts):
        return list(self.threads.get(ts, []))

    def post(self, channel, text, *, thread_ts=None):
        self.posts.append((thread_ts, text))
        return "9999.0"

    def react(self, channel, ts, name):
        if self.react_error:
            raise self.react_error
        self.reactions.append((ts, name))

    def say(self, ts, text, user=ME, at="2000.0"):
        self.threads.setdefault(ts, []).append({"ts": at, "user": user, "text": text})


@pytest.fixture
def world():
    slack = FakeSlack()
    calls = {"diagnose": [], "run": [], "ticket": []}
    diagnosis = {"value": _diag()}

    def fake_diagnose(brief, notes):
        calls["diagnose"].append((brief, list(notes)))
        if isinstance(diagnosis["value"], Exception):
            raise diagnosis["value"]
        return diagnosis["value"]

    deps = Deps(
        slack=slack,
        channel=CH,
        allowed_users=frozenset({ME}),
        brief=lambda alert_id: f"brief {alert_id}",
        diagnose=fake_diagnose,
        allowed=lambda command: actions.allowed(command, mt_backend=MT),
        run=lambda approved: calls["run"].append(approved.argv)
        or (0, "job.batch/fix-1 created"),
        ticket=lambda alert_id: calls["ticket"].append(alert_id)
        or "SB-9001 (new ticket)",
        now=lambda: 1000.0,
    )
    state = ResolverState()
    tick(state, deps)  # the first poll only sets the cursor
    return state, deps, slack, calls, diagnosis


def _alert(slack, ts="1001.0", text=ALERT_TEXT):
    slack.top.append({"ts": ts, "text": text, "bot_id": "B1"})


class TestPoll:
    def test_the_first_poll_diagnoses_nothing_old(self):
        slack = FakeSlack()
        _alert(slack, ts="10.0")
        deps = Deps(
            slack=slack,
            channel=CH,
            allowed_users=frozenset(),
            brief=str,
            diagnose=None,
            allowed=None,
            run=None,
            ticket=None,
            now=lambda: 1000.0,
        )
        state = ResolverState()
        tick(state, deps)
        assert state.cursor == "1000.000000" and slack.posts == []

    def test_a_new_alert_gets_a_diagnosis_in_its_thread(self, world):
        state, deps, slack, calls, _ = world
        _alert(slack)
        tick(state, deps)
        assert calls["diagnose"] == [("brief a-20261225-0340-abcd", [])]
        (t1, first), (t2, second) = slack.posts
        assert t1 == t2 == "1001.0"
        assert "Investigating `a-20261225-0340-abcd`" in first
        assert "&lt;job&gt; failed &amp; stopped" in second
        assert "`approve` to re-run CronJob match-scraper-completeness" in second
        assert state.cursor == "1001.0"

    def test_messages_without_an_id_are_ignored(self, world):
        state, deps, slack, calls, _ = world
        _alert(slack, text="📈 digest")
        tick(state, deps)
        assert slack.posts == [] and calls["diagnose"] == []

    def test_an_alert_is_diagnosed_once(self, world):
        state, deps, slack, calls, _ = world
        _alert(slack)
        tick(state, deps)
        state.cursor = "0"  # even if the cursor went back
        tick(state, deps)
        assert len(calls["diagnose"]) == 1

    def test_a_failed_diagnosis_is_said_and_a_reply_retries(self, world):
        state, deps, slack, calls, diagnosis = world
        diagnosis["value"] = RuntimeError("claude exited 1")
        _alert(slack)
        tick(state, deps)
        assert "Diagnosis failed: claude exited 1" in slack.posts[-1][1]
        assert state.threads["1001.0"].status == "failed"
        diagnosis["value"] = _diag()
        slack.say("1001.0", "try again")
        tick(state, deps)
        assert state.threads["1001.0"].status == "proposed"


class TestReplies:
    def _ready(self, world):
        state, deps, slack, calls, diagnosis = world
        _alert(slack)
        tick(state, deps)
        slack.posts.clear()
        return state, deps, slack, calls, diagnosis

    def test_approve_runs_the_allowed_command_once(self, world):
        state, deps, slack, calls, _ = self._ready(world)
        slack.say("1001.0", "approve")
        tick(state, deps)
        tick(state, deps)  # the same reply is not handled twice
        assert calls["run"] == [RERUN.split()]
        assert "Running" in slack.posts[0][1]
        assert (
            "✅ Exit 0." in slack.posts[1][1] and "fix-1 created" in slack.posts[1][1]
        )
        assert state.threads["1001.0"].status == "done"

    def test_only_allowed_people_count(self, world):
        state, deps, slack, calls, _ = self._ready(world)
        slack.say("1001.0", "approve", user="U-SOMEONE-ELSE")
        slack.threads["1001.0"].append(
            {"ts": "2001.0", "bot_id": "B1", "text": "approve"}
        )
        tick(state, deps)
        assert calls["run"] == [] and slack.posts == []
        assert slack.reactions == []

    def test_a_disallowed_proposal_is_never_run(self, world):
        state, deps, slack, calls, diagnosis = world
        diagnosis["value"] = _diag(
            command="kubectl --context rancher-desktop -n match-scraper delete pod x"
        )
        _alert(slack)
        tick(state, deps)
        assert "Not a command I'm allowed to run" in slack.posts[-1][1]
        assert "`approve`" not in slack.posts[-1][1]
        slack.say("1001.0", "approve")
        tick(state, deps)
        assert calls["run"] == []
        assert "Not a command I'm allowed to run" in slack.posts[-1][1]

    def test_nothing_to_run(self, world):
        state, deps, slack, calls, diagnosis = world
        diagnosis["value"] = _diag(command="", kind="none", question="Which date?")
        _alert(slack)
        tick(state, deps)
        assert (
            "nothing to run" in slack.posts[-1][1]
            and "Which date?" in slack.posts[-1][1]
        )
        slack.say("1001.0", "go")
        tick(state, deps)
        assert slack.posts[-1][1] == "Nothing proposed to run." and calls["run"] == []

    def test_reject_closes_and_later_replies_are_ignored(self, world):
        state, deps, slack, calls, _ = self._ready(world)
        slack.say("1001.0", "Reject.")
        tick(state, deps)
        slack.say("1001.0", "approve", at="2001.0")
        tick(state, deps)
        assert [p[1] for p in slack.posts] == ["👍 Closed. Nothing was run."]
        assert calls["run"] == []

    def test_ticket(self, world):
        state, deps, slack, calls, _ = self._ready(world)
        slack.say("1001.0", "<@U0BOT> ticket")
        tick(state, deps)
        assert calls["ticket"] == ["a-20261225-0340-abcd"]
        assert slack.posts[-1][1] == "🎫 SB-9001 (new ticket)"
        assert slack.reactions == [("2000.0", "eyes")]

    def test_a_failed_reaction_never_stops_the_reply(self, world):
        state, deps, slack, calls, _ = self._ready(world)
        slack.react_error = RuntimeError("missing_scope")
        slack.say("1001.0", "ticket")
        tick(state, deps)
        assert calls["ticket"] == ["a-20261225-0340-abcd"]

    def test_anything_else_steers_a_new_diagnosis(self, world):
        state, deps, slack, calls, _ = self._ready(world)
        slack.say("1001.0", "RabbitMQ was fine, check the worker log")
        tick(state, deps)
        assert calls["diagnose"][-1] == (
            "brief a-20261225-0340-abcd",
            ["RabbitMQ was fine, check the worker log"],
        )
        assert "Diagnosis" in slack.posts[-1][1]

    def test_state_survives_a_restart(self, world, tmp_path):
        state, deps, slack, calls, _ = self._ready(world)
        state.save(tmp_path / "s.json")
        again = ResolverState.load(tmp_path / "s.json")
        assert again.threads["1001.0"].diagnosis.action.command == RERUN
        assert ResolverState.load(tmp_path / "missing.json").cursor == ""


class TestFormat:
    def test_writes_prod_is_marked(self):
        text = format_diagnosis("a-1", _diag(kind="writes-prod"), None)
        assert "(*writes prod*)" in text
        assert "run it yourself" in text


class TestDiagnose:
    def _runner(self, payload, code=0):
        seen = {}

        def run(argv, cwd, timeout):
            seen.update(argv=argv, cwd=cwd)
            return subprocess.CompletedProcess(
                argv,
                code,
                stdout=json.dumps(payload) if payload is not None else "oops",
                stderr="",
            )

        return run, seen

    def test_isolated_read_only_and_structured(self):
        output = {
            "what_happened": "x",
            "why": "y",
            "action": {"command": "", "kind": "none"},
            "decider": "agent",
            "question": "",
        }
        run, seen = self._runner(
            {"structured_output": output, "total_cost_usd": 0.2, "num_turns": 3}
        )
        d = diagnose.diagnose("BRIEF", repo="/repo", notes=["n1"], runner=run)
        assert d.cost_usd == 0.2 and d.decider == "agent"
        argv = seen["argv"]
        # The user's settings must not widen the allowlist.
        assert argv[argv.index("--setting-sources") + 1] == ""
        assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
        tools = argv[argv.index("--allowedTools") + 1 : argv.index("--output-format")]
        assert "Bash" not in tools and all("delete" not in t for t in tools)
        assert "BRIEF" in argv[2] and "- n1" in argv[2]
        assert seen["cwd"] == "/repo"

    def test_no_diagnosis_raises(self):
        run, _ = self._runner({"is_error": True, "result": "budget"})
        with pytest.raises(RuntimeError, match="no diagnosis"):
            diagnose.diagnose("B", repo="/r", runner=run)

    def test_garbage_raises(self):
        run, _ = self._runner(None, code=1)
        with pytest.raises(RuntimeError, match="exited 1"):
            diagnose.diagnose("B", repo="/r", runner=run)
