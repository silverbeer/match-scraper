# K3s manifests

These deploy the scraper pipeline to **`rancher-desktop`, namespace `match-scraper`**, which is production for match data — it writes to prod Supabase. Moved here from match-scraper-agent in SB-570, when the two repos consolidated.

## What is deployed

| Manifest | Resource | Schedule |
|---|---|---|
| `agent/cronjob.yaml` | `match-scraper-agent` | `0 2,8,14,20 * * *` (America/New_York) |
| `agent/cronjob-weekend.yaml` | `match-scraper-agent-weekend-sat` | `0 15-19,21-23 * * 6` (America/New_York) |
| `agent/cronjob-weekend.yaml` | `match-scraper-agent-weekend-sun` | `0 0-1,3-7,9-13,15-19 * * 0` (America/New_York) |
| `release-watch/cronjob.yaml` | `schedule-release-watch` | `*/30 * * * *` |
| `match-scraper/cleanup-cronjob.yaml` | `cleanup-completed-jobs` | `0 2 * * *` |
| `score-canary/cronjob.yaml` | `score-canary` | `0 12 * * 1` |
| `watchdog/cronjob.yaml` | `match-scraper-watchdog` | `30 * * * *` (America/New_York) |
| `digest/cronjob.yaml` | `match-scraper-digest` | `30 23 * * *` (America/New_York) |
| `completeness/cronjob.yaml` | `match-scraper-completeness` | `40 22 * * *` (America/New_York) |
| `reconcile/cronjob.yaml` | `match-scraper-reconcile` | `0 5 * * 1` (America/New_York) |
| `fest/cronjob.yaml` | `fest-scores` | `15,45 8-22 2-13 12 *` (America/Phoenix) — **suspended** |
| `fest/cronjob.yaml` | `fest-sweep` | `0 3 1-15 12 *` (America/Phoenix) — **suspended** |
| `agent/configmap.yaml` | `match-scraper-agent-config` | — |

The canary answers a question fixture counts cannot: it probes the league, Flex
and Academy feeds for the weekend just gone and exits 10 if fixtures were played
and none came back scored. A feed that quietly stops carrying results looks
exactly like a quiet week otherwise.

The completeness backfill answers the question the planner cannot ask: which
completed official results have no MT row at all (SB-1786). It sends them,
confirms they landed, alerts Telegram, and leaves its count for the digest on
the agent-state PVC — which is why the digest now mounts it read-only. It
refuses to publish when the MT API and queue disagree, or when more than 200
results are missing. The same Job then loads upcoming fixtures that have no
MT row (SB-2304): the planner loads a bracket once, half a season at a time,
so a bracket set up in the fall had no spring fixtures until each one was
scored. Both steps cover Homegrown, Flex and Academy (Academy since SB-2307).

The weekly reconcile asks the next question: of the matches MT does have,
which disagree with the feed (SB-1787)? It sends the feed's fixture for a
wrong score, a home/away reversal, a result MT still has as scheduled, or a
new date, and only lists a locked score, a forfeit with a different score, a
result on the placeholder and a match MT counts as played that the feed does
not. Each submitting run writes a change log under
`/data/agent-state/reconcile/` and a Telegram summary. It refuses more than
100 corrections at once.

### MLS NEXT Fest

`fest/cronjob.yaml` scrapes a whole tournament event — every age group — and
sends it to missing-table as tournament matches (SB-1746): `fest-scores` twice
an hour during play for yesterday through tomorrow, `fest-sweep` nightly for
the whole event. Both exit 10 for "ran, with findings"; only the sweep sends
that to Telegram. An outage — nothing fetched, broker unreachable, nothing
published — exits 1 and fails the Job.

**One source per event.** Never change `AGENT_EVENT_SOURCE` after the first
`--submit`: the two sources give a match different ids, so switching files the
whole tournament a second time.

**Both ship with `suspend: true` and stay that way until the event.** They
publish nothing unless the manifest has been applied, `AGENT_EVENT_ID` and
`AGENT_EVENT_TOURNAMENT_ID` are set in `agent/configmap.yaml` (blank today —
`scrape-event --submit` exits 1 without them), and the CronJob has been
un-suspended:

```bash
kubectl -n match-scraper patch cronjob fest-scores -p '{"spec":{"suspend":false}}'
kubectl -n match-scraper patch cronjob fest-sweep  -p '{"spec":{"suspend":false}}'
```

