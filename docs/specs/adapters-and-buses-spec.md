# Expanded Adapter & Bus Support Specification (v0.4)

This specification defines multi-adapter support across Bluetooth Low Energy (BLE), Classic Bluetooth RFCOMM, cross-platform USB Serial with auto-baudrate, Wi-Fi/TCP bridges, adapter chipset capability detection, dual-bus CAN switching (MS-CAN / SW-CAN), and optional headless Android drive logging with SQLite sync.

## 1. Transports & Smart `transport="auto"` Resolution
Supported transports: `macos_rfcomm`, `ble`, `serial`, `tcp`, and `mock`.

### Resolution Order for `obd_connect(transport="auto", target=None)`
1. **Environment variables:** `OBD2_TRANSPORT`, `OBD2_TARGET`, `OBD2_BAUDRATE`.
2. **Saved default adapter:** `~/.config/obd2-mcp/adapter.json` (override via `OBD2_ADAPTER_CONFIG`), written when `save_default=True` is passed to `obd_connect()`.
3. **Target-string heuristic (`infer_transport_from_target`):**
   - `ble://...` or CoreBluetooth UUID (`8-4-4-4-12` hex) → `ble`
   - `tcp://...`, `socket://...`, or `host:port` → `tcp`
   - `/dev/...` or `COM\d+` (with optional `@baudrate`) → `serial`
   - MAC address (`AA:BB:CC:DD:EE:FF` or `AA-BB-CC-DD-EE-FF`) → `macos_rfcomm` on macOS, `ble` elsewhere
4. **Live discovery (when no target is given):**
   - First USB serial port flagged `is_obd_candidate=True` → `serial`
   - On macOS, first paired Classic BT device matching `OBD_ADAPTER_NAME_TOKENS` → `macos_rfcomm`
   - If `bleak` is installed and a BLE scan finds an OBD candidate → `ble`
   - Otherwise fallback to `macos_rfcomm` on macOS or raise a clear `TransportError` listing supported transports.

## 2. Native BLE Transport (`bleak`)
- **Goal:** Support ELM327-compatible BLE adapters (e.g., Veepeak OBDCheck BLE / BLE+, OBDLink CX/MX+, vLinker MC+, Carista, FIXD) alongside Classic RFCOMM, USB serial, and TCP.
- **Optional dependency:** Install via `uv sync --extra ble` (`bleak>=0.22`); lazy-imported so core installs and tests run without `bleak`.
- **Event loop isolation:** Dedicated daemon `asyncio` loop thread inside `BLETransport` so sync MCP calls never collide with FastMCP's event loop.
- **Known GATT UUID matrix (matched first, case-insensitive):**
  1. **Veepeak / Vgate `FFF0`:** service `0000fff0-...`, notify `0000fff1-...`, write `0000fff2-...`
  2. **OBDLink / vLinker Transparent UART:** service `e7810a71-73ae-499d-8c15-faa9aef0c3f2`, notify/write `bef8d6c9-9c21-4c9e-b632-bd58c1009f9f`
  3. **HM-10 / Carista `FFE0`:** service `0000ffe0-...`, notify/write `0000ffe1-...`
  4. **ISSC / Microchip Transparent UART:** service `49535343-fe7d-4ae5-8fa9-9fafd205e455`, notify `49535343-1e4d-4bd9-ba61-23c647249616`, write `49535343-8841-43f4-a8d4-ecbe34729bb3`
  5. **Nordic UART Service (NUS):** service `6e400001-b5a3-f393-e0a9-e50e24dcca9e`, notify `6e400003-...`, write `6e400002-...`
  6. **Generic fallback:** First notify/indicate + write/write-without-response characteristic pair.
- **Framing:** Sends ASCII commands terminated by `\r` in ≤20-byte MTU-safe chunks, collects notifications until the `>` prompt delimiter, and enforces per-command timeouts.
- **Discovery:** `discover_ble_adapters()` returns `{available, reason?, devices: [{name, address, rssi, is_obd_candidate}]}`.

