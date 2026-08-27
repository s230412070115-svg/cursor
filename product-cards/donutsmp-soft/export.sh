#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
OUT="$ROOT/export"
mkdir -p "$OUT"

export_card() {
  local name="$1" width="$2" height="$3" html="$4"
  local ud
  ud="$(mktemp -d /tmp/donutsmp-card-XXXX)"
  timeout 16 google-chrome --headless=new --disable-gpu --hide-scrollbars \
    --no-first-run --no-default-browser-check --user-data-dir="$ud" \
    --force-device-scale-factor=1 --window-size="${width},${height}" \
    --screenshot="$OUT/$name" --virtual-time-budget=3000 "file://$ROOT/$html" \
    >/tmp/donutsmp-chrome.log 2>&1 || true
  rm -rf "$ud"
  echo "wrote $OUT/$name"
}

export_card "donutsmp-money-square.png" 1080 1080 "export-square.html"
export_card "donutsmp-money-wide.png" 1280 720 "export-wide.html"

for n in 35 50 70 100 130; do
  export_card "donutsmp-${n}m.png" 1080 1080 "export-${n}m.html"
done
