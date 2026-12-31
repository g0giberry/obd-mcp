"""Out-of-band host CLI to enable/disable guarded bidirectional actuation (hot-reloaded).

Usage:
    uv run obd2-bidirectional enable [--for 30m]
    uv run obd2-bidirectional disable
    uv run obd2-bidirectional status

Writes ~/.config/obd2-mcp/safety.json (overridable via OBD2_SAFETY_CONFIG_PATH).
Never exposed as an MCP tool.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from .pii_guard import env_flag_enabled

DEFAULT_SAFETY_CONFIG_PATH = Path.home() / ".config" / "obd2-mcp" / "safety.json"
_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)


def resolve_safety_config_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    env_path = os.environ.get("OBD2_SAFETY_CONFIG_PATH")
    if env_path:
        return Path(env_path)
    return DEFAULT_SAFETY_CONFIG_PATH


def parse_duration_seconds(spec: str) -> float:
    m = _DURATION_RE.match(spec)
    if not m:
        raise ValueError(f"Invalid duration {spec!r}. Use e.g. '30m', '2h', '300s', or '1d'.")
    val = float(m.group(1))
    unit = (m.group(2) or "s").lower()
    mult = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unit]
    secs = val * mult
    if secs <= 0:
        raise ValueError("Duration must be positive.")
    return secs


def read_safety_status(path: str | Path | None = None) -> dict[str, Any]:
    """Check both OBD2_ALLOW_BIDIRECTIONAL env var and hot-reloaded safety.json."""
    env_enabled = env_flag_enabled("OBD2_ALLOW_BIDIRECTIONAL", default=False)
    cfg_path = resolve_safety_config_path(path)
    file_enabled = False
    expires_at: float | None = None
    expired = False

    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            allow = bool(data.get("allow_bidirectional", False))
            raw_exp = data.get("expires_at")
            if raw_exp is not None:
                expires_at = float(raw_exp)
                if time.time() >= expires_at:
                    expired = True
                    allow = False
            file_enabled = allow
        except Exception:
            file_enabled = False

    enabled = env_enabled or file_enabled
    source = (
        "env"
        if env_enabled
        else ("safety_json" if file_enabled else None)
    )
    return {
        "enabled": enabled,
        "source": source,
        "env_allow_bidirectional": env_enabled,
        "file_allow_bidirectional": file_enabled,
        "config_path": str(cfg_path),
        "expires_at": expires_at,
        "expired": expired,
    }


def is_bidirectional_enabled(path: str | Path | None = None) -> bool:
    return bool(read_safety_status(path)["enabled"])


def set_bidirectional_enabled(
    enabled: bool,
    *,
    duration: str | None = None,
    path: str | Path | None = None,
) -> dict[str, Any]:
    cfg_path = resolve_safety_config_path(path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    expires_at: float | None = None
    if enabled and duration:
        expires_at = round(time.time() + parse_duration_seconds(duration), 3)
    payload = {
        "allow_bidirectional": bool(enabled),
        "expires_at": expires_at,
        "updated_at": round(time.time(), 3),
    }
    cfg_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return read_safety_status(cfg_path)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Manage host-side opt-in for guarded v0.3 bidirectional actuation."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_en = sub.add_parser("enable", help="Enable bidirectional actuation in safety.json.")
    p_en.add_argument("--for", dest="duration", default=None, help="Optional TTL (e.g. 30m, 2h, 300s).")
    p_en.add_argument("--config", default=None, help="Optional override path to safety.json.")

    p_dis = sub.add_parser("disable", help="Disable bidirectional actuation in safety.json.")
    p_dis.add_argument("--config", default=None, help="Optional override path to safety.json.")

    p_st = sub.add_parser("status", help="Show current bidirectional opt-in status.")
    p_st.add_argument("--config", default=None, help="Optional override path to safety.json.")

    args = parser.parse_args(argv)
    if args.command == "enable":
        res = set_bidirectional_enabled(True, duration=args.duration, path=args.config)
    elif args.command == "disable":
        res = set_bidirectional_enabled(False, path=args.config)
    else:
        res = read_safety_status(args.config)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
