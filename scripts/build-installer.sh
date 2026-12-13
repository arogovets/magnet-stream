#!/usr/bin/env bash
# Build the single-file Linux installer (dist/install.sh): install.sh with the app/ folder appended.
# Copy that one file anywhere (e.g. ~/Videos/MovieNight/install.sh) and run it with bash.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p dist
find app -name __pycache__ -prune -exec rm -rf {} +
tar --owner=0 --group=0 -czf dist/app.tgz app
{ cat install.sh; base64 -w 76 dist/app.tgz; } > dist/install.sh
rm dist/app.tgz
bash -n dist/install.sh
echo "dist/install.sh ($(du -h dist/install.sh | cut -f1))"