## 3. Cross-Platform USB Serial & Auto-Baudrate
- **Discovery (`discover_serial_ports`):** Uses `serial.tools.list_ports.comports()` across macOS (`/dev/cu.*`), Linux (`/dev/ttyUSB*`, `/dev/ttyACM*`), and Windows (`COM*`), skipping macOS `debug-console` / `Bluetooth-Incoming-Port`. Flags `is_obd_candidate=True` on known USB-UART/OBD tokens (`FTDI`, `CP210`, `CH340`, `CH341`, `OBDLINK`, `STN`, `ELM`, `VLINKER`, `PROLIFIC`, `SILICON LABS`, `USB`, `OBD`).
- **Auto-baudrate negotiation:** `SerialTransport` supports inline `port@baudrate` syntax. When `baudrate` is omitted, it probes `(115200, 38400, 500000, 9600, 230400)` with `ATI\r` (fallback `ATZ\r`) and picks the first baudrate returning a plausible ASCII reply (`ELM`, `STN`, `OBD`, `OK`, or `>`), defaulting to `38400` if none respond cleanly.

## 4. Expanded Classic BT Discovery (`swift/rfcomm_bridge.swift`)
- Matches common adapter brand tokens: `OBD`, `ELM`, `VEEPEAK`, `V-LINK`, `VLINK`, `VGATE`, `VLINKER`, `OBDLINK`, `BAFX`, `KONNWEI`, `CARISTA`, `BLUEDRIVER`, `FIXD`, `TONWON`, `NEXAS`, `NEXLINK`, `LELINK`, `KIWI`, `PLX`, `CARLY`, `SCANTOOL`, `ANCIEL`, `ICAR`.

## 5. Adapter Chipset Detection & Dual-Bus Switching (MS-CAN / SW-CAN)
- **Capability probe (`_detect_adapter_capabilities` during `_init_elm327`):**
  - Sends `ATI`, `STI`, `AT@1`, and `ATAL` (errors/`?`/`NO DATA` never abort connection).
  - Classifies `family`: `"stn"` (if `STI` contains `STN`), `"elm327_clone"` (if `ATI` contains `2.1` and `ATAL` returned `?`), `"elm327"`, or `"mock"`.
  - Records `supports_stn`, `supports_ms_can`, `supports_sw_can`, `supports_long_frames`, and `bus_modes` (`["hs_can", "ms_can", "sw_can"]` for STN vs `["hs_can"]` otherwise) inside `adapter_info["capabilities"]`.
- **Bus-switching context manager (`_target_ecu(..., bus=...)`):**
  - Refuses `ms_can` / `sw_can` on non-STN adapters with a clear `TransportError` instead of sending unsupported STN commands.
  - On STN adapters, sends `STP 53` (`ms_can`) or `STP 61` (`sw_can`) before setting headers and **always restores `ATSP0`** in `finally`.
- **Read-only boundary:** Body, TIPM, ABS, and SRS modules remain strictly **read-only**. Bidirectional control on ABS/SRS stays permanently excluded per `docs/specs/bidirectional-safety-spec.md`.

## 6. Optional Android Companion Logger & SQLite Sync *(Planned)*
- **Goal:** Capture long or intermittent drives (e.g., cold-start or post-refuel stalls) without bringing a laptop in the car, then import the logs into `obd2-mcp` for analysis.
- **Storage compatibility:** Uses the same logical session model (`sessions` + `trace_samples`) as `src/obd2_mcp/storage.py`, plus an optional unique `external_uid` column for idempotent sync.
- **Sync workflow:** Import command/MCP tool validates schema, deduplicates by `external_uid` (or `(vin, created_at, kind)` fallback), attaches the matched vehicle profile, and stores records in `~/.local/share/obd2-mcp/history.db`.
- **Safety:** The companion logger is strictly read-only (no DTC clearing, no raw writes, no actuator control).
