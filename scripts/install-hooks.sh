#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
chmod +x "$REPO_ROOT/.githooks/pre-commit" "$REPO_ROOT/scripts/check-pii.py"
git -C "$REPO_ROOT" config core.hooksPath .githooks
echo "Enabled git hooks from .githooks/ (pre-commit VIN/MAC privacy guard active)."
