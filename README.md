# obd2-mcp

An extensible **Model Context Protocol (MCP)** server for automotive OBD-II diagnostics with native macOS `IOBluetooth` RFCOMM support (works directly with the Veepeak OBDCheck VP11 without holding `/dev/cu.OBDII` open), dashcam-style rolling watch capture, SQLite telemetry history, and a declarative per-vehicle JSON profile system.

## Features
- **Zero-click macOS Bluetooth RFCOMM** via compiled Swift helper (`bin/rfcomm-bridge`), plus `serial` (USB ELM327/OBDLink), `tcp` (Wi-Fi adapters or Android Bluetooth-to-TCP bridge), and `mock` (offline 2012 Chrysler 200 simulator).
- **Full standard OBD-II stack:** Modes `01` (42+ live PIDs), `02` (freeze frames), `03`/`07`/`0A` (DTCs with descriptions), `06` (on-board monitor results + per-cylinder misfires), and `09` (VIN, Cal ID, CVN, ECU name).
- **Dashcam-style rolling watch mode:** Continuous background ring buffer (default 30s, max 300s) with **auto-freeze on stall** (captures pre-stall, stall, and post-stall window automatically when RPM drops from `>=300` to `<150`).
- **Declarative vehicle profiles (`profiles/`):** JSON Schema-validated configs per make/model/year/engine for ECU headers, enhanced DTC commands, DTC overrides, watch presets, known issues, and roadmap specs for Mode `21`/`22` PIDs and guarded bidirectional actuators.
- **Safety-first by default:** Read-only diagnostics, blocked state-changing raw commands unless `allow_write=True`, and guarded Mode `04` clearing requiring `confirm=True` and `SPEED == 0 km/h`.
- **SQLite diagnostic history:** Snapshots, traces, and auto-stall captures saved to `~/.local/share/obd2-mcp/history.db` (override with `OBD2_DB_PATH`).

## Quick Start

### 1. Build the macOS Bluetooth RFCOMM bridge
```bash
./scripts/build-rfcomm-bridge.sh
```

### 2. Install Python dependencies
```bash
uv sync --extra dev
```

### 3. Run tests
```bash
uv run pytest -v
```

### 4. Install the Antigravity plugin
```bash
./scripts/install-plugin.sh
```

## Adding a New Vehicle Profile
1. Copy `profiles/_template.json` to `profiles/<make>/<year>-<make>-<model>.json` (or `~/.config/obd2-mcp/profiles/` for local overrides, or set `OBD2_PROFILES_DIR`).
2. Fill in `match` criteria (`vin_prefixes`, `vin_regex`, `cal_ids`, `ecu_names`), ECU headers, `watch_presets`, `dtc_overrides`, and `known_issues`.
3. Validate with `uv run pytest -v`.

See [`docs/specs/vehicle-profiles-spec.md`](docs/specs/vehicle-profiles-spec.md) for the full specification.

## Documentation
- [`ROADMAP.md`](ROADMAP.md) — Phased roadmap from v0.1 through v0.5
- [`docs/specs/architecture.md`](docs/specs/architecture.md) — System architecture, transports, ISO-TP, SQLite schema, and MCP tool catalog
- [`docs/specs/vehicle-profiles-spec.md`](docs/specs/vehicle-profiles-spec.md) — Vehicle profile JSON schema and matching precedence
- [`docs/specs/bidirectional-safety-spec.md`](docs/specs/bidirectional-safety-spec.md) — `ActuatorGuard` safety spec for v0.3 bidirectional controls
- [`GEMINI.md`](GEMINI.md) — Repository rules and agent guidelines

## MCP Tools (17)
- **Connection:** `obd_discover_adapters`, `obd_connect`, `obd_disconnect`
- **Vehicle Profiles:** `obd_list_profiles`, `obd_get_profile`
- **Diagnostics:** `obd_vehicle_summary`, `obd_read_dtcs`, `obd_read_sensors`, `obd_record_trace`, `obd_read_mode06`
- **Rolling Watch:** `obd_start_watch`, `obd_capture_watch`, `obd_stop_watch`
- **History:** `obd_list_sessions`, `obd_get_session`
- **Advanced / Guarded:** `obd_raw_command`, `obd_clear_dtcs`
