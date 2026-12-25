---
name: investigate-alert
description: Investigate one match-scraper #sb-alerts alert by its ID (a-YYYYMMDD-HHMM-xxxx) — load its saved record, read the evidence read-only, and end with a diagnosis and one proposed action. Use when the user pastes "/investigate-alert <id>", an alert ID, or a #sb-alerts message from match-scraper and asks what happened or how to fix it.
argument-hint: <alert-id>
allowed-tools: Bash, Read, Grep, Glob
---

# Investigate a match-scraper alert

Every `#sb-alerts` message from match-scraper ends with
`Investigate: /investigate-alert a-YYYYMMDD-HHMM-xxxx` (SB-2313). The ID opens a
record saved on the cluster's `agent-state` PVC when the alert was sent: what
fired, the pod that sent it, the structured detail (game keys, names, errors),
and a **fingerprint** that names the problem, not the occurrence.

## Steps

1. **Load the brief** (a short-lived read-only pod; takes ~10 s):

   ```bash
   scripts/alert-record.sh brief <id>
   ```

   No ID, or the record is gone (kept 60 days)? `scripts/alert-record.sh list --days 14`,
   or work from the pasted message and the runbook for its subject.

2. **Read the runbook** below for the brief's `Kind`. Unknown kind: `generic`.

3. **Gather evidence, read-only.** The brief prints the pod log command; pods are
   kept for each CronJob's last 3 runs only, so read it first. Other read-only
   sources:

   ```bash
   # MT database, read-only session. Run from ~ ; never print the URL.
   psql "$SUPABASE_PG_URL" -X -q -c "set default_transaction_read_only=on" -c "<select ...>"
   # One match in MT, by official game key:
   #   select id, match_id, match_date, match_status, home_score, away_score
   #   from matches where match_id = '<key>';
   ```

   The official feed, for game keys (row plus every fixture between the same
   teams — a rescheduled copy, the reverse fixture, a re-keyed duplicate):

   ```bash
   .venv/bin/python scripts/feed_match.py 46959 26847
   ```

   `command kubectl` (not `kubectl`: the rtk wrapper drops `--context`), context
   `rancher-desktop`, namespace `match-scraper`.

4. **Seen before?** The brief lists earlier alerts with the same fingerprint. A
   repeat means the previous fix did not hold — say so, and look for why.

5. **Report**, in this shape:

   - **What happened** — one or two sentences, with the evidence (log line, row).
   - **Why** — the cause, or the best hypothesis and what would confirm it.
   - **Proposed action** — exactly one, as the exact command, marked *read-only*,
     *dry run*, or *writes prod*.
   - **Who decides** — *agent can do it* or *needs a person* (and the question).

6. **Act only within the rules.**
   - Writes to prod (MT data, `mt` admin commands, a backfill or reconcile with
     `--submit`) need a dry run first and the user's explicit yes, every time.
   - Never run `k3s/deploy.sh`. Never print a secret.
   - Code-shaped alerts file their own Linear ticket (SB-2314): the alert's
     `Ticket:` line and the record's `ticket` field name it. Work on that one.
   - Filing one by hand: the brief's `alert-fp-…` marker must be in the body.
     Search Linear for the marker first; if a ticket has it, comment there.
     Never file a second ticket for one marker.

## One-off in-cluster runs

Local `--env prod --submit` is refused; prod runs go through a Job built from a
CronJob, so it has the cluster's config and secrets:

```bash
command kubectl --context rancher-desktop -n match-scraper create job <name> \
  --from=cronjob/match-scraper-completeness --dry-run=client -o json > /tmp/job.json
# edit .spec.template.spec.containers[0].args to the one command you want, e.g.
#   uv run match-scraper-agent backfill --env prod --league Academy   (dry run: no --submit)
command kubectl --context rancher-desktop -n match-scraper apply -f /tmp/job.json
command kubectl --context rancher-desktop -n match-scraper logs -f job/<name>
command kubectl --context rancher-desktop -n match-scraper delete job <name>   # when done
```

