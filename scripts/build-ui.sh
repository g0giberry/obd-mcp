#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UI_DIR="$REPO_ROOT/ui"

if ! command -v npm >/dev/null 2>&1; then
  echo "Error: npm is required to build the MCP App UI bundle." >&2
  exit 1
fi

if [[ ! -d "$UI_DIR/node_modules" ]]; then
  npm --prefix "$UI_DIR" install --no-audit --no-fund
fi

npm --prefix "$UI_DIR" run typecheck
npm --prefix "$UI_DIR" run build
