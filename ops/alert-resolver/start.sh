#!/bin/zsh
# launchd entry point for the alert resolver (SB-2315).
#
# zsh, so ~/.zshenv exports the 1Password service-account token `op` needs.
# Runs from its own clone, fast-forwarded to origin/main on every start, so
# switching branches in ~/gitrepos/match-scraper never changes what runs.
set -euo pipefail

clone="${RESOLVER_CLONE:-$HOME/.local/share/alert-resolver/match-scraper}"
if [[ ! -d "$clone/.git" ]]; then
  mkdir -p "${clone:h}"
  git clone --quiet https://github.com/silverbeer/match-scraper.git "$clone"
fi
cd "$clone"
git fetch --quiet origin main && git checkout --quiet main && git merge --quiet --ff-only origin/main
uv sync --quiet --frozen

exec op run --env-file ops/alert-resolver/env.op -- .venv/bin/alert-resolver run
