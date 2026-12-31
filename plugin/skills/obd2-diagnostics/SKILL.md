---
name: obd2-diagnostics
description: Diagnose vehicles over OBD-II using the obd2-diagnostics_obd2 MCP server (native macOS Bluetooth RFCOMM, BLE via bleak, USB serial, TCP bridge, or mock simulator). Use whenever the user asks to scan a car, read DTCs/enhanced DTCs/freeze frames/Mode 06, read enhanced PIDs, record live sensor or O2 waveforms, watch for intermittent stalls, inspect vehicle profiles, or review saved diagnostic history.
---

# OBD-II Diagnostics Workflow

Use the `obd2-diagnostics_obd2` MCP tools for all vehicle diagnostic tasks.

## Quick Start (Plug & Go)
1. Call `obd_vehicle_summary(save_to_db=True)`. It auto-connects using env vars, your saved default (`~/.config/obd2-mcp/adapter.json`), or live discovery (USB serial → macOS Classic Bluetooth → BLE via `bleak`), reads adapter voltage/protocol, Mode 09 identity (VIN, Cal ID, CVN, ECU name), matches a layered vehicle/make profile (`matched_profile`), reads I/M readiness, Mode 03/07/0A DTCs (enriched with profile overrides), and live Mode 01 sensors, and saves the snapshot to SQLite.
2. If auto-connect fails or the user wants a different adapter, call `obd_discover_adapters(scan_ble=True)` and then `obd_connect(transport=..., target=..., baudrate=..., save_default=...)` with:
   - `macos_rfcomm` (optional MAC address)
   - `ble` (optional BLE address/UUID or `ble://...`; requires `uv sync --extra ble`)
   - `serial` (`/dev/cu.*`, `/dev/ttyUSB*`, or `COM*`, optional `@baudrate`; omits baudrate for auto-baudrate)
   - `tcp` (`host:port`, e.g. `192.168.0.10:35000` or Android bridge `127.0.0.1:35000`)
   - `mock` (offline simulator; optional `target="stn"` or `target="clone_v21"`)
   Pass `save_default=True` to remember a friend's adapter in `~/.config/obd2-mcp/adapter.json`.

## Vehicle Profiles & Onboarding
- Call `obd_list_profiles(include_traits=False)` to see all loaded vehicle and make profiles (set `include_traits=True` to include reusable protocol/capability trait packs).
- Call `obd_get_profile(profile_id=None)` to inspect the full resolved profile (including `_inheritance_chain`, `quirks`, ECU headers, `dtc_overrides`, `watch_presets`, `known_issues`, and enhanced PIDs/actuators).
- For onboarding a new vehicle in plain language ("add this car", "onboard this vehicle"), follow the `obd2-onboard-vehicle` skill using `obd_probe_vehicle_capabilities()` and `obd_save_vehicle_profile(...)`.

## Enhanced Read-Only Diagnostics (v0.2)
- Call `obd_read_enhanced_dtcs(ecu=None, profile_id=None)` to query manufacturer-specific DTCs (KWP2000 `18 00 FF 00`, UDS `19 02 FF`) defined on the matched profile.
- Call `obd_read_enhanced_pids(pid_ids=None, ecu=None, include_experimental=False, profile_id=None)` to read profile-defined Mode `21`/`22` or SSM-over-CAN enhanced PIDs (defaults to `"status": "verified"` only).

## Deep-Dive Trouble Code Workflow
When a stored or pending DTC is present (e.g. `P0420` or `P0442`/`P0457`):
1. Call `obd_read_dtcs(include_freeze_frame=True)` to pull exact Mode 02 operating conditions when the fault triggered.
2. Call `obd_read_mode06()` to inspect on-board monitoring test values, min/max thresholds, and pass/fail margins.
3. For catalyst/O2/A-F/misfire/trim issues, call `obd_record_trace(pids=[...], duration_seconds=20, interval_ms=250, label=...)` (supports up to 600s). Use `AF_B1S1` on wideband vehicles or `O2_B1S1` on narrowband vehicles.
4. For intermittent stalls, use the dashcam-style rolling watch buffer (or a named profile preset such as `preset="idle_stall_evap"`):
   - `obd_start_watch(window_seconds=30, interval_ms=200, auto_freeze_on_stall=True)` runs continuously in the background, substitutes wideband `AF_B1S1` for `O2_B1S1` when needed, skips unsupported PIDs, and automatically freezes the pre-stall + stall + post-stall window if RPM drops from `>=300` to `<150`.
   - `obd_capture_watch(label=..., save_to_db=True)` snapshots the rolling buffer and any auto-frozen stall events.
   - `obd_stop_watch(save_final=False)` stops the background loop cleanly.
5. Use `obd_list_sessions()` / `obd_get_session(session_id)` to compare against prior scans.

## Advanced / Raw Exploration
- Use `obd_raw_command("22 ...")` (or read-only SSM `A8 00 ...`) for targeted read-only probing.
- Never bypass safety blocks or issue state-changing commands unless the user explicitly asks and confirms the vehicle is stationary.