Suspend them again afterwards. The full checklist is in
[docs/guides/tournament-events.md](../docs/guides/tournament-events.md).

### The weekend cadence

The base CronJob runs four times a day. On top of it, `agent/cronjob-weekend.yaml`
adds an hourly run from **15:00 Saturday to 20:00 Sunday, America/New_York**
(SB-1056). The window crosses midnight, so it is two CronJobs — one cron
expression cannot express it.

Thirty slots in that window: 25 from the weekend CronJobs, 5 already covered by
the base CronJob at 20:00 Sat and 02:00/08:00/14:00/20:00 Sun. Those hours are
excluded from the weekend schedules on purpose, because `concurrencyPolicy:
Forbid` does not span CronJobs and two agents scraping the same targets at the
same moment would double-publish to the `matches-fanout` exchange.

### Every schedule here is America/New_York

Including the base CronJob, whose comment claimed UTC for months and was wrong.
**A schedule with no `timeZone` is interpreted in the kube-controller-manager's
local zone**, and on rancher-desktop that is `America/New_York`. So
`0 2,8,14,20` had always fired at 02:00/08:00/14:00/20:00 ET — 06:00/12:00/
18:00/00:00 UTC — and the cluster bore that out: `score-canary` (`0 12 * * 1`,
no zone) fired Mondays at 16:00Z, while `cleanup-completed-jobs` (`0 2 * * *`,
`timeZone: UTC`) fired at 02:00Z exactly as written.

SB-1056 did the collision arithmetic in UTC and got five collisions and four
holes for it (SB-1060). The zone is now named on every CronJob rather than
inherited. Naming it changed no fire time — it stops the next reader repeating
the mistake, and it means both jobs cross into EST together in November with
the exclusions still aligned.

Frequency alone does not buy fresher scores: MT counts a match toward
`needs_score` only once its date is strictly before the server's UTC date, so
every target SKIPs until 20:00 ET. Until SB-1058 lands, the extra Saturday
afternoon runs find nothing to do.

Both scraper CronJobs run `ghcr.io/silverbeer/match-scraper:latest`, built by `.github/workflows/test-and-publish.yml` on every push to `main`, with `imagePullPolicy: Always`. **Merging to main is a deploy** on the next tick.

## How you hear about a failure

Three layers, because no single one can see every way this breaks (SB-1062).
Before them there was only the run report, which is sent on success, so silence
meant either "quiet weekend, nothing to scrape" or "dead since yesterday" — and
on a day when every target correctly SKIPs, healthy looks like silence too. Four
consecutive runs died unnoticed on 2026-09-11/12 because of it.

| Layer | Catches | Misses |
|---|---|---|
| The run itself | anything that happens while it is alive — MT down, Playwright crash, broker unreachable | anything that stops it existing |
| `match-scraper-watchdog` | a pod that never started, a suspended or deleted CronJob, a sleeping node | nothing, but it reports late by up to an hour |
| `score-canary` | a feed that has quietly stopped carrying results | anything MT-side; on 2026-09-12 the feed was fine and MT was broken |

The watchdog reads the run journal off the `agent-state` PVC. A successful run
writes it and a failed one does not, so its age measures "when did this last
work" rather than "when did a pod last exist". Hourly at :30, alerting past 8h —
the widest gap in the base schedule is 6h, so 8h clears one missed slot without
crying wolf.

All three exit 10 for "this is the finding", never non-zero for a crash. A
finding Kubernetes reads as a failed Job gets retried, and the signal disappears
into a restart loop.

## Where messages go

Slack, by kind (SB-2079, SB-2309). `AGENT_ALERT_CHANNEL=telegram` sends both
kinds to the one Telegram chat instead. Every send falls back to email when it
fails.

- **#sb-alerts** (`slack_alert_channel`): **alerts**, where a person must act.
- **#sb-notify** (`slack_notify_channel`, private: the sb-agent bot must be a
  member): **notifications**, which inform and ask nothing. A notification
  #sb-notify refuses is posted to #sb-alerts instead of being lost.

