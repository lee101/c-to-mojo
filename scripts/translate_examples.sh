#!/usr/bin/env bash
# Regenerate the committed Mojo translations of every example (examples/<lib>/mojo/).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
for d in examples/*/; do
  name="$(basename "$d")"
  rm -rf "$d/mojo"
  python3 -m c2mojo "$d" -o "$d/mojo" --pkg "$name" | head -1
  # translated output lives next to the C; keep its coverage report, drop nothing else
done
