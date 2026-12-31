# Interactive MCP App UI Specification (v0.5)

This specification defines the v0.5 interactive UI bundled as an Antigravity MCP App, providing visual gauges, waveform overlays, and before/after repair comparisons on top of `obd2-mcp`.

## Goals
1. Make live telemetry and saved SQLite traces immediately readable without manually exporting CSVs or pasting raw arrays.
2. Highlight diagnostic patterns visually (Bank 1 vs Bank 2 O2 switching, wideband A/F + downstream O2 response, EVAP purge vs vapor pressure & STFT correlation, pre/post-stall RPM collapse).
3. Keep the UI strictly a **visualization layer**—never bypassing Python safety guards in `OBDClient` or `ActuatorGuard`, and never invoking write, clear, raw-write, or bidirectional actuator tools.

## MCP App Architecture
- **UI Resource:** `ui://obd2/dashboard.html`
  - MIME type: `text/html;profile=mcp-app`
  - Resource `_meta`: `{"ui": {"prefersBorder": false}}`
  - Served from the self-contained single-file bundle `src/obd2_mcp/ui_assets/dashboard.html` (built via `./scripts/build-ui.sh` with `@modelcontextprotocol/ext-apps`, TypeScript, and `esbuild`).
  - Development hot-reload override: `OBD2_APP_HTML=/path/to/dashboard.html`.
- **Entrypoint Tool:**
  - `obd_open_dashboard(view="live", session_id=None, compare_session_id=None, trace_session_id=None)`
  - Tool `_meta`:
    - `ui.resourceUri = "ui://obd2/dashboard.html"`
    - `com.google.antigravity/ui.entrypoints = [{"type": "aux_pane", "title": "OBD-II Diagnostics"}, {"type": "global", "title": "OBD-II Diagnostics"}]`
  - All arguments are optional so `{}` entrypoint launches succeed whether an adapter is connected or disconnected.
  - Returns `CallToolResult` with a plain-text `content` summary and a `structured_content` bootstrap payload kept safely under the 1 MiB trajectory cap (VIN-masked via `_finalize` when `OBD2_MASK_VIN=1`).
- **Model & App Read-Only Tool:**
  - `obd_compare_sessions(before_session_id, after_session_id)` (`structured_output=True`) — computes DTC, Mode 06, sensor/trace stats, and readiness diffs between any two saved SQLite sessions.
- **App-Only Read-Only Tools (`_meta.ui.visibility = ["app"]`, `structured_output=True`):**
  - `obd_ui_poll_live(pids=None, poll_sensors=False, include_watch=True)` — reads live adapter status, active rolling watch buffer (in-memory only, zero DB writes), auto-stall markers, and optionally polls core sensors when connected and idle.
  - `obd_ui_get_correlation(session_id=None, preset="auto")` — computes O2/catalyst switching metrics, EVAP/fuel-trim correlation & leak-decay slopes, stall markers, and downsampled series for a saved trace or the active watch buffer.
  - `obd_ui_list_sessions(limit=50, vin=None, kind=None)` — lists saved SQLite sessions with optional VIN and kind (`snapshot`, `trace`, `mode06`) filters.
  - `obd_ui_get_session(session_id, max_points=1200)` — fetches a single session with extrema-preserving downsampled samples for traces.
- **Mode 06 Persistence:**
  - `obd_read_mode06(save_to_db=True, label=None)` persists `kind="mode06"` sessions in SQLite for before/after comparisons.
  - `obd_vehicle_summary(save_to_db=True, include_mode06=False)` optionally embeds Mode 06 results inside a snapshot session.

## Views
### 1. Live Dashboard & Rolling Watch Viewer
- Compact SVG radial gauges for core PIDs (`RPM`, `COOLANT_TEMP`, `MODULE_VOLTAGE`, `SPEED`, `STFT_B1`/`LTFT_B1`, `STFT_B2`/`LTFT_B2`, `EVAP_VAPOR_PRESSURE`, `EVAP_PURGE`, `ENGINE_LOAD`, `INTAKE_TEMP`, `TIMING_ADVANCE`).
- Live rolling waveform chart mirroring `obd_start_watch` / `obd_capture_watch` in-memory buffers with interactive legend chips, crosshair readout tooltip, and visibility-aware auto-refresh.
- Visual markers for **auto-stall freeze events** (pre-stall amber band, red stall-drop marker, post-stall tail band) and event selector tabs.

### 2. Correlation Plots
- **Catalyst / O2 Comparison:** Overlay upstream vs. downstream O2 (`O2_B1S1`/`O2_B1S2` vs `O2_B2S1`/`O2_B2S2`) or wideband A/F (`AF_B1S1` lambda + `O2_B1S2` voltage) with the 0.45V switching threshold, computed switching counts, amplitude ratios, and bank assessment badges.
- **EVAP & Fuel Trim Correlation:** Dual-axis overlay of `EVAP_PURGE`, `STFT_B1`/`STFT_B2`, `EVAP_VAPOR_PRESSURE`, and `RPM` with purge-active vs. purge-closed STFT delta, vapor-pressure leak-decay slope, and Pearson `r`.
- **Custom Overlay:** Toggleable overlay of any recorded PID channels in the selected trace or live watch buffer.

### 3. Before / After Repair Diff Viewer
- Backed by SQLite `sessions` and `trace_samples` (`obd_list_sessions` / `obd_compare_sessions`).
- Filter by VIN and session kind (`snapshot`, `mode06`, `trace`), swap before/after selections, and compare:
  - DTCs resolved / newly appearing / persisting across stored, pending, and permanent buckets
  - Mode 06 test value and pass-margin shifts (`fixed`, `regressed`, `unchanged_pass`, `unchanged_fail`)
  - Sensor min/mean/max/std deltas (plus O2 switch count and amplitude deltas for traces)
  - Readiness monitor transitions and cross-VIN mismatch warnings

## Architecture & Safety Boundaries
- Strictly read-only tools back all views; zero write, clear, raw-write, or v0.3 bidirectional actuator tools have `visibility: ["app"]` or are referenced by the frontend.
- Self-contained single-file HTML bundle with zero external scripts, stylesheets, or font CDN requests (compatible with default CSP `default-src 'none'`).
- Zero `localStorage`, `sessionStorage`, `IndexedDB`, or cookie usage; all state is loaded from the MCP server.
- Host-context theming uses Antigravity CSS variables via `applyDocumentTheme` and `applyHostStyleVariables` from `@modelcontextprotocol/ext-apps`.
- Conversation actions (`sendMessage`, `updateModelContext`) are gated on `app.getHostCapabilities()` so global sidebar views gracefully hide unsupported buttons.
- Runtime VIN masking (`OBD2_MASK_VIN=1`) is enforced via `_finalize()` on all UI tool outputs, including both `content` and `structured_content` of `obd_open_dashboard`.
