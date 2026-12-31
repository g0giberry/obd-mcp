"""CLI importer converting community OBDb v3 signalsets into validated obd2-mcp profiles."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from .elm327 import _is_disallowed_profile_command
from .profiles import ProfileRegistry

_NON_SLUG_RE = re.compile(r"[^a-z0-9_]+")
_NON_ID_RE = re.compile(r"[^a-z0-9.-]+")


def _slug_pid_id(raw_id: str) -> str:
    slug = _NON_SLUG_RE.sub("_", raw_id.strip().lower()).strip("_")
    return slug or "signal"


def _space_hex(hex_str: str) -> str:
    compact = hex_str.strip().upper().replace(" ", "")
    if len(compact) % 2 == 1:
        compact = "0" + compact
    return " ".join(compact[i : i + 2] for i in range(0, len(compact), 2))


def _format_cmd_and_prefix(cmd_obj: dict[str, Any]) -> tuple[str, str, str] | None:
    """Return (service_hex, full_cmd_hex, response_prefix_hex) or None if unsupported/blocked."""
    if not isinstance(cmd_obj, dict) or not cmd_obj:
        return None
    svc, arg = next(iter(cmd_obj.items()))
    svc_u = str(svc).strip().upper()
    if svc_u in ("01", "1"):
        # Standard Mode 01 is handled natively by obd2-mcp
        return None
    arg_s = str(arg).strip().upper().replace(" ", "")
    if len(svc_u) == 1:
        svc_u = "0" + svc_u
    try:
        svc_int = int(svc_u, 16)
        if arg_s:
            int(arg_s, 16)
    except ValueError:
        return None
    if len(arg_s) % 2 == 1:
        arg_s = "0" + arg_s
    full_cmd = _space_hex(svc_u + arg_s)
    if _is_disallowed_profile_command(full_cmd):
        return None
    resp_svc = f"{(svc_int + 0x40) & 0xFF:02X}"
    resp_prefix = _space_hex(resp_svc + arg_s)
    return svc_u, full_cmd, resp_prefix


def _ecu_key_for_header(hdr: str, seen_keys: dict[str, str]) -> str:
    h = hdr.strip().upper()
    if h in seen_keys:
        return seen_keys[h]
    if h in ("7E0", "18DA10F1"):
        key = "ecm"
    elif h in ("7DF", "18DB33F1"):
        key = "broadcast"
    elif h in ("7E1", "18DA18F1"):
        key = "tcm"
    else:
        key = f"ecu_{h.lower()}"
    seen_keys[h] = key
    return key


def import_obdb_signalset(
    signalset: dict[str, Any],
    *,
    profile_id: str,
    make: str,
    model: str | None = None,
    years: list[int] | dict[str, int] | None = None,
    kind: str = "vehicle",
    extends: str | None = None,
    vin_prefixes: list[str] | None = None,
    status: str = "experimental",
) -> dict[str, Any]:
    """Convert an OBDb v3 signalset JSON dict into a schema-valid obd2-mcp profile dict."""
    if status not in ("experimental", "planned"):
        raise ValueError("Imported OBDb PIDs must use status='experimental' or 'planned', never 'verified'.")
    if kind not in ("make", "vehicle"):
        raise ValueError(f"Unsupported profile kind {kind!r}; expected 'make' or 'vehicle'.")

    ecus: dict[str, dict[str, Any]] = {}
    enhanced_pids: list[dict[str, Any]] = []
    seen_hdr_keys: dict[str, str] = {}
    seen_pid_ids: set[str] = set()
    has_29bit = False
    has_mode22 = False
    has_mode21 = False

    for cmd_entry in signalset.get("commands") or []:
        if not isinstance(cmd_entry, dict):
            continue
        parsed_cmd = _format_cmd_and_prefix(cmd_entry.get("cmd") or {})
        if parsed_cmd is None:
            continue
        svc_u, full_cmd, resp_prefix = parsed_cmd

        hdr = str(cmd_entry.get("hdr") or "7DF").strip().upper()
        rax = str(cmd_entry.get("rax") or "").strip().upper()
        if not rax:
            if hdr == "7DF":
                rax = "7E8"
            elif len(hdr) == 3 and hdr.startswith("7"):
                try:
                    rax = f"{int(hdr, 16) + 8:03X}"
                except ValueError:
                    rax = "7E8"
            elif len(hdr) == 8 and hdr.startswith("18DA"):
                rax = f"18DAF1{hdr[4:6]}"
            else:
                rax = "7E8"

        if len(hdr) == 8 or len(rax) == 8:
            has_29bit = True
        if svc_u == "22":
            has_mode22 = True
        elif svc_u == "21":
            has_mode21 = True

        ecu_key = _ecu_key_for_header(hdr, seen_hdr_keys)
        if ecu_key not in ecus:
            ecu_cfg: dict[str, Any] = {
                "tx_header": hdr,
                "rx_header": rax,
                "protocol": (
                    "uds_29bit"
                    if (len(hdr) == 8 and svc_u == "22")
                    else ("uds_can" if svc_u == "22" else ("kwp2000_can" if svc_u == "21" else "iso15765_can"))
                ),
            }
            if svc_u == "22":
                ecu_cfg["enhanced_pid_dialect"] = "mode22"
            elif svc_u == "21":
                ecu_cfg["enhanced_pid_dialect"] = "mode21"
            ecus[ecu_key] = ecu_cfg

        for sig in cmd_entry.get("signals") or []:
            if not isinstance(sig, dict):
                continue
            raw_id = str(sig.get("id") or sig.get("name") or "")
            sig_id = _slug_pid_id(raw_id)
            if sig_id in seen_pid_ids:
                suffix = 2
                while f"{sig_id}_{suffix}" in seen_pid_ids:
                    suffix += 1
                sig_id = f"{sig_id}_{suffix}"
            seen_pid_ids.add(sig_id)

            fmt = sig.get("fmt") or {}
            bit_offset = int(fmt.get("bix", 0))
            bit_length = int(fmt.get("len", 8))
            bit_length = max(1, min(32, bit_length))

            mul = float(fmt.get("mul", 1.0))
            div = float(fmt.get("div", 1.0))
            scale = (mul / div) if div != 0 else 1.0
            add_offset = float(fmt.get("add", 0.0))

            pid_entry: dict[str, Any] = {
                "id": sig_id,
                "name": str(sig.get("name") or sig_id),
                "ecu": ecu_key,
                "command": full_cmd,
                "response_prefix": resp_prefix,
                "bit_offset": bit_offset,
                "bit_length": bit_length,
                "signed": bool(fmt.get("sign", False)),
                "scale": round(scale, 8),
                "offset": round(add_offset, 8),
                "status": status,
            }
            if fmt.get("unit"):
                pid_entry["unit"] = str(fmt["unit"])
            if isinstance(fmt.get("map"), dict):
                mapped: dict[str, str] = {}
                for k, v in fmt["map"].items():
                    if isinstance(v, dict):
                        mapped[str(k)] = str(v.get("value") or v.get("description") or v)
                    else:
                        mapped[str(k)] = str(v)
                pid_entry["enum_map"] = mapped
            if sig.get("path"):
                pid_entry["notes"] = f"OBDb path: {sig['path']}"

            enhanced_pids.append(pid_entry)

    traits: list[str] = ["trait-can-29bit" if has_29bit else "trait-can-11bit"]
    if has_mode22:
        traits.append("trait-uds-can")
    elif has_mode21:
        traits.append("trait-kwp2000-can")

    clean_id = _NON_ID_RE.sub("-", profile_id.strip().lower()).strip("-")
    profile: dict[str, Any] = {
        "$schema": "../schema.json",
        "id": clean_id,
        "schema_version": "1.0",
        "kind": kind,
        "make": make,
        "traits": traits,
        "notes": "Imported from community OBDb v3 signalset (unverified until confirmed on live hardware).",
    }
    if extends:
        profile["extends"] = extends
    if kind == "vehicle":
        if not model:
            raise ValueError("model is required when kind='vehicle'.")
        profile["model"] = model
        profile["years"] = years if years is not None else {"min": 2010, "max": 2025}
    elif model:
        profile["model"] = model

    if vin_prefixes:
        profile["match"] = {"vin_prefixes": [p.strip().upper() for p in vin_prefixes if p.strip()]}
    if ecus:
        profile["ecus"] = ecus
    if enhanced_pids:
        profile["enhanced_pids"] = enhanced_pids
    return profile


def _parse_years(raw: str | None) -> list[int] | dict[str, int] | None:
    if not raw:
        return None
    s = raw.strip()
    if "-" in s:
        a, b = s.split("-", 1)
        return {"min": int(a.strip()), "max": int(b.strip())}
    return [int(part.strip()) for part in s.split(",") if part.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="obd2-import-obdb",
        description="Convert an OBDb v3 signalset JSON file into a validated obd2-mcp profile.",
    )
    parser.add_argument("input", type=Path, help="Path to OBDb signalset JSON (e.g. default.json)")
    parser.add_argument("-o", "--output", type=Path, required=True, help="Output profile JSON path")
    parser.add_argument("--id", dest="profile_id", required=True, help="Profile ID (lowercase kebab-case)")
    parser.add_argument("--make", required=True, help="Vehicle make (e.g. Ford, Honda)")
    parser.add_argument("--model", help="Vehicle model (required for kind=vehicle)")
    parser.add_argument("--years", help="Model year(s), e.g. '2018-2022' or '2019,2020'")
    parser.add_argument("--kind", choices=("make", "vehicle"), default="vehicle")
    parser.add_argument("--extends", help="Optional parent make pack ID (e.g. make-ford)")
    parser.add_argument("--vin-prefix", action="append", dest="vin_prefixes", help="VIN prefix match (repeatable)")
    parser.add_argument("--status", choices=("experimental", "planned"), default="experimental")
    args = parser.parse_args(argv)

    with args.input.open("r", encoding="utf-8") as fh:
        signalset = json.load(fh)

    profile = import_obdb_signalset(
        signalset,
        profile_id=args.profile_id,
        make=args.make,
        model=args.model,
        years=_parse_years(args.years),
        kind=args.kind,
        extends=args.extends,
        vin_prefixes=args.vin_prefixes,
        status=args.status,
    )

    reg = ProfileRegistry()
    reg.validate_dict(profile)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")
    print(
        f"Wrote validated profile '{profile['id']}' "
        f"({len(profile.get('enhanced_pids', []))} enhanced PIDs) to {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
