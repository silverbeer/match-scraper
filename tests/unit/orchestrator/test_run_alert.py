"""The run report reaches the alert channel only when it needs a person (SB-1679)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.orchestrator.cli import _send_run_report

FAILURE = {"kind": "team", "raw_name": "Some FC", "match_count": 2}


def _ctx(**overrides):
    ctx = SimpleNamespace(
        missing_table_api_url="http://mt",
        missing_table_api_key="k",
        _started_at=None,
        _scraped_matches=[],
        _submission_errors=[],
        _protected_matches=[],
        _mt_status="ok",
        _scrape_plan=None,
        dry_run=False,
    )
    for k, v in overrides.items():
        setattr(ctx, k, v)
    return ctx


@pytest.fixture(params=["slack", "telegram"])
def channel(request):
    """Every rule holds on both alert channels (SB-2079)."""
    return request.param


def _send(tmp_path, ctx, failures, channel="slack"):
    settings = SimpleNamespace(
        alert_channel=channel,
        slack_bot_token="xoxb",
        telegram_bot_token="t",
        telegram_chat_id="c",
        alert_state_path=str(tmp_path / "alerts.json"),
    )
    result = SimpleNamespace(
        summary="", actions=[], matches_found=0, matches_submitted=0
    )
    client = MagicMock()
    slack = MagicMock(return_value=True)
    with (
        patch(
            "src.orchestrator.ingest_failures.fetch_ingest_failures",
            return_value=failures,
        ),
        patch("telegram_notify.TelegramClient", return_value=client),
        patch("src.orchestrator.cli._send_slack_message", slack),
    ):
        _send_run_report(
            settings=settings, result=result, ctx=ctx, env="prod", target=None
        )
    return client.send.call_count + slack.call_count


def test_quiet_run_sends_nothing(tmp_path, channel):
    assert _send(tmp_path, _ctx(), [], channel) == 0


def test_mt_failure_sends(tmp_path, channel):
    assert _send(tmp_path, _ctx(_mt_status="failed: 504"), [], channel) == 1


def test_rejected_name_alerts_once_a_day(tmp_path, channel):
    assert _send(tmp_path, _ctx(), [FAILURE], channel) == 1
    assert _send(tmp_path, _ctx(), [FAILURE], channel) == 0


def test_withheld_scores_alone_send_nothing(tmp_path, channel):
    # The feed has not scored a played match yet: the protection working, not
    # a problem. It fired 44 of 57 #sb-alerts messages in December (SB-2310).
    protected = [{"home_team": "Rhode Island Surf SC", "away_team": "NEFC South"}]
    assert _send(tmp_path, _ctx(_protected_matches=protected), [], channel) == 0
