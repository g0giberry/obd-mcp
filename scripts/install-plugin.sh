#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLUGIN_DEST="${AGY_PLUGIN_DIR:-$HOME/.gemini/config/plugins/obd2-diagnostics}"
UV_BIN="$(command -v uv || echo "$HOME/.local/bin/uv")"

if [[ ! -x "$UV_BIN" ]]; then
  echo "Error: uv not found on PATH or at \$HOME/.local/bin/uv" >&2
  exit 1
fi

mkdir -p "$PLUGIN_DEST/skills/obd2-diagnostics" "$PLUGIN_DEST/rules"
cp "$REPO_ROOT/plugin/plugin.json" "$PLUGIN_DEST/plugin.json"
cp "$REPO_ROOT/plugin/README.md" "$PLUGIN_DEST/README.md"
cp "$REPO_ROOT/plugin/skills/obd2-diagnostics/SKILL.md" "$PLUGIN_DEST/skills/obd2-diagnostics/SKILL.md"
cp "$REPO_ROOT/plugin/rules/AGENTS.md" "$PLUGIN_DEST/rules/AGENTS.md"

cat > "$PLUGIN_DEST/mcp_config.json" <<EOF
{
  "mcpServers": {
    "obd2": {
      "command": "$UV_BIN",
      "args": [
        "run",
        "--directory",
        "$REPO_ROOT",
        "python",
        "-m",
        "obd2_mcp.server"
      ]
    }
  }
}
EOF

echo "Installed obd2-diagnostics plugin to $PLUGIN_DEST"
echo "MCP server points to $REPO_ROOT (using $UV_BIN)"
