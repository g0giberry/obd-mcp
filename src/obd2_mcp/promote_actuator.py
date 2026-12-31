"""Out-of-band human CLI to promote a live-verified actuator candidate to status='verified'.

Usage:
    uv run obd2-promote-actuator <profile_id> <actuator_id> --audit-id <id>

This command is intentionally NOT exposed as an MCP tool so automated LLM/onboarding
workflows can never promote actuators to 'verified'.
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
from typing import Any

from .bidirectional_cli import is_bidirectional_enabled
from .profiles import ProfileRegistry, validate_actuator_static
from .storage import DiagnosticStore


def promote_actuator(
    profile_id: str,
    actuator_id: str,
    audit_id: int,
    *,
    db_path: str | Path | None = None,
    profiles_dir: str | Path | None = None,
    user_profiles_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Verify an SQLite Stage 3 verification receipt and promote a vehicle profile actuator."""
    store = DiagnosticStore(db_path=db_path)
    audit = store.get_actuator_audit(audit_id)
    if audit is None:
        raise ValueError(f"Audit receipt id={audit_id} not found in {store.path}")
    if audit.get("mode") != "verify_3" or audit.get("outcome") != "ok":
        raise ValueError(
            f"Audit receipt id={audit_id} is not a passing Stage 3 verification receipt "
            f"(mode={audit.get('mode')!r}, outcome={audit.get('outcome')!r})"
        )
    if audit["actuator_id"] != actuator_id:
        raise ValueError(
            f"Audit receipt id={audit_id} is for actuator {audit['actuator_id']!r}, not {actuator_id!r}"
        )
    if audit.get("profile_id") and audit["profile_id"] != profile_id:
        raise ValueError(
            f"Audit receipt id={audit_id} is for profile {audit['profile_id']!r}, not {profile_id!r}"
        )
    rel = audit.get("release_status") or {}
    rel_ok = str(rel.get("release_cmd", "")).startswith("ok")
    def_ok = str(rel.get("default_session_cmd", "")).startswith("ok")
    if not (rel_ok and def_ok):
        raise ValueError(
            f"Audit receipt id={audit_id} did not confirm clean release: {rel}"
        )
    cal_id = str(audit.get("cal_id") or "").strip().upper()
    if not cal_id:
        raise ValueError(
            f"Audit receipt id={audit_id} has no recorded cal_id; refusing to promote without exact calibration pinning."
        )

    registry = ProfileRegistry(
        profiles_dir=profiles_dir,
        user_profiles_dir=user_profiles_dir,
    )
    source_str = registry._sources.get(profile_id)
    if not source_str:
        raise ValueError(f"Profile {profile_id!r} not found in loaded profile directories.")
    source_path = Path(source_str)
    raw = json.loads(source_path.read_text(encoding="utf-8"))
    kind = str(raw.get("kind") or "vehicle")
    if kind != "vehicle":
        raise ValueError(
            f"Refusing to promote actuator on profile {profile_id!r} with kind={kind!r}. "
            "Promotion is permitted strictly on kind='vehicle' profiles (never make or trait packs)."
        )

    actuators = raw.setdefault("actuators", [])
    target = next((a for a in actuators if a.get("id") == actuator_id), None)
    if target is None:
        # Check if inherited from make/trait pack and copy into vehicle JSON before promoting
        resolved = registry.get_profile(profile_id)
        inherited = next(
            (a for a in ((resolved or {}).get("actuators") or []) if a.get("id") == actuator_id),
            None,
        )
        if inherited is None:
            raise ValueError(
                f"Actuator {actuator_id!r} is not defined directly in {source_path} or its parent chain."
            )
        target = copy.deepcopy(inherited)
        actuators.append(target)

    resolved_ecus = (registry.get_profile(profile_id) or {}).get("ecus") or raw.get("ecus") or None
    validate_actuator_static(target, ecus=resolved_ecus)

    target["status"] = "verified"
    existing_cals = [
        str(c).strip().upper()
        for c in (target.get("verified_cal_ids") or [])
        if str(c).strip()
    ]
    if cal_id not in existing_cals:
        existing_cals.append(cal_id)
    target["verified_cal_ids"] = existing_cals

    registry.validate_dict(raw)
    source_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    out: dict[str, Any] = {
        "promoted": True,
        "profile_id": profile_id,
        "actuator_id": actuator_id,
        "audit_id": audit_id,
        "verified_cal_ids": existing_cals,
        "path": str(source_path),
    }
    if not is_bidirectional_enabled():
        out["hint"] = (
            "Bidirectional actuation is currently disabled. Run "
            "'uv run obd2-bidirectional enable --for 30m' to execute verified actuators."
        )
    return out


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Promote a Stage 3 verified actuator candidate to status='verified' on a vehicle profile."
    )
    parser.add_argument("profile_id", help="Target vehicle profile ID (must be kind='vehicle').")
    parser.add_argument("actuator_id", help="Actuator ID within the vehicle profile.")
    parser.add_argument("--audit-id", type=int, required=True, help="SQLite actuator_audit ID proving Stage 3 live verification.")
    parser.add_argument("--db-path", default=None, help="Optional override path to history.db.")
    parser.add_argument("--profiles-dir", default=None, help="Optional override path to repo profiles dir.")
    args = parser.parse_args(argv)

    res = promote_actuator(
        profile_id=args.profile_id,
        actuator_id=args.actuator_id,
        audit_id=args.audit_id,
        db_path=args.db_path,
        profiles_dir=args.profiles_dir,
    )
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
