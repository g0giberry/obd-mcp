---
name: obd2-diagnostics
description: Diagnose vehicles over OBD-II using the obd2-diagnostics_obd2 MCP server (native macOS Bluetooth RFCOMM, serial, TCP bridge, or mock simulator). Use whenever the user asks to scan a car, read DTCs/freeze frames/Mode 06, record live sensor or O2 waveforms, watch for intermittent stalls, inspect vehicle profiles, or review saved diagnostic history.
---

# OBD-II Diagnostics Workflow

Use the `obd2-diagnostics_obd2` MCP tools for all vehicle diagnostic tasks.

## Quick Start (Plug & Go)
1. Call `obd_vehicle_summary(save_to_db=True)`. It auto-connects on macOS via native `IOBluetooth` RFCOMM (`macos_rfcomm`), reads adapter voltage/protocol, Mode 09 identity (VIN, Cal ID, CVN, ECU name), matches a declarative vehicle profile (`matched_profile`), reads I/M readiness, Mode 03/07/0A DTCs (enriched with profile overrides), and live Mode 01 sensors, and saves the snapshot to SQLite.
2. If auto-connect fails or the user wants a different adapter, call `obd_discover_adapters()` and then `obd_connect(transport=..., target=...)` with:
   - `macos_rfcomm` (optional MAC address)
   - `serial` (`/dev/cu.*` path)
   - `tcp` (`host:port`, e.g. `192.168.0.10:35000` or Android bridge `127.0.0.1:35000`)
   - `mock` (offline simulator)

## Vehicle Profiles
- Call `obd_list_profiles()` to see all loaded vehicle configs (repo `profiles/` + `~/.config/obd2-mcp/profiles/`).
- Call `obd_get_profile(profile_id=None)` to inspect the full profile (ECU headers, `dtc_overrides`, `watch_presets`, `known_issues`, and planned enhanced PIDs/actuators).

## Deep-Dive Trouble Code Workflow
When a stored or pending DTC is present (e.g. `P0420`):
1. Call `obd_read_dtcs(include_freeze_frame=True)` to pull exact Mode 02 operating conditions when the fault triggered.
2. Call `obd_read_mode06()` to inspect on-board monitoring test values, min/max thresholds, and pass/fail margins.
3. For catalyst/O2/misfire/trim issues, call `obd_record_trace(pids=["O2_B1S1", "O2_B1S2", "O2_B2S1", "O2_B2S2", "RPM"], duration_seconds=20, interval_ms=250, label=...)` (supports up to 600s) and compare switching counts and voltage amplitudes across banks.
4. For intermittent stalls, use the dashcam-style rolling watch buffer (or a named profile preset such as `preset="idle_stall_evap"`):
   - `obd_start_watch(window_seconds=30, interval_ms=200, auto_freeze_on_stall=True)` runs continuously in the background and automatically freezes the pre-stall + stall + post-stall window if RPM drops from `>=300` to `<150`.
   - `obd_capture_watch(label=..., save_to_db=True)` snapshots the rolling buffer and any auto-frozen stall events.
   - `obd_stop_watch(save_final=False)` stops the background loop cleanly.
5. Use `obd_list_sessions()` / `obd_get_session(session_id)` to compare against prior scans.

## Advanced / Raw Exploration
- Use `obd_raw_command("22 ...")` (or the matched profile's `enhanced_dtc_cmd`, e.g. Chrysler `18 00 FF 00` after `ATSH 7E0`) for read-only enhanced queries.
- Never bypass safety blocks or issue state-changing commands unless the user explicitly asks and confirms the vehicle is stationary.
