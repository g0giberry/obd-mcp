# Architecture Specification

## Overview
`obd2-mcp` is a local-first, stdio-based MCP server written in Python (`>=3.11`) with a small compiled macOS Swift helper (`bin/rfcomm-bridge`) for native `IOBluetooth` Classic SPP access.

```text
┌─────────────────────┐      stdio JSON-RPC      ┌──────────────────────────┐
│  MCP Client / AGY   │ ◄──────────────────────► │  obd2_mcp.server         │
│  (obd2-diagnostics) │                          │  (MCPServer / mcp 2.x)   │
└─────────────────────┘                          └────────────┬─────────────┘
                                                              │
                                                 ┌────────────▼─────────────┐
                                                 │  OBDClient (elm327.py)   │
                                                 │  - _io_lock (RLock)      │
                                                 │  - _target_ecu (11/29b)  │
                                                 │  - rolling watch thread  │
                                                 │  - ProfileRegistry       │
                                                 └─┬──────────┬───────────┬─┘
                                                   │          │           │
                       ┌───────────────────────────┘          │           └────────────────────┐
                       ▼                                      ▼                                ▼
         ┌──────────────────────────┐           ┌──────────────────────────┐     ┌──────────────────────────┐
         │  isotp.py / pids.py      │           │  storage.py (SQLite)     │     │  profiles/ (JSON Schema) │
         │  - ISO 15765-4 CAN       │           │  - sessions              │     │  - traits/ (reusable)    │
         │  - Mode 01/02/03/06/09   │           │  - trace_samples         │     │  - makes/ (OEM packs)    │
         │  - Enhanced 18/19/21/22  │           └──────────────────────────┘     │  - <make>/ (vehicles)    │
         │    & SSM-over-CAN        │                                            │  - ~/.config/obd2-mcp/   │
         └──────────────────────────┘                                            └──────────────────────────┘
                                                              │
                                                ┌─────────────▼────────────┐
                                                │  transports.py           │
                                                │  - MacOSRFCOMMTransport  │──► bin/rfcomm-bridge (NDJSON)
                                                │  - BLETransport (bleak)  │──► GATT UART (optional extra)
                                                │  - SerialTransport       │──► /dev/cu.* / ttyUSB* / COM*
                                                │  - TCPTransport          │──► host:port (Wi-Fi / Android)
                                                │  - MockTransport         │──► 2012 Chrysler 200 sim
                                                └──────────────────────────┘
```

## Transport Layer (`src/obd2_mcp/transports.py`)
All transports implement `BaseTransport`: `connect()`, `disconnect()`, `is_connected()`, and `send(command, timeout)`.
- **`MacOSRFCOMMTransport`:** Spawns `bin/rfcomm-bridge` lazily as a persistent subprocess exchanging line-delimited JSON (`list_paired`, `connect`, `send`, `disconnect`, `ping`). Queries SDP for SPP channel ID with fallback to channel `1`, and checks `channel.isOpen()` before each write.
- **`BLETransport`:** Optional `bleak` transport (`uv sync --extra ble`) running a dedicated daemon `asyncio` loop thread with 5 known GATT UUID profiles + generic notify/write fallback and 20-byte MTU-safe chunking.
- **`SerialTransport`:** Cross-platform `pyserial` transport with `comports()` discovery, inline `port@baud` syntax, and auto-baudrate probing (`115200`, `38400`, `500000`, `9600`, `230400`).
- **`TCPTransport`:** Raw TCP socket (`host:port`, default `192.168.0.10:35000`) for Wi-Fi adapters or Android Bluetooth-to-TCP bridges (`adb forward tcp:35000 tcp:35000`).
- **`MockTransport`:** Deterministic simulator modeled on the captured 2012 Chrysler 200 3.6L V6 (`1C3CCBBG0CN000001`, `7E8`, `P0420` + freeze frame, Mode 06, oscillating O2 sensors, KWP2000 `18 00 FF 00`, UDS `19 02 FF` NRC, Mode `22 F4 05`, header tracking). Supports `target="stn"`, `target="clone_v21"`, and `set_rpm_override()` for testing.
- **Adapter capability detection:** `_init_elm327()` probes `ATI`, `STI`, `AT@1`, and `ATAL` to classify `stn` / `elm327` / `elm327_clone` / `mock` and gate STN `ms_can` (`STP 53`) / `sw_can` (`STP 61`) switching with guaranteed `ATSP0` restore in `finally`.