| Message | Kind | Sent when |
|---|---|---|
| Scores digest (`match-scraper-digest`) | notify | daily 23:30 ET: today's matches scored, matches played but still unscored, the completeness count, and every finding **waiting for a person** with the day it was first seen (SB-2312) |
| Activity summary | notify | after an agent run that changed MT: one total line ("MT updated: 14 new scores, 3 new fixtures, 2 moved") and one line per league with its conferences. The run reads MT for its dates before and after, waits up to `AGENT_ACTIVITY_SETTLE_SECONDS` (120) for the worker, and counts only the matches it scraped. A run that changed nothing sends nothing (SB-2311). `AGENT_ACTIVITY_SUMMARY=false` turns it off |
| Run report | alert | a run has a problem: names missing-table rejected, publish errors, MT status failed. A few lines: the problems, one line for the run, the next run; per-target detail stays in the pod log (SB-2310). A match withheld because the feed has no score yet is not a problem and sends nothing; the digest lists it. A rejected name is reported once a day (`AGENT_ALERT_STATE_PATH` on the PVC), not on every run |
| Run failed | alert | the agent crashed |
| Completeness: results not in MT (`match-scraper-completeness`) | alert, or notify | nightly 22:40 ET. **Alert** when a send failed, a sent result did not land, a gap repeats, the job refused, or a finding needs a person **for the first time** (result on the placeholder date, no bracket). Results sent that landed, with nothing else to do: **notify**. Known findings are not re-alerted; the digest lists them (SB-2312) |
| Completeness: fixtures not in MT | alert | same job: a fixture failed to send or did not land, a refusal, or no bracket |
| Reconcile (`match-scraper-reconcile`) | alert, or notify | Monday: MT disagrees with the feed. **Alert** on a failed send, a refusal, or a report-only finding seen for the first time. Corrections sent with nothing else to do: **notify**. Known findings are listed in the digest, not re-alerted (SB-2312) |
| Watchdog | alert | no successful run in 8h |
| Score canary | alert | Monday: games played and none scored, or a feed is missing |
| Release watch | alert | a new season's schedule is published |
| Fest schedule watch | alert | the MLS NEXT Fest schedule is published (SB-1774). The one alert sent **everywhere at once**: Telegram, Slack `#sb-alerts` with `@channel` (when `AGENT_SLACK_BOT_TOKEN` is set) and email (when `AGENT_RESEND_API_KEY` is set). Once, then the probe stops. A sustained outage of all three Fest pages alerts once |
| "Could not run" (backfill, fixtures, reconcile, digest) | alert | the job itself failed |
| Audit processor | alert | a match is in MT but no longer in the feed (manual review). Per-team audit findings are not sent. The audit CronJobs are not deployed |

Findings that wait for a person are kept in `/data/agent-state/open-items.json`
(`AGENT_OPEN_ITEMS_PATH`): each alerts once, the run it first appears, and drops
off when the job no longer reports it. Only the scheduled full-scope runs of
backfill and reconcile write it.

A quiet run sends nothing. Silence is safe to read as healthy because the
watchdog speaks when runs stop.

### Investigating an alert

Every alert (never a notification) is saved as a record in
`/data/agent-state/alerts/<id>.json` (`AGENT_ALERT_RECORDS_PATH`; off with
`AGENT_ALERT_RECORDS=false`) and ends with its ID (SB-2313):

```
Investigate: /investigate-alert a-20261224-0340-3f1c
```

Paste that line into a Claude Code session in this repo. The project skill
`.claude/skills/investigate-alert` reads the record with
`scripts/alert-record.sh brief <id>` (a short-lived, read-only pod with the PVC
mounted), follows the runbook for the alert's kind, and ends with a diagnosis
and one proposed action; prod writes still need a dry run and your yes.

A record holds the message, the pod that sent it (its log is the detail), the
structured context (game keys, names, errors) and a **fingerprint**: the alert
kind plus its sorted subject keys, no timestamps. The same problem on two
nights has two IDs and one fingerprint, and the brief says it was seen before.
Records are pruned after 60 days, and to 500 at most. A job without the PVC
(score canary, QoP) sends its alerts without an ID.

The alert resolver on the mac mini (`ops/alert-resolver/`, SB-2315) does this
by itself: it diagnoses each new alert in its Slack thread and proposes one
command; reply `approve`, `reject`, `ticket`, or anything else to steer it.

### Alerts that file a Linear ticket

A **code-shaped** alert also gets a Linear ticket, its body the investigation
brief, and the alert says which (SB-2314):

```
Ticket: SB-2401 (new ticket)
```

