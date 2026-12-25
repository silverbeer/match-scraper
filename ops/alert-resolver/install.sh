#!/usr/bin/env bash
# Install (or reinstall) the alert resolver as a launchd agent (SB-2315).
#   ops/alert-resolver/install.sh            install and start
#   ops/alert-resolver/install.sh --remove   stop and uninstall
set -euo pipefail
label=io.silverbeer.alert-resolver
dest="$HOME/Library/LaunchAgents/$label.plist"
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
if [[ "${1:-}" == "--remove" ]]; then
  rm -f "$dest"
  echo "removed $label"
  exit 0
fi
# The agent runs from its own clone (start.sh keeps it on origin/main).
clone="$HOME/.local/share/alert-resolver/match-scraper"
if [[ ! -d "$clone/.git" ]]; then
  mkdir -p "$(dirname "$clone")"
  git clone --quiet https://github.com/silverbeer/match-scraper.git "$clone"
fi
git -C "$clone" fetch --quiet origin main
git -C "$clone" checkout --quiet main
git -C "$clone" merge --quiet --ff-only origin/main
mkdir -p "$HOME/Library/Logs/alert-resolver"
sed "s|__HOME__|$HOME|g" "$(dirname "$0")/$label.plist" > "$dest"
launchctl bootstrap "gui/$(id -u)" "$dest"
echo "installed $label; log: ~/Library/Logs/alert-resolver/resolver.log"