## ISO-TP & Decoding (`isotp.py`, `pids.py`)
- Initializes adapter with `ATZ`, `ATE0`, `ATL0`, `ATS1`, `ATH1`, `ATSP0`.
- Reassembles ISO 15765-4 CAN single frames (`PCI 0x0N`) and multi-frame responses (`PCI 0x1N LL` + `0x2S`), skips `SEARCHING...`/`NO DATA`/`STOPPED` and UDS NRC `7F <svc> 78` (response pending), and preserves other `7F` negative responses.
- **Mode 01:** 50+ PIDs including wideband A/F sensors (`0x24`, `0x28`, `0x34`, `0x38`).
- **Mode 02 offset:** Mode `01` payloads are `41 <PID> <data...>` (offset 2), while Mode `02` freeze-frame payloads are `42 <PID> <FRAME> <data...>` (offset 3).
- **Mode 06 CAN records:** Decodes 9-byte `[MID, TID, UASID, val(2), min(2), max(2)]` records with SAE J1979 scaling and signed/unsigned handling.
- **Enhanced read-only (v0.2):** `decode_enhanced_dtcs()` (KWP2000 `0x58`, UDS `0x59 0x02`, NRC `0x7F`) and `decode_enhanced_pid_value()` (Mode `21`/`22`/SSM-over-CAN with byte/bit slicing, endianness, scaling, and `enum_map`).

## Layered Profiles & Importer (`profiles.py`, `obdb_importer.py`)
- Resolves `extends` parent → `traits` → own profile with cycle detection and max depth `3`.
- Supports hot-reloading saves via `ProfileRegistry.save_profile()` (default `scope="user"` → `~/.config/obd2-mcp/profiles/`, rejecting unverified `actuators` marked `"verified"`).
- `obd2-import-obdb` converts community OBDb v3 signalsets into validated profiles.

## Threading & Rolling Watch Model (`elm327.py`)
- `self._io_lock` (`threading.RLock`) serializes all ELM327 transport calls.
- `_target_ecu()` switches 11-bit (`ATSH`) or 29-bit (`ATCP` + `ATSH` + optional `ATCRA`) addressing under `_io_lock` and always restores broadcast addressing in `finally`.
- `_watch_loop` runs on a daemon thread, acquiring `_io_lock` **only** during PID polling (never during `Event.wait` sleep) so foreground reads (`obd_read_dtcs`, etc.) interleave cleanly.
- `start_watch()` substitutes wideband `AF_B1S1`/`AF_B2S1` when narrowband O2 is unsupported and skips remaining unsupported PIDs.
- Samples are stored in a `collections.deque` ring buffer pruned to `window_seconds` (5–300s, max 5000 samples).
- When `auto_freeze_on_stall=True` and `RPM` is polled: once `RPM >= 300`, a subsequent drop to `RPM < 150` starts a `post_stall_seconds` (default 3.0s) tail timer, freezes a full copy of the window into `_watch_events` (max 10), and resets so subsequent stalls are also captured.
- `disconnect()` always calls `stop_watch()` before closing the transport.

## SQLite Storage (`storage.py`)
Default path: `~/.local/share/obd2-mcp/history.db` (override via `OBD2_DB_PATH`).
- `sessions(id, kind, label, vin, transport, created_at, summary_json)`
- `trace_samples(id, session_id, t_offset_s, pid_name, value_json)` (indexed on `session_id`)

## MCP Tool Catalog (21 Tools)
| Category | Tools |
|---|---|
| Connection | `obd_discover_adapters`, `obd_connect`, `obd_disconnect` |
| Vehicle Profiles & Onboarding | `obd_list_profiles`, `obd_get_profile`, `obd_probe_vehicle_capabilities`, `obd_save_vehicle_profile` |
| Diagnostics | `obd_vehicle_summary`, `obd_read_dtcs`, `obd_read_enhanced_dtcs`, `obd_read_sensors`, `obd_read_enhanced_pids`, `obd_record_trace`, `obd_read_mode06` |
| Rolling Watch | `obd_start_watch`, `obd_capture_watch`, `obd_stop_watch` |
| History | `obd_list_sessions`, `obd_get_session` |
| Advanced / Guarded | `obd_raw_command`, `obd_clear_dtcs` |
