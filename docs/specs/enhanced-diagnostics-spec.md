# Enhanced Read-Only Diagnostics & Onboarding Specification (v0.2 — Shipped)

This specification defines the v0.2 enhanced read-only diagnostic stack, ECU header targeting, standardized vehicle onboarding workflow, capability-aware watch mode, and OBDb signalset importer.

## Goals
1. Query OEM-specific enhanced DTCs and read-only Mode `21`/`22`/SSM-over-CAN PIDs safely without enabling write services.
2. Support both **11-bit** and **29-bit** CAN addressing through a single reusable context manager.
3. Let any plugin user say *"add the connected vehicle profile"* in plain language to produce a validated, layered profile that hot-reloads immediately.
4. Degrade gracefully when a profile's preset requests PIDs a specific vehicle does not support.

![obd2-mcp Connection, Rolling Watch, and Onboarding Workflows](../diagrams/diagnostic-and-watch-workflow.drawio.svg)

## ECU Targeting (`OBDClient._target_ecu`)
- Acquires `OBDClient._io_lock` for the duration of the command sequence (never sleeps inside `_io_lock`).
- **11-bit CAN (`7E0` / `7E8`):** Sends `ATSH <tx_header>`. Restores `ATSH 7DF` (or profile `quirks.broadcast_header`) in `finally`.
- **29-bit CAN (`18DA10F1` / `18DAF110`):** Sends `ATCP <tx[:2]>` and `ATSH <tx[2:]>`. Restores `ATCP` + `ATSH` (defaulting to `18DB33F1`) in `finally`.
- **Optional RX filter:** Sends `ATCRA <rx_header>` when `requires_rx_filter=True` and clears it with `ATCRA` in `finally`.
- **TX derivation helper (`_default_tx_for_rx`):** Maps `7E8..7EF` → `7E0..7E7` and `18DAF1XX` → `18DAXXF1`.

## Enhanced DTCs (`obd_read_enhanced_dtcs`)
- Uses `ecus.*.enhanced_dtc_cmd` from the matched (or specified) profile.
- Every command is checked against `_WRITE_SERVICE_PREFIXES` before transmission.
- Decoders in `src/obd2_mcp/pids.py` (`decode_enhanced_dtcs`):
  - **UDS `19 02` (`0x59 0x02`):** Parses 4-byte `[b1, b2, ftb, status]` entries with `status_flags` (`test_failed`, `pending`, `confirmed`, `mil_requested`).
  - **KWP2000 `18 00 FF 00` (`0x58`):** Parses 3-byte `[b1, b2, status]` entries.
  - **NRC (`0x7F`):** Returns structured `{service, code}` without throwing.
- Enriches decoded DTCs with `describe_dtc_with_profile()` (`common_causes`, `diagnostic_steps`, `profile_source`).

## Enhanced PIDs (`obd_read_enhanced_pids`)
- Executes profile `enhanced_pids` entries for Mode `21`, Mode `22`, and SSM-over-CAN (`A8 00 <3-byte addr>` → `E8 <data>`).
- **Status gating:** Defaults to `"status": "verified"` only. Pass `include_experimental=True` during onboarding/probing to include `"experimental"`. Entries marked `"planned"` or with command `"TBD"` are always skipped.
- **Safety:** Every command passes `_is_write_command()` before transmission.
- **Decoding (`decode_enhanced_pid_value`):**
  - Verifies optional `response_prefix` and handles `0x7F` NRCs cleanly.
  - Supports **byte slicing** (`byte_offset`, `byte_length`, `endianness: "big" | "little"`) and **bit slicing** (`bit_offset`, `bit_length`, MSB-first within payload after prefix).
  - Supports `signed`, linear scaling (`raw * scale + offset`), and `enum_map` lookups.

## Capability Probing & Onboarding
### `obd_probe_vehicle_capabilities()` (strictly read-only)
1. Reads Mode 09 identity, supported Mode 01 PIDs, and Mode 06 supported MID bitmaps.
2. Detects vehicle capabilities: `o2_upstream_type` (`narrowband` | `wideband` | `mixed`), `bank_count`, `can_id_bits` (`11` | `29`), `broadcast_header`, `has_evap_vapor_pressure`, `has_maf`, `has_map`, `has_mode09_ecu_name`.
3. Probes discovered ECUs with curated read-only commands (`19 02 FF`, `18 00 FF 00`, `22 F1 90`, `21 00` plus profile `probe_commands`), recording `positive` / `nrc` / `no_data`.
4. Generates `recommended_watch_presets` filtered strictly to PIDs supported by the connected vehicle.

### `obd_save_vehicle_profile(profile, scope="user", filename=None)`
- Validates against `profiles/schema.json`.
- Verifies all `extends` / `traits` references exist and all `watch_presets` PIDs resolve.
- **Safety guard:** Rejects any `actuators` item with `"status": "verified"`.
- Sanitizes filename (no path traversal) and writes to `~/.config/obd2-mcp/profiles/` (`scope="user"`, default) or `profiles/<subdir>/` (`scope="repo"`).
- Immediately calls `ProfileRegistry.reload()` so the running MCP server matches the new profile without restart.

### `obd2-onboard-vehicle` Skill (`plugin/skills/obd2-onboard-vehicle/SKILL.md`)
- Triggered on plain-language onboarding requests (*"add this car"*, *"add the connected vehicle profile"*, *"onboard this vehicle"*).
- Follows the fixed 6-step read-only flow: probe → identify/match make & traits → optionally test experimental PIDs → assemble capability-matched presets & quirks → save & hot-reload → verify with `obd_vehicle_summary()`.

## Capability-Aware Rolling Watch (`start_watch`)
- When `_supported_pids` is populated, `start_watch()` checks requested PIDs against supported PIDs:
  - Substitutes wideband `AF_B1S1` (`0x24`) for `O2_B1S1` (`0x14`) (and `AF_B2S1` for `O2_B2S1`) when narrowband is unsupported and wideband is supported.
  - Drops remaining unsupported PIDs (as long as at least one valid PID remains) and reports `substituted_pids` and `skipped_unsupported_pids`.

## OBDb Signalset Importer (`obd2-import-obdb`)
- Implemented in `src/obd2_mcp/obdb_importer.py` and registered in `pyproject.toml`.
- Converts OBDb v3 `commands`/`signals` JSON into schema-valid `obd2-mcp` profiles:
  - Auto-detects 11-bit vs 29-bit headers and attaches matching `traits`.
  - Skips Mode `01` (already native) and blocks write services via `_is_write_command()`.
  - Maps `fmt` (`bix`, `len`, `mul`, `div`, `add`, `sign`, `unit`, `map`) into bit-level `enhanced_pids`.
  - Forces imported PIDs to `"status": "experimental"` or `"planned"` (never `"verified"`).