| Alert | Ticket when |
|---|---|
| Run failed in the pipeline (an exception) | the first time |
| Run failed in planning / targets (MT or the feed down) | twice in 24 h |
| Results sent two nights and still not in MT | the first time (already a repeat) |
| Publish errors | on two runs in 24 h |
| MT status unreadable | on three runs in 24 h (the cold-start 500 is routine) |
| Watchdog: no successful run | the first time |
| A job refused to run (backfill, fixtures, reconcile, digest, release watch) | twice in 7 days |

Never: rejected team names (an alias), results on the placeholder date,
reconcile disagreements. Those are a person's call and the digest lists them.

**One ticket per problem, never two.** The ticket fingerprint is hashed into a
marker, `alert-fp-<16 hex>`, in the ticket's description, and Linear is
searched for it (every state, archived too) before anything is filed:

* open → a comment, at most one a day;
* done within 30 days → reopened to Todo with "came back after the fix";
* done longer ago → a comment; canceled or duplicate → nothing, a person decided;
* not found → filed (label `alert`, assigned, estimate 2, Todo).

If Linear cannot be searched, nothing is filed: the next alert tries again.
`/data/agent-state/alert-tickets.json` remembers what this cluster filed, only
to cover the seconds Linear's search lags a create; Linear wins. Needs
`AGENT_LINEAR_API_KEY` in `match-scraper-agent-secret`; off with
`AGENT_ALERT_TICKETS=false`.

## What is NOT deployed, deliberately

| Manifest | Why |
|---|---|
| `qop-rankings/cronjob.yaml` | SB-544 — MLS Next reset standings for 2026-2027, so it would produce nothing, silently |
| `audit/*.yaml` | run by hand when auditing, not on a schedule |

`backfill/` jobs from the agent repo were one-shot and were not carried over; they are in that repo's history.

## Applying

Apply individual manifests. There is no deploy-everything script, on purpose — the agent repo had one and it was a standing hazard, because it also stood up a second RabbitMQ that nothing consumes from.

```bash
kubectl apply -f k3s/agent/configmap.yaml
kubectl apply -f k3s/agent/cronjob.yaml
kubectl apply -f k3s/agent/cronjob-weekend.yaml
kubectl apply -f k3s/release-watch/cronjob.yaml
kubectl apply -f k3s/watchdog/cronjob.yaml
kubectl apply -f k3s/digest/cronjob.yaml
```

Check a change before applying it — `kubectl diff` is the difference between a config edit and an outage:

```bash
kubectl diff -f k3s/agent/configmap.yaml
```

## State

Both CronJobs mount the `agent-state` PVC at `/data/agent-state`:

* `journal.json` — the previous run's per-target results. Feeds the modifier rules; without it a failed target is never retried (SB-555).
* `release-watch.json` — which targets have already been announced. Without it the watcher re-announces every 30 minutes (SB-554).
* `open-items.json` — findings waiting for a person, alerted once (SB-2312).
* `alerts/` — one record per alert, for `/investigate-alert` (SB-2313).
* `alert-tickets.json` — which Linear ticket this cluster filed per problem (SB-2314); a cache, Linear is the authority.

Setting `AGENT_JOURNAL_S3_BUCKET` switches both to S3 instead. The cluster has no AWS credentials, so the PVC is the live path.

## Academy conferences

Academy Division is opt-in, one conference at a time, via `AGENT_ACADEMY_CONFERENCES` in `agent/configmap.yaml` (comma-separated, e.g. `New England,Mountain`). `AGENT_ACADEMY_TARGETS=true` takes every conference at once.

All 20 conferences are listed as of 2026-12-21 (SB-1654). New England went first (2026-11-13); the other 19 followed once every club in the feed resolved to an Academy team in MT. The list is explicit on purpose: a conference MLS NEXT adds later stays unscraped until its clubs are checked.

Before adding a conference, check that missing-table files its clubs on **Academy** team rows. Most clubs' Homegrown team carries the bare club name the Academy feed sends, so without an Academy-scoped alias the fixtures land on the Homegrown team (SB-1652). SB-1654 lists the clubs that need one, conference by conference.

## The other directories

`rabbitmq/` and `workers/` predate the agent and describe a broker (`rabbitmq-0`) that the Celery workers do **not** consume from — they use `messaging-rabbitmq`, from the messaging-platform Helm release. Treat them as historical until someone verifies otherwise.