## Runbooks

### `run-needs-attention` — a scrape run published badly or MT rejected names

Context: `submission_errors`, `ingest_failures`, `mt_status`.

- **Rejected by MT** (`ingest_failures`, kind `team`): the feed spelled a team
  MT does not know. Find the team: `mt --env prod team …` /
  `select id, name from teams where name ilike '%<word>%'` (check the league:
  Academy and Homegrown teams of one club are separate teams). Propose
  `mt --env prod team alias add <team id> --alias "<raw name>" [--league Academy]`
  (run from `~/gitrepos/missing-table/backend`; *writes prod*). Use `--league`
  when the bare name already belongs to the club's other team. The rejected
  matches land on the next run once the alias exists.
- **Publish errors**: RabbitMQ refused or dropped the publish. Check
  `messaging-rabbitmq-0` is Running and its restarts; the run log shows the
  error per match. Transient → the next run resends (*agent can do it*: nothing).
  Persistent → infra ticket.
- **MT status unreadable**: usually `/api/agent/match-summary` cold-start 500
  (the first call after an idle gap times out in PostgREST). One occurrence with
  a healthy next run → no action. Repeats → MT ticket.

### `run-failed` — a scrape run died

Context: `phase` (`targets`, `planning`, `pipeline`), `reason`, `detail`.
`planning` = MT did not answer (see cold 500 above). `targets` = the standings
feed declared no brackets (assist feed down or changed shape: compare with the
last good run's `targets.built` log line). `pipeline` = an exception: the
traceback is in the pod log → usually a code ticket.

### `results-missing` — official results not in MT (nightly completeness)

Context: `repeats`, `send_failed`, `still_missing`, `placeholder`, `no_bracket`.

- **placeholder**: the feed has a result on its postponement placeholder date.
  The real date is unknown, so **a person decides** (the user chose not to guess
  for 26847). Show the feed row and any MT row for the teams; ask for the date.
- **no_bracket**: the result's division/age group is not a target. Check
  whether the conference is new or renamed; usually a code/config change.
- **repeats / still_missing**: sent but did not land. Look at the worker log
  (`deploy/missing-table-celery-worker-prod`) for the game key: a team name it
  could not resolve (→ alias, as above), or a duplicate of a fixture MT already
  has under another game key (the worker matches on teams + date). The MT
  worker is a local image that does not deploy on merge.
- **send_failed**: publish failed; see Publish errors.

### `fixtures-missing` — upcoming fixtures not in MT

Same causes as `results-missing` for unlanded keys. Feed duplicates (same
fixture, two game keys) are expected and skipped (SB-2308); a new kind of
duplicate shows here as `still_missing`.

### `reconcile-disagree` — MT and the official feed disagree

Context: `new_items` (key → why it needs a person), `report_only`, `send_failed`.

- **MT score set by a person**: never overwritten automatically. Show both
  scores; a person picks.
- **MT counts it as played; the feed does not have it**: never deleted
  automatically. Check whether the feed dropped or re-keyed it (search the feed
  for the same teams and date); a person decides.
- `refused`: more corrections than `--max-changes`; check the change log for a
  systematic cause (a feed shape change) before raising the limit.

### `completeness-failed`, `fixtures-failed`, `reconcile-failed`

The job refused to start: `reason` says why (publish target mismatch, broker
unreachable, feed unreadable). Check the named dependency; rerun the CronJob's
step as a one-off job once it is healthy.

### `watchdog-stale` — no successful run for too long

The agent CronJob is not completing. `get cronjob match-scraper-agent` (suspended?),
`get jobs | grep agent` (failing? stuck?), the last pod's log.

### `digest-failed`

MT did not answer the digest's read. Same as MT status unreadable; the next
night's digest covers the gap.

### `generic`

Read the posted message and the pod log, identify which command sent it
(`subject` names it; `src/orchestrator/cli.py` has every `_send_alert` call),
and follow the steps above.
