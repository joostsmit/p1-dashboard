#!/bin/bash
# Eenmalig: koppelt de bestaande map ~/p1-dashboard op de Pi aan GitHub,
# zodat de knop "Bijwerken" in het dashboard werkt.
# config.json en p1_data.db blijven staan.
set -e
MAP="$HOME/p1-dashboard"
REPO="https://github.com/joostsmit/p1-dashboard.git"

command -v git >/dev/null || { echo "git installeren..."; sudo apt-get update -qq && sudo apt-get install -y -qq git; }
mkdir -p "$MAP"
cd "$MAP"
if [ ! -d .git ]; then
  git init -q
  git remote add origin "$REPO"
fi
git fetch -q origin main
git checkout -q -f -B main origin/main
git branch -q --set-upstream-to=origin/main main
bash installeer_pi.sh
