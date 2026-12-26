# Alert resolver (SB-2315)

Phase 3 of alert automation. A launchd agent on the mac mini watches Slack
`#sb-alerts`. Every match-scraper alert carries `/investigate-alert <id>`
(SB-2313); for each new one the resolver:

1. posts "🔎 Investigating…" in the alert's thread;
2. runs a **read-only** headless Claude Code diagnosis (the
   `investigate-alert` skill, the alert's brief, a tool allowlist: repo
   reads, `scripts/alert-record.sh`, `scripts/feed_match.py`,
   `kubectl get|describe|logs` in `match-scraper`);
3. posts what happened, why, and **one** proposed command.

Then it reads the thread. Only `RESOLVER_USERS` count (default: silverbeer.io,
`U0CDSGDBKGW`):

| Reply | What happens |
|---|---|
| `approve` / `go` / `yes` | runs the proposed command, **only** if it is on the allowlist, and posts exit code and output |
| `reject` / `no` / `stop` | closes the thread |
| `ticket` | files the alert's Linear ticket, never a duplicate (SB-2314) |
| anything else | steering: the diagnosis runs again with your reply |

Each reply it acts on gets a 👀 reaction first, so you can see it was heard
before the answer lands (SB-2320).

## What an approval can run

`src/resolver/actions.py`, parsed into an argv and run without a shell:

* re-run a match-scraper CronJob: `kubectl --context rancher-desktop -n match-scraper create job <name> --from=cronjob/match-scraper-…`
* add a team alias: `mt --env prod team alias add <team> --alias "<name>" [--league Homegrown|Academy|Flex]`

Anything else, however it is phrased, is answered "run it yourself".

## Why polling, not Socket Mode or buttons

The sb-agent Slack app's Socket Mode connection belongs to `sb-support`
(k3s, namespace `sb-agents`). Slack spreads an app's events across all its
connections, so a second listener would take half of sb-support's messages,
and button clicks would arrive at sb-support. Polling
`conversations.history` / `conversations.replies` once a minute with the bot
token (`channels:history`, `chat:write`) needs neither. Replies are typed, not
clicked.

## Why `--setting-sources ""`

The user's Claude Code settings allow `Bash` wholesale. Loaded into the
headless run, they override the allowlist: on 2026-12-25 a `touch` outside
the list succeeded. With no setting sources the allowlist is the whole
permission set, and anything else is denied (`--permission-mode dontAsk`).

## Install

```bash
ops/alert-resolver/install.sh            # clone, install, start
ops/alert-resolver/install.sh --remove   # stop and uninstall
tail -f ~/Library/Logs/alert-resolver/resolver.log
```

It runs from its own clone, `~/.local/share/alert-resolver/match-scraper`,
fast-forwarded to `origin/main` on every start: branch switches in
`~/gitrepos/match-scraper` never change what runs. To pick up a merge:
`launchctl kickstart -k gui/$(id -u)/io.silverbeer.alert-resolver`.

Secrets come from 1Password at start (`env.op`: references only):
`SLACK_BOT_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`, `LINEAR_API_KEY`. State
(cursor, threads, ticket ledger) is in `~/.local/state/alert-resolver/`. The
first poll after a fresh state only sets the cursor: old alerts are not
diagnosed in a burst.

A diagnosis costs about $0.10–0.30 (Sonnet, capped at $1 a run).

Try one without Slack:

```bash
CLAUDE_CODE_OAUTH_TOKEN=$(op read op://agents/cycle-runner-claude/token) \
  .venv/bin/alert-resolver diagnose a-20261224-1916-e75c
```
