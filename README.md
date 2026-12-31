# obd2-mcp

An extensible **Model Context Protocol (MCP)** server for automotive OBD-II diagnostics with native macOS `IOBluetooth` RFCOMM support (works directly with the Veepeak OBDCheck VP11 without holding `/dev/cu.OBDII` open), dashcam-style rolling watch capture, SQLite telemetry history, and a layered Trait → Make → Vehicle JSON profile system.

## Features
- **Multi-adapter plug & play:** Native macOS `IOBluetooth` RFCOMM (`bin/rfcomm-bridge`), **BLE** (`uv sync --extra ble` via `bleak`), cross-platform **USB serial** with auto-baudrate (`port@baud`), **TCP/Wi-Fi**, smart `transport="auto"` routing, saved default adapter (`save_default=True`), and `ATI`/`STI`/`AT@1`/`ATAL` chipset detection (including STN MS-CAN/SW-CAN switching).
- **Full standard OBD-II stack:** Modes `01` (50+ live PIDs including wideband A/F sensors), `02` (freeze frames), `03`/`07`/`0A` (DTCs with descriptions), `06` (on-board monitor results + per-cylinder misfires), and `09` (VIN, Cal ID, CVN, ECU name).
- **Enhanced read-only diagnostics (v0.2):** `obd_read_enhanced_dtcs` (KWP2000 `18 00 FF 00`, UDS `19 02 FF`) and `obd_read_enhanced_pids` (Mode `21`/`22`/SSM-over-CAN with byte-slice, bit-slice, endianness, and `enum_map` decoding).
- **Layered profile inheritance:** Reusable **Trait Packs** (`profiles/traits/` — `can-11bit`, `can-29bit`, `uds-can`, `kwp2000-can`, `ssm-can`, `wideband-af`), **Make Packs** (`profiles/makes/` — Chrysler, Subaru, Ford, GM, Toyota, Honda), and **Model/Year Packs** (`extends` + `traits` + `quirks`), plus `~/.config/obd2-mcp/profiles/` local overrides.
- **Plain-language vehicle onboarding:** Ask *"add the connected vehicle profile"* to trigger the `obd2-onboard-vehicle` skill (`obd_probe_vehicle_capabilities` → `obd_save_vehicle_profile` with hot-reload).
- **Dashcam-style rolling watch mode:** Continuous background ring buffer (default 30s, max 300s) with capability-aware PID substitution (`O2_B1S1` → `AF_B1S1`) and **auto-freeze on stall**.
- **OBDb signalset importer:** `obd2-import-obdb` converts community OBDb v3 `default.json` signalsets into schema-valid profiles.
- **Safety-first & privacy-by-default:** Read-only diagnostics, runtime VIN masking at the MCP output boundary (`OBD2_MASK_VIN=1` default; set `0` to disable), dual-gated raw writes (including session control `10`) requiring `allow_write=True` **and** `OBD2_ALLOW_RAW_WRITES=1`, dual-gated Mode `04` clearing requiring `confirm=True`, `OBD2_ALLOW_CLEAR_DTCS=1`, a fail-closed stationary `SPEED == 0 km/h` check, and an automatic pre-clear DTC/freeze-frame SQLite backup.
- **Adaptive bus-load throttle:** `obd_record_trace` and rolling watch enforce per-PID polling floors (override via `OBD2_MIN_POLL_INTERVAL_MS`), automatic latency/error backoff, and gradual recovery with `throttle` telemetry.
- **SQLite diagnostic history:** Snapshots, traces, and auto-stall captures saved to `~/.local/share/obd2-mcp/history.db` (override with `OBD2_DB_PATH`).

## How It Works

### System Architecture
All diagrams below are editable **draw.io** `.drawio.svg` files — see [`docs/diagrams/README.md`](docs/diagrams/README.md) for the full index and editing instructions.

![obd2-mcp System Architecture and Transport Stack](docs/diagrams/system-architecture.drawio.svg)

*Details: [`docs/specs/architecture.md`](docs/specs/architecture.md)*

