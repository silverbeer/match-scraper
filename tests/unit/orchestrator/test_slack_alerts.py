"""Alerts go to Slack #sb-alerts by default, with Telegram one setting away (SB-2079)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.orchestrator.cli import _send_alert
from src.orchestrator.report import build_watchdog_report
from src.orchestrator.settings import AgentSettings
from src.orchestrator.slack_format import mdv2_to_slack


class TestMdv2ToSlack:
    def test_escapes_become_literals(self):
        assert mdv2_to_slack(r"U14\-HG 3\.5h \(prod\)\!") == "U14-HG 3.5h (prod)!"

    def test_bold_and_italic_pass_through(self):
        assert mdv2_to_slack("*Reason:* _quiet_") == "*Reason:* _quiet_"

    def test_links_become_slack_links(self):
        text = r"[U14 \- HG](https://missingtable.com/?a=1&b=2)"
        assert mdv2_to_slack(text) == "<https://missingtable.com/?a=1&amp;b=2|U14 - HG>"

    def test_angle_brackets_cannot_ping_the_room(self):
        assert (
            mdv2_to_slack(r"<!channel> a \> b & c")
            == "&lt;!channel&gt; a &gt; b &amp; c"
        )

    def test_unescaped_gt_stays_a_blockquote(self):
        assert mdv2_to_slack(">quoted") == ">quoted"

    def test_a_real_report_has_no_backslashes_left(self):
        report = build_watchdog_report(
            env="prod",
            last_run_at="2026-12-07T19:00:08+00:00",
            age_hours=9.5,
            max_age_hours=8.0,
            reason="The last successful run was 9.5h ago",
        )
        slack = mdv2_to_slack(report)
        assert "\\" not in slack
        assert "No successful run in too long" in slack
        assert "9.5h ago" in slack


def _settings(**overrides):
    base = {
        "alert_channel": "slack",
        "slack_bot_token": "xoxb",
        "telegram_bot_token": "t",
        "telegram_chat_id": "c",
    }
    return SimpleNamespace(**{**base, **overrides})


class TestSendAlert:
    def test_default_channel_is_slack(self):
        assert AgentSettings().alert_channel == "slack"

    def test_slack_gets_translated_text_and_telegram_nothing(self):
        slack = MagicMock(return_value=True)
        telegram = MagicMock()
        with (
            patch("src.orchestrator.cli._send_slack_message", slack),
            patch("telegram_notify.TelegramClient", return_value=telegram),
        ):
            assert _send_alert(_settings(), r"run \#42 failed", subject="s") is True
        assert slack.call_args.args[1] == "run #42 failed"
        telegram.send.assert_not_called()

    def test_slack_failure_falls_back_to_email(self):
        email = MagicMock(return_value=True)
        with (
            patch("src.orchestrator.cli._send_slack_message", return_value=False),
            patch("src.orchestrator.cli._send_email_alert", email),
        ):
            assert _send_alert(_settings(), "boom", subject="subj") is False
        assert email.call_args.kwargs["subject"] == "subj"
        assert "boom" in email.call_args.kwargs["body"]

    def test_telegram_channel_still_works(self):
        slack = MagicMock()
        telegram = MagicMock()
        with (
            patch("src.orchestrator.cli._send_slack_message", slack),
            patch("telegram_notify.TelegramClient", return_value=telegram),
        ):
            assert _send_alert(_settings(alert_channel="telegram"), "hi", subject="s")
        telegram.send.assert_called_once_with("hi")
        slack.assert_not_called()

    @pytest.mark.parametrize(
        ("channel", "missing"),
        [("slack", "slack_bot_token"), ("telegram", "telegram_chat_id")],
    )
    def test_unconfigured_channel_sends_nothing(self, channel, missing):
        slack = MagicMock()
        with patch("src.orchestrator.cli._send_slack_message", slack):
            settings = _settings(alert_channel=channel, **{missing: ""})
            assert _send_alert(settings, "hi", subject="s") is False
        slack.assert_not_called()


class TestNotifyChannel:
    """Notifications go to #sb-notify, alerts stay in #sb-alerts (SB-2309)."""

    def test_default_notify_channel_is_sb_notify(self):
        assert AgentSettings().slack_notify_channel == "C0CPKKTJQ02"

    def test_an_alert_uses_the_alert_channel(self):
        slack = MagicMock(return_value=True)
        with patch("src.orchestrator.cli._send_slack_message", slack):
            _send_alert(_settings(slack_notify_channel="N"), "x", subject="s")
        assert slack.call_args.kwargs.get("channel") is None

    def test_a_notification_uses_the_notify_channel(self):
        slack = MagicMock(return_value=True)
        with patch("src.orchestrator.cli._send_slack_message", slack):
            assert _send_alert(
                _settings(slack_notify_channel="N"), "x", subject="s", kind="notify"
            )
        slack.assert_called_once()
        assert slack.call_args.kwargs["channel"] == "N"

    def test_a_refused_notification_falls_back_to_the_alert_channel(self):
        # The bot not invited to #sb-notify: post in #sb-alerts, not nowhere.
        slack = MagicMock(side_effect=[False, True])
        email = MagicMock()
        with (
            patch("src.orchestrator.cli._send_slack_message", slack),
            patch("src.orchestrator.cli._send_email_alert", email),
        ):
            assert _send_alert(
                _settings(slack_notify_channel="N"), "x", subject="s", kind="notify"
            )
        assert [c.kwargs.get("channel") for c in slack.call_args_list] == ["N", None]
        email.assert_not_called()

    def test_no_notify_channel_means_the_alert_channel(self):
        slack = MagicMock(return_value=True)
        with patch("src.orchestrator.cli._send_slack_message", slack):
            _send_alert(
                _settings(slack_notify_channel=""), "x", subject="s", kind="notify"
            )
        slack.assert_called_once()
        assert slack.call_args.kwargs.get("channel") is None

    def test_slack_message_posts_to_the_given_channel(self):
        response = MagicMock()
        response.json.return_value = {"ok": True}
        with patch("httpx.post", return_value=response) as post:
            from src.orchestrator.cli import _send_slack_message

            settings = SimpleNamespace(slack_bot_token="xoxb", slack_alert_channel="A")
            assert _send_slack_message(settings, "hi", channel="N")
            assert _send_slack_message(settings, "hi")
        assert [c.kwargs["json"]["channel"] for c in post.call_args_list] == ["N", "A"]
