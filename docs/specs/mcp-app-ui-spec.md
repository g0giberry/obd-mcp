# Interactive MCP App UI Specification (v0.5 — Planned)

This specification defines the planned v0.5 interactive UI bundled as an Antigravity MCP App, providing visual gauges, waveform overlays, and before/after repair comparisons on top of `obd2-mcp`.

## Goals
1. Make live telemetry and saved SQLite traces immediately readable without manually exporting CSVs or pasting raw arrays.
2. Highlight diagnostic patterns visually (e.g., Bank 1 vs Bank 2 O2 switching, EVAP purge vs vapor pressure & STFT correlation, pre/post-stall RPM collapse).
3. Keep the UI strictly a **visualization layer**—never bypassing Python safety guards in `OBDClient` or `ActuatorGuard`.

## Views
### 1. Live Dashboard & Rolling Watch Viewer
- Compact gauges for core PIDs (`RPM`, `COOLANT_TEMP`, `MODULE_VOLTAGE`, `SPEED`, `STFT_B1`/`LTFT_B1`, `EVAP_VAPOR_PRESSURE`).
- Live rolling waveform chart mirroring `obd_start_watch` / `obd_capture_watch` buffers.
- Visual markers for **auto-stall freeze events** (showing pre-stall, stall drop, and post-stall tail windows).

### 2. Correlation Plots
- **Catalyst / O2 Comparison:** Overlay upstream vs. downstream O2 (`O2_B1S1`/`O2_B1S2` vs `O2_B2S1`/`O2_B2S2`) or wideband A/F (`AF_B1S1` lambda + `O2_B1S2` voltage) with the 0.45V switching threshold and computed switching counts.
- **EVAP & Fuel Trim Correlation:** Dual-axis overlay of `EVAP_PURGE`, `EVAP_VAPOR_PRESSURE`, `STFT_B1`/`STFT_B2`, and `RPM` to spot stuck-open purge valves and leak decay curves.

### 3. Before / After Repair Diff Viewer
- Backed by SQLite `sessions` and `trace_samples` (`obd_list_sessions` / `obd_get_session`).
- Select any two snapshots or traces for the same VIN to compare:
  - DTCs resolved / newly appearing
  - Mode 06 test value and pass-margin shifts
  - Sensor min/mean/max/std deltas (e.g., STFT/LTFT before vs. after replacing a purge valve)

## Architecture & Safety Boundaries
- Read-only queries back all views (`obd_list_sessions`, `obd_get_session`, `obd_capture_watch`, `obd_read_sensors`).
- UI controls must **never** issue `obd_clear_dtcs(confirm=True)`, `obd_raw_command(..., allow_write=True)`, or any v0.3 actuator command without the user explicitly triggering and confirming through the guarded MCP tool path.
- Decoupled from v0.3/v0.4: the read-only trace/diff viewer can be built first using existing SQLite data if desired.
