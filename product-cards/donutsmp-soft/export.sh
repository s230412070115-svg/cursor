#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
OUT="$ROOT/export"
UD="$(mktemp -d /tmp/donutsmp-card-XXXX)"
mkdir -p "$OUT"

export_card() {
  local name="$1" width="$2" height="$3" html="$4"
  timeout 18 google-chrome --headless=new --disable-gpu --hide-scrollbars \
    --no-first-run --no-default-browser-check --user-data-dir="$UD" \
    --force-device-scale-factor=1 --window-size="${width},${height}" \
    --screenshot="$OUT/$name" --virtual-time-budget=3500 "file://$ROOT/$html" \
    >/tmp/donutsmp-chrome.log 2>&1 || true
  echo "wrote $OUT/$name"
}

export_card "donutsmp-money-square.png" 1080 1080 "export-square.html"
export_card "donutsmp-money-wide.png" 1280 720 "export-wide.html"
rm -rf "$UD"
