"""Run summary report builder for Telegram notifications."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from telegram_notify import escape

# K3s CronJob schedule hours, in America/New_York — the zone every CronJob in
# k3s/agent now names (SB-1060). These were listed as UTC and compared against a
# UTC `now`, which put every "next run" in the report four hours out; the weekend
# list also described the `0 5,11,17,23` manifest that was committed and never
# applied. Base runs 4x daily, and the weekend adds an hourly window from 15:00
# Saturday to 20:00 Sunday.
_CRON_HOURS_WEEKDAY = [2, 8, 14, 20]
_CRON_HOURS_SATURDAY = sorted({*_CRON_HOURS_WEEKDAY, *range(15, 24)})
_CRON_HOURS_SUNDAY = sorted({*_CRON_HOURS_WEEKDAY, *range(0, 21)})

# Display timezone for reports
_DISPLAY_TZ = ZoneInfo("America/New_York")

# Telegram rejects a sendMessage over this length outright with a 400, so an
# over-long report is not a long report — it is no report at all (SB-1015).
_TELEGRAM_MAX_CHARS = 4096


def needs_attention(
    *,
    submission_errors: list[dict[str, str]],
    ingest_failures: list[dict[str, Any]] | None,
    mt_status: str,
) -> bool:
    """Whether a run's report is worth an alert (SB-1679, SB-2310).

    The report used to go out after every run — about fifty a week — and nearly
    all of them said "up to date". The few that needed someone looked the same,
    so the channel was ignored, alerts included. A run now speaks only when a
    person has something to do; "are the scores coming in" is the daily
    digest's job (src/orchestrator/digest.py).

    A match withheld because the feed has no score yet ("live score
    protected") is not one: it is the protection working, nobody can act on
    it, and the digest already lists matches played but unscored. It kept
    the report firing on 44 of 57 #sb-alerts messages in 4½ days of
    December 2026, 21 of them one Saturday (SB-2310).
    """
    return bool(submission_errors or ingest_failures or mt_status.startswith("failed:"))


def build_report(
    *,
    result_summary: str,
    actions: list[dict[str, Any]],
    matches_found: int,
    matches_submitted: int,
    scraped_matches: list[dict[str, Any]],
    submission_errors: list[dict[str, str]],
    ingest_failures: list[dict[str, Any]] | None = None,
    env: str,
    target: str | None,
    dry_run: bool,
    mt_status: str = "",
    scrape_plan: Any = None,
    now: datetime | None = None,
) -> str:
    """Build the MarkdownV2 alert for a run that needs a person.

    Only the problems, a one-line summary of the run, and when it runs next
    (SB-2310). The per-target lines ("Found 9 matches", "No matches found",
    hundreds a run once the midweek reconcile covers every bracket) are in the
    pod log: in the message they were most of the text, and the clamp, which
    cuts from the bottom, cut the problem that triggered it.

    Args:
        result_summary: Agent's summary string (not shown; kept for callers).
        actions: AgentAction dicts; counted, not listed.
        matches_found: Total matches found by scraper.
        matches_submitted: Total matches submitted to queue.
        scraped_matches: Raw match dicts (not listed; kept for callers).
        submission_errors: RabbitMQ publish failures.
        ingest_failures: Rows from missing-table's /api/admin/ingest-failures
            (SB-829): published, then rejected by missing-table.
        env: Environment name (local, prod).
        target: Target filter name or None.
        dry_run: Whether this was a dry run.
        mt_status: "ok", or "failed: ..." when MT status could not be read.
        scrape_plan: The RunPlan, for the one-line count.
        now: Override current time (for testing). Defaults to UTC now.

    Returns:
        MarkdownV2-formatted alert ready to send.
    """
    del result_summary, scraped_matches  # in the pod log, not the alert
    now = now or datetime.now(tz=UTC)
    lines: list[str] = []

    # --- Header ---
    lines.append("*Match Scraper: run needs attention*")
    local = now.astimezone(_DISPLAY_TZ)
    tz_abbr = local.strftime("%Z")  # EDT or EST
    header_parts = [escape(local.strftime(f"%Y-%m-%d %-I:%M %p {tz_abbr}"))]
    if target:
        header_parts.append(escape(target))
    if env != "prod":
        header_parts.append(escape(env))
    if dry_run:
        header_parts.append("DRY RUN")
    lines.append(f"_{' · '.join(header_parts)}_")
    lines.append("")

    # --- Problems first: they are why this was sent ---
    if mt_status.startswith("failed:"):
        lines.append(escape(f"⚠️ MT status could not be read ({mt_status[7:].strip()})"))
        lines.append(escape("  The run fell back to a full-season scrape."))
        lines.append("")

    if submission_errors:
        n = len(submission_errors)
        lines.append(f"*Publish errors \\({escape(str(n))}\\):*")
        for err in submission_errors[:_LIST_CAP]:
            match = escape(err.get("match", "unknown"))
            error = escape(err.get("error", "unknown"))
            lines.append(f"  • {match} — {error}")
        if n > _LIST_CAP:
            lines.append(escape(f"  … {n - _LIST_CAP} more in the pod log"))
        lines.append("")

    failures = ingest_failures or []
    rejected = sum(f.get("match_count", 0) for f in failures)
    if failures:
        lines.append(
            f"*Rejected by MT \\({escape(str(len(failures)))} names, "
            f"{escape(str(rejected))} matches\\):*"
        )
        for f in failures[:_LIST_CAP]:
            name = escape(str(f.get("raw_name", "unknown")))
            kind = escape(str(f.get("kind", "name")))
            count = escape(str(f.get("match_count", 0)))
            lines.append(f"  • {kind}: {name} ×{count}")
        if len(failures) > _LIST_CAP:
            lines.append(escape(f"  … {len(failures) - _LIST_CAP} more in the pod log"))
        # The fix is one command per line above, so say which one.
        lines.append(
            escape(
                '  Fix a team name: mt --env prod team alias add <team> --alias "<name>"'
            )
        )
        lines.append("")

    # --- The run, in one line ---
    plans = list(getattr(scrape_plan, "plans", []) or [])
    if plans:
        skipped = sum(1 for p in plans if p.action.value == "skip")
        scope = f"{len(plans) - skipped} targets scraped, {skipped} up to date"
    else:
        scraped = sum(1 for a in actions if a.get("action") != "skip")
        scope = f"{scraped} targets scraped"
    run_parts = [scope, f"{matches_found} found", f"{matches_submitted} submitted"]
    if rejected:
        # Next to "submitted" on purpose: submitted-but-rejected is the gap
        # the ingest check exists to close (SB-831).
        run_parts.append(f"{rejected} rejected by MT")
    lines.append(escape("Run: " + " · ".join(run_parts)))
    lines.append(escape("Detail: the match-scraper-agent pod log."))
    lines.append("")

    # --- Next Run ---
    next_run, delta = _next_scheduled_run(now)
    next_local = next_run.astimezone(_DISPLAY_TZ)
    next_tz = next_local.strftime("%Z")
    next_str = escape(next_local.strftime(f"%-I:%M %p {next_tz}"))
    delta_str = _format_delta(delta)
    footer = f"*Next run:* {next_str} \\(in {escape(delta_str)}\\)"

    return "\n".join(_clamp_to_telegram_limit(lines, footer))


# Rows listed per problem section; the rest is a count. A run that fails to
# publish fails for every match, and a list of 400 says no more than ten.
_LIST_CAP = 10


def _clamp_to_telegram_limit(body: list[str], footer: str) -> list[str]:
    """Drop trailing body lines until the message fits Telegram's limit.

    Whole lines, never a partial one: every bold marker and backslash escape
    in this report is balanced within its own line, and a cut inside one
    yields unparseable MarkdownV2 — which Telegram rejects with the same 400
    this function exists to avoid.

    The footer is kept whatever else goes. "When does it run next" is the one
    line a reader needs from a report that had to be trimmed.
    """
    if len("\n".join([*body, footer])) <= _TELEGRAM_MAX_CHARS:
        return [*body, footer]

    kept = list(body)
    dropped = 0
    while kept:
        kept.pop()
        dropped += 1
        marker = escape(f"… {dropped} line(s) dropped — full detail in the pod logs")
        if len("\n".join([*kept, marker, footer])) <= _TELEGRAM_MAX_CHARS:
            return [*kept, marker, footer]

    return [escape("… report too long to send — see the pod logs"), footer]


def _cron_hours_for(day: datetime) -> list[int]:
    """The CronJob hours that fire on this weekday, in scheduling-zone terms."""
    weekday = day.weekday()  # 0=Mon … 6=Sun
    if weekday == 5:
        return _CRON_HOURS_SATURDAY
    if weekday == 6:
        return _CRON_HOURS_SUNDAY
    return _CRON_HOURS_WEEKDAY


def _next_scheduled_run(now: datetime) -> tuple[datetime, timedelta]:
    """Compute the next scheduled run time from the cron schedule.

    Evaluated in _DISPLAY_TZ because that is the zone the CronJobs schedule in.
    Doing the arithmetic on a UTC `now` against hours that are really ET put the
    answer four hours out all the way through EDT, and would have drifted by a
    different amount after the November change (SB-1060).
    """
    local_now = now.astimezone(_DISPLAY_TZ)

    for hour in _cron_hours_for(local_now):
        candidate = local_now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if candidate > local_now:
            return candidate, candidate - local_now

    # Nothing left today — wrap to the first slot on the next day that has one.
    day = local_now
    for _ in range(7):
        day = day + timedelta(days=1)
        hours = _cron_hours_for(day)
        if hours:
            candidate = day.replace(hour=hours[0], minute=0, second=0, microsecond=0)
            return candidate, candidate - local_now

    # Unreachable while any day has a slot, but never return a wrong time.
    raise ValueError("no scheduled run found within seven days")


def _format_delta(delta: timedelta) -> str:
    """Format a timedelta as 'Xh Ym'."""
    total_minutes = int(delta.total_seconds() // 60)
    hours, minutes = divmod(total_minutes, 60)
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def build_release_report(
    *,
    season: str,
    newly_live: list[str],
    window_start: str,
    window_end: str,
    total_targets: int,
) -> str:
    """
    Build the MarkdownV2 message announcing a schedule release.

    Deliberately short and actionable: this fires once, possibly at 3am, and
    the only thing the reader needs is what dropped and what to do about it.
    """
    lines = [
        "🎉 *MLS Next schedule published*",
        "",
        f"Season: {escape(season)}",
        f"Window: {escape(window_start)} → {escape(window_end)}",
        "",
        f"*Live now* \\({len(newly_live)} of {total_targets} targets\\):",
    ]
    lines.extend(f"  • {escape(label)}" for label in newly_live)
    lines += [
        "",
        escape(
            "Next: verify a scrape before trusting it, then discover/enrich "
            "any division whose clubs are not yet in missing-table."
        ),
    ]
    return "\n".join(lines)


def build_failure_report(
    *,
    env: str,
    run_id: str,
    reason: str,
    detail: str = "",
    target: str | None = None,
    phase: str = "",
    now: datetime | None = None,
) -> str:
    """Build the MarkdownV2 message for a run that died before reporting.

    Sent from the failure paths in the CLI, which used to exit without saying
    anything at all. A successful run always reported, so silence meant either
    "quiet weekend, nothing to scrape" or "dead since yesterday" — and on a day
    when every target correctly SKIPs, the healthy signal is near-silence too.
    That ambiguity cost four consecutive runs on 2026-09-11/12 (SB-1062).

    Says plainly that nothing was scraped, because the previous behaviour let a
    reader assume the quiet meant there was nothing to do.
    """
    now = now or datetime.now(tz=UTC)
    next_run, delta = _next_scheduled_run(now)
    next_local = next_run.astimezone(_DISPLAY_TZ)
    next_str = next_local.strftime(f"%-I:%M %p {next_local.strftime('%Z')}")

    lines = [
        "🔴 *Run failed — nothing was scraped*",
        "",
        f"Environment: {escape(env)}",
    ]
    if target:
        lines.append(f"Target: {escape(target)}")
    if phase:
        lines.append(f"Failed at: {escape(phase)}")
    lines += [
        f"Run: `{escape(run_id)}`",
        "",
        f"*Reason:* {escape(reason)}",
    ]
    if detail:
        lines += ["", f"Detail: {escape(_clamp_detail(detail))}"]
    lines += [
        "",
        escape("No matches were scraped or published on this run."),
        "",
        f"*Next scheduled run:* {escape(next_str)} \\({escape(_format_delta(delta))}\\)",
    ]
    return "\n".join(lines)


def _clamp_detail(detail: str, limit: int = 400) -> str:
    """Keep an error string short enough that the message still sends.

    Telegram rejects an over-long sendMessage outright, and a failure report
    that fails to send is the bug this whole change exists to fix (SB-1015).
    """
    collapsed = " ".join(detail.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1] + "…"


def build_watchdog_report(
    *,
    env: str,
    last_run_at: str | None,
    age_hours: float | None,
    max_age_hours: float,
    reason: str,
    now: datetime | None = None,
) -> str:
    """Build the MarkdownV2 message for the run watchdog.

    The watchdog exists for the failures no in-process handler can report: a pod
    that never started (ImagePullBackOff, OOMKilled), a CronJob suspended or
    deleted, or a node that was asleep — this cluster is a Mac. In all of those
    the agent never runs, so nothing inside it can speak up (SB-1062).
    """
    now = now or datetime.now(tz=UTC)
    next_run, delta = _next_scheduled_run(now)
    next_local = next_run.astimezone(_DISPLAY_TZ)
    next_str = next_local.strftime(f"%-I:%M %p {next_local.strftime('%Z')}")

    lines = [
        "🔴 *No successful run in too long*",
        "",
        f"Environment: {escape(env)}",
        f"*Reason:* {escape(reason)}",
        "",
    ]
    if last_run_at and age_hours is not None:
        local = datetime.fromisoformat(last_run_at).astimezone(_DISPLAY_TZ)
        stamp = local.strftime(f"%a %-d %b %-I:%M %p {local.strftime('%Z')}")
        lines.append(f"Last successful run: {escape(stamp)}")
        lines.append(
            escape(
                f"That is {age_hours:.1f}h ago, against a {max_age_hours:.0f}h limit."
            )
        )
    else:
        lines.append(
            escape(
                f"No run journal found at all, against a {max_age_hours:.0f}h limit."
            )
        )
    lines += [
        "",
        escape(
            "The agent is not reporting failures either, so it most likely never "
            "started: a pod that could not start, a suspended CronJob, or a "
            "sleeping node."
        ),
        "",
        f"*Next scheduled run:* {escape(next_str)} \\({escape(_format_delta(delta))}\\)",
    ]
    return "\n".join(lines)


def build_release_failure_report(
    *,
    season: str,
    consecutive_failures: int,
    total_targets: int,
    sample_error: str,
) -> str:
    """
    Build the MarkdownV2 message for a sustained probe outage.

    Only sent once per streak. A single failed run is not news — the endpoint
    is someone else's server and blips are expected.
    """
    return "\n".join(
        [
            "⚠️ *Schedule watch failing*",
            "",
            f"Season: {escape(season)}",
            escape(
                f"All {total_targets} targets have failed {consecutive_failures} runs in a row."
            ),
            "",
            f"Latest error: {escape(sample_error)}",
            "",
            escape(
                "The watcher cannot tell whether the schedule has dropped while this persists."
            ),
        ]
    )


# What to do once the Fest schedule is out: k3s/fest/cronjob.yaml has the
# full procedure, and docs/guides/tournament-events.md the dry run.
_FEST_NEXT_STEPS = (
    "Next: find the event id behind the new link, set AGENT_EVENT_ID and "
    "AGENT_EVENT_TOURNAMENT_ID, dry-run scrape-event "
    "(docs/guides/tournament-events.md), then un-suspend the k3s/fest CronJobs. "
    "Fest starts 2 December."
)


def build_fest_release_text(released: list[tuple[str, str]]) -> str:
    """Plain-text Fest release announcement, for Slack and email.

    ``released`` is ``(page name, link)`` for each page that changed.
    """
    lines = ["MLS NEXT Fest schedule is published!", ""]
    lines += [f"- {name}: {link}" for name, link in released]
    lines += ["", _FEST_NEXT_STEPS]
    return "\n".join(lines)


def build_fest_release_report(released: list[tuple[str, str]]) -> str:
    """MarkdownV2 Fest release announcement for Telegram (SB-1774).

    The one message this watcher is meant to be loud about: it fires once,
    and Fest's own CronJobs cannot run until someone acts on it.
    """
    lines = ["🚨🚨🚨 *MLS NEXT Fest schedule is published* 🚨🚨🚨", ""]
    lines += [f"• {escape(name)}: {escape(link)}" for name, link in released]
    lines += ["", escape(_FEST_NEXT_STEPS)]
    return "\n".join(lines)


def build_fest_failure_report(
    *, consecutive_failures: int, total_pages: int, sample_error: str
) -> str:
    """MarkdownV2 message for a sustained Fest probe outage. Sent once per streak."""
    return "\n".join(
        [
            "⚠️ *Fest schedule watch failing*",
            "",
            escape(
                f"All {total_pages} Fest pages have failed {consecutive_failures} runs in a row."
            ),
            "",
            f"Latest error: {escape(_clamp_detail(sample_error))}",
            "",
            escape(
                "The watcher cannot tell whether the Fest schedule has dropped "
                "while this persists. Check the pages by hand."
            ),
        ]
    )


def build_completeness_report(
    *,
    env: str,
    found: dict[tuple[str, str, str], int],
    game_keys: list[str],
    repeats: list[str],
    still_missing: list[str],
    submitted: int,
    send_failed: list[str],
    no_bracket: list[str],
    placeholder: list[str],
    confirmed: bool = True,
    refused: str = "",
) -> str:
    """MarkdownV2 message for official results found missing from MT (SB-1786).

    ``found`` counts every missing result per (league, division, age group);
    ``game_keys`` are the sendable ones. A gap is normal news once — the
    backfill sends it — but ``repeats`` were sent on the previous run and are
    missing again, so sending did not land: those get the louder header.
    ``no_bracket`` and ``placeholder`` were never sent and need a person.
    """
    total = sum(found.values())
    if repeats:
        header = f"🔴 *{escape(f'{len(repeats)} official result(s) still not in MT after a backfill')}*"
    else:
        header = f"⚠️ *{escape(f'{total} official result(s) were not in MT')}*"
    lines = [header, "", f"Environment: {escape(env)}"]
    if refused:
        lines += ["", f"*Not sent:* {escape(refused)}"]
    else:
        lines.append(escape(f"Sent {submitted}, {len(send_failed)} failed."))
        if not confirmed:
            lines.append(escape("Could not re-read MT to confirm what was sent."))
        elif still_missing:
            lines.append(escape(f"Sent but still not in MT: {len(still_missing)}"))
        elif submitted:
            lines.append(escape("Everything sent is in MT now."))
    lines += ["", "*By bracket:*"]
    lines += [
        escape(f"  {league} {division} {age}: {n}")
        for (league, division, age), n in found.items()
    ]
    if repeats:
        lines += ["", "*Sent last run, missing again:*", escape(", ".join(repeats))]
    if send_failed:
        lines += ["", "*Send failed:*", escape(", ".join(send_failed))]
    if no_bracket:
        lines += ["", "*Not sendable, no bracket:*", escape(", ".join(no_bracket))]
    if placeholder:
        lines += [
            "",
            "*Needs a person, result on placeholder date:*",
            escape(", ".join(placeholder)),
        ]
    if game_keys:
        lines += ["", "*Game keys:*", escape(", ".join(game_keys))]
    footer = escape("Detail: the match-scraper-completeness job log.")
    return "\n".join(_clamp_to_telegram_limit(lines, footer))


def build_fixtures_report(
    *,
    env: str,
    found: dict[tuple[str, str, str], int],
    submitted: int,
    send_failed: list[str],
    still_missing: list[str],
    no_bracket: list[str],
    future_results: list[str],
    confirmed: bool = True,
    refused: str = "",
) -> str:
    """MarkdownV2 message for upcoming fixtures that were not in MT (SB-2304).

    Sent only when a person has something to do: a send failed, something
    sent did not land, the run refused, or a fixture had no bracket. Loading
    newly published fixtures is routine and stays in the job log.
    """
    total = sum(found.values())
    lines = [
        f"⚠️ *{escape(f'{total} upcoming fixture(s) were not in MT')}*",
        "",
        f"Environment: {escape(env)}",
    ]
    if refused:
        lines += ["", f"*Not sent:* {escape(refused)}"]
    else:
        lines.append(escape(f"Sent {submitted}, {len(send_failed)} failed."))
        if not confirmed:
            lines.append(escape("Could not re-read MT to confirm what was sent."))
        elif still_missing:
            lines.append(escape(f"Sent but still not in MT: {len(still_missing)}"))
    lines += ["", "*By bracket:*"]
    lines += [
        escape(f"  {league} {division} {age}: {n}")
        for (league, division, age), n in found.items()
    ]
    if send_failed:
        lines += ["", "*Send failed:*", escape(", ".join(send_failed))]
    if still_missing:
        lines += ["", "*Sent, not in MT:*", escape(", ".join(still_missing))]
    if no_bracket:
        lines += ["", "*Not sendable, no bracket:*", escape(", ".join(no_bracket))]
    if future_results:
        lines += [
            "",
            "*Feed marked played before the date, sent unscored:*",
            escape(", ".join(future_results)),
        ]
    footer = escape("Detail: the match-scraper-completeness job log.")
    return "\n".join(_clamp_to_telegram_limit(lines, footer))


def build_reconcile_report(
    *,
    env: str,
    totals: dict[str, dict[str, int]],
    sent: list[str],
    send_failed: list[str],
    report_only: dict[str, list[str]],
    overrides_person: list[str],
    mt_only: list[str],
    log_path: str = "",
    refused: str = "",
) -> str:
    """MarkdownV2 summary of a reconcile run (SB-1787).

    ``totals`` is per class: how many were sendable and how many only
    reported. ``report_only`` groups the report-only game keys by why;
    ``overrides_person`` are sent corrections that replace a person's score.
    """
    to_send = sum(t["send"] for t in totals.values())
    reported = sum(t["report"] for t in totals.values())
    header = escape(
        f"MT disagrees with the official feed: {to_send} to send, "
        f"{reported} report only"
    )
    lines = [f"🔁 *{header}*", "", f"Environment: {escape(env)}"]
    if refused:
        lines += ["", f"*Not sent:* {escape(refused)}"]
    else:
        lines.append(escape(f"Sent {len(sent)}, {len(send_failed)} failed."))
    lines += ["", "*By class:*"]
    lines += [
        escape(f"  {klass}: {t['send']} to send, {t['report']} report only")
        for klass, t in totals.items()
        if t["send"] or t["report"]
    ]
    if send_failed:
        lines += ["", "*Send failed:*", escape(", ".join(send_failed))]
    if overrides_person:
        # Nothing was sent on a refused run, so nothing overrode anyone.
        title = "Would override" if refused else "Overrides"
        title = escape(f"{title} a person's score:")
        lines += [
            "",
            f"*{title}*",
            escape(", ".join(overrides_person)),
        ]
    for reason, keys in report_only.items():
        lines += ["", f"*{escape(f'Report only, {reason}:')}*", escape(", ".join(keys))]
    if mt_only:
        lines += [
            "",
            f"*{escape('MT results the feed does not have (never deleted):')}*",
            escape(", ".join(mt_only)),
        ]
    if sent:
        lines += ["", "*Sent:*", escape(", ".join(sent))]
    footer = escape(
        f"Change log: {log_path}" if log_path else "Detail: the reconcile job log."
    )
    return "\n".join(_clamp_to_telegram_limit(lines, footer))