### Connection, Rolling Watch & Onboarding Workflows
![obd2-mcp Connection, Rolling Watch, and Onboarding Workflows](docs/diagrams/diagnostic-and-watch-workflow.drawio.svg)

*Details: [`docs/specs/adapters-and-buses-spec.md`](docs/specs/adapters-and-buses-spec.md) · [`docs/specs/enhanced-diagnostics-spec.md`](docs/specs/enhanced-diagnostics-spec.md)*

## Quick Start

### 1. Build the macOS Bluetooth RFCOMM bridge *(optional — macOS Classic BT only)*
Skip this step if you use BLE, USB serial, Wi-Fi/TCP, Linux, or Windows.
```bash
./scripts/build-rfcomm-bridge.sh
```

### 2. Install Python dependencies
```bash
uv sync --extra dev
# Optional: enable Bluetooth Low Energy (BLE) adapter support
uv sync --extra dev --extra ble
```

### 3. Run tests & enable git privacy hooks
```bash
uv run pytest -v
./scripts/install-hooks.sh   # enables .githooks/pre-commit VIN/MAC guard
```

### 4. Install the Antigravity plugin
```bash
./scripts/install-plugin.sh
```

### 5. Using with other MCP clients (Claude, Qwen, etc.)
Add this stdio server entry (see [`plugin/mcp_config.example.json`](plugin/mcp_config.example.json) for a template; omit `--extra ble` if you do not need BLE):
```json
{
  "mcpServers": {
    "obd2": {
      "command": "uv",
      "args": ["run", "--extra", "ble", "--directory", "/path/to/obd2-mcp", "obd2-mcp"]
    }
  }
}
```

## Connecting Your Adapter
Start by discovering connected/nearby adapters with `obd_discover_adapters(scan_ble=True)`, then connect once with `save_default=True` to remember your adapter in `~/.config/obd2-mcp/adapter.json` (or override via `OBD2_TRANSPORT`, `OBD2_TARGET`, and `OBD2_BAUDRATE` env vars).

| Adapter Type | Examples | Connection Call |
|---|---|---|
| **Auto-detect** *(recommended)* | Any supported adapter | `obd_connect(transport="auto", save_default=True)` |
| **BLE** *(requires `uv sync --extra ble`)* | Veepeak BLE/BLE+, OBDLink CX/MX+, vLinker, Carista | `obd_connect(transport="ble", save_default=True)` or pass `target="ble://<uuid-or-addr>"` |
| **USB Serial** | OBDLink EX/SX, FTDI, CP210x, CH340 | `obd_connect(transport="serial", target="/dev/cu.usbserial-1410")` (auto-baud; or append `@115200`, or use `COM3` on Windows) |
| **macOS Classic Bluetooth** | Veepeak VP11, BAFX, Konnwei | `obd_connect(transport="macos_rfcomm", save_default=True)` (optional MAC address `target`) |
| **Wi-Fi / Android TCP Bridge** | Wi-Fi ELM327, `adb forward` bridge | `obd_connect(transport="tcp", target="192.168.0.10:35000")` (or `127.0.0.1:35000`) |
| **Offline Simulator** | No hardware required | `obd_connect(transport="mock")` (optional `target="stn"` for MS-CAN/SW-CAN testing) |

`auto` resolution order: env vars → saved default (`~/.config/obd2-mcp/adapter.json`) → target-string heuristic → live discovery (USB serial → macOS Classic BT → BLE).

## Importing Community OBDb Signalsets
```bash
uv run obd2-import-obdb path/to/signalsets/v3/default.json \
  -o profiles/ford/2018-ford-f150.json \
  --id ford-f150-2018-3.5l \
  --make Ford --model F-150 --years 2018-2020 \
  --extends make-ford --vin-prefix 1FTFW
```

