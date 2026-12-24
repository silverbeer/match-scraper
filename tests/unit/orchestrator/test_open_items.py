"""Needs-a-person findings: alert once, then the digest lists them (SB-2312)."""

from __future__ import annotations

from datetime import date

from src.orchestrator.digest import DigestSummary, build_digest_report
from src.orchestrator.open_items import OpenItem, read_open, sync

D1, D2 = date(2026, 12, 3), date(2026, 12, 24)


def test_a_first_report_is_new_and_recorded(tmp_path):
    path = str(tmp_path / "items.json")
    assert sync(path, "results", {"26847": "placeholder"}, D1) == ["26847"]
    (item,) = read_open(path)
    assert (item.game_key, item.first_seen, item.last_seen) == ("26847", D1, D1)


def test_a_repeat_is_not_new_and_keeps_its_first_day(tmp_path):
    path = str(tmp_path / "items.json")
    sync(path, "results", {"26847": "placeholder"}, D1)
    assert sync(path, "results", {"26847": "placeholder"}, D2) == []
    (item,) = read_open(path)
    assert (item.first_seen, item.last_seen) == (D1, D2)


def test_a_key_no_longer_reported_is_resolved(tmp_path):
    path = str(tmp_path / "items.json")
    sync(path, "results", {"1": "a", "2": "b"}, D1)
    sync(path, "results", {"2": "b"}, D2)
    assert [i.game_key for i in read_open(path)] == ["2"]


def test_sources_do_not_resolve_each_other(tmp_path):
    path = str(tmp_path / "items.json")
    sync(path, "results", {"1": "a"}, D1)
    sync(path, "reconcile", {}, D2)
    assert [i.source for i in read_open(path)] == ["results"]


def test_a_dry_sync_writes_nothing_but_still_says_what_is_new(tmp_path):
    path = str(tmp_path / "items.json")
    assert sync(path, "results", {"1": "a"}, D1, write=False) == ["1"]
    assert read_open(path) == []


def test_an_unreadable_ledger_makes_everything_new(tmp_path):
    path = tmp_path / "items.json"
    path.write_text("{not json")
    assert sync(str(path), "results", {"1": "a"}, D1) == ["1"]


def test_the_digest_lists_open_items_with_their_age():
    items = [
        OpenItem(
            source="results",
            game_key="26847",
            need="result on the placeholder date",
            first_seen=D1,
            last_seen=D2,
        )
    ]
    report = build_digest_report(DigestSummary(day=D2), open_items=items)
    assert "Waiting for a person: 1" in report
    assert "26847: result on the placeholder date \\(since 3 Dec\\)" in report


def test_the_digest_caps_a_long_list():
    items = [
        OpenItem(source="r", game_key=str(i), need="x", first_seen=D1, last_seen=D2)
        for i in range(13)
    ]
    report = build_digest_report(DigestSummary(day=D2), open_items=items)
    assert "3 more in open\\-items\\.json" in report
