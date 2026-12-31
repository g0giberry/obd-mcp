#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$REPO_ROOT/bin"

echo "Compiling macOS IOBluetooth RFCOMM bridge..."
swiftc -O \
  -framework IOBluetooth \
  -framework Foundation \
  "$REPO_ROOT/swift/rfcomm_bridge.swift" \
  -o "$REPO_ROOT/bin/rfcomm-bridge"

echo "Built $REPO_ROOT/bin/rfcomm-bridge"