## Adding a New Vehicle Profile
- **In chat (recommended):** Connect to the car and ask *"add the connected vehicle profile"* — the `obd2-onboard-vehicle` skill probes capabilities, reuses matching Trait & Make Packs, validates, saves to `~/.config/obd2-mcp/profiles/` (or `profiles/<make>/` with `scope="repo"`), and hot-reloads.
- **Manually:** Copy `profiles/_template.json` to `profiles/<make>/<year>-<make>-<model>.json` (or `~/.config/obd2-mcp/profiles/`), add `"extends": "make-<brand>"` if applicable, and run `uv run pytest -v`.

See [`docs/specs/vehicle-profiles-spec.md`](docs/specs/vehicle-profiles-spec.md) for the full specification.

![Layered Vehicle Profiles, Matching, and Cal-ID Gating](docs/diagrams/profile-inheritance-and-matching.drawio.svg)

## Documentation
- [`docs/diagrams/README.md`](docs/diagrams/README.md) — Editable draw.io architecture & workflow diagrams (`.drawio.svg`)
- [`ROADMAP.md`](ROADMAP.md) — Phased roadmap from v0.1 through v0.6 (each milestone linked to its spec)
- [`docs/specs/architecture.md`](docs/specs/architecture.md) — System architecture, transports, ISO-TP, SQLite schema, and MCP tool catalog (v0.1/v0.2)
- [`docs/specs/vehicle-profiles-spec.md`](docs/specs/vehicle-profiles-spec.md) — Layered trait/make/vehicle profile schema and matching precedence
- [`docs/specs/enhanced-diagnostics-spec.md`](docs/specs/enhanced-diagnostics-spec.md) — Enhanced DTC/PID decoding, onboarding flow, and OBDb importer (v0.2)
- [`docs/specs/bidirectional-safety-spec.md`](docs/specs/bidirectional-safety-spec.md) — `ActuatorGuard` safety contract, interlocks, and permanent exclusions (v0.3)
- [`docs/specs/bidirectional-diagnostics-spec.md`](docs/specs/bidirectional-diagnostics-spec.md) — Bidirectional diagnostic tool catalog, execution primitives, and closed-loop health metrics (v0.3)
- [`docs/specs/adapters-and-buses-spec.md`](docs/specs/adapters-and-buses-spec.md) — BLE, USB serial, RFCOMM/TCP transports, chipset detection, and dual-bus MS-CAN/SW-CAN (v0.4)
- [`docs/specs/android-companion-sync-spec.md`](docs/specs/android-companion-sync-spec.md) — Planned read-only Android companion logger and idempotent SQLite sync (v0.4)
- [`docs/specs/mcp-app-ui-spec.md`](docs/specs/mcp-app-ui-spec.md) — Interactive MCP App UI dashboard, correlations, and repair diffs (v0.5)
- [`docs/specs/service-manuals-and-nhtsa-spec.md`](docs/specs/service-manuals-and-nhtsa-spec.md) — Local BYO service manual library, NHTSA recalls/TSBs, masked-VIN vPIC decode, and clean-room profile extensions (v0.6)
- [`docs/specs/privacy-and-pii-guard-spec.md`](docs/specs/privacy-and-pii-guard-spec.md) — VIN & Bluetooth MAC privacy guard (pre-commit hook, pytest, CI, runtime)
- [`AGENTS.md`](AGENTS.md) — Repository rules and agent guidelines (expanded via `@AGENTS.md` in `GEMINI.md`, `CLAUDE.md`, and `QWEN.md`)

## MCP Tools (21)
- **Connection:** `obd_discover_adapters`, `obd_connect`, `obd_disconnect`
- **Vehicle Profiles & Onboarding:** `obd_list_profiles`, `obd_get_profile`, `obd_probe_vehicle_capabilities`, `obd_save_vehicle_profile`
- **Diagnostics:** `obd_vehicle_summary`, `obd_read_dtcs`, `obd_read_enhanced_dtcs`, `obd_read_sensors`, `obd_read_enhanced_pids`, `obd_record_trace`, `obd_read_mode06`
- **Rolling Watch:** `obd_start_watch`, `obd_capture_watch`, `obd_stop_watch`
- **History:** `obd_list_sessions`, `obd_get_session`
- **Advanced / Guarded:** `obd_raw_command`, `obd_clear_dtcs`
