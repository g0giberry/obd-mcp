# OBD-II Vehicle Diagnostics

Toggleable Antigravity plugin providing the `obd2-diagnostics_obd2` MCP server for ELM327 OBD-II adapters with declarative per-vehicle JSON profiles.

## Transports
- **`auto` (default):** Checks env vars (`OBD2_TRANSPORT`/`OBD2_TARGET`), saved default (`~/.config/obd2-mcp/adapter.json`), target-string heuristics, then discovers USB serial → macOS Classic BT → BLE.
- **`macos_rfcomm`:** Native `IOBluetooth` RFCOMM connection via `bin/rfcomm-bridge`.
- **`ble`:** Bluetooth Low Energy via optional `bleak` (`uv sync --extra ble`) supporting Veepeak BLE/BLE+, OBDLink CX/MX+, vLinker, Carista/HM-10, ISSC, Nordic UART, and generic notify+write fallback.
- **`serial`:** Cross-platform USB ELM327/OBDLink/STN adapters (`/dev/cu.*`, `/dev/ttyUSB*`, `COM*`) with auto-baudrate negotiation and inline `port@baud` syntax.
- **`tcp`:** Wi-Fi ELM327 adapters (`192.168.0.10:35000`) or Android Bluetooth-to-TCP bridge (`127.0.0.1:35000`).
- **`mock`:** Offline 2012 Chrysler 200 3.6L V6 simulator (`target="stn"` simulates an STN/OBDLink adapter; `target="clone_v21"` simulates a restricted ELM327 v2.1 clone).

## Rolling Watch Mode
- `obd_start_watch` runs a continuous ring buffer (default 30s, max 300s) and automatically freezes a capture when RPM drops from running (`>=300`) to stalled (`<150`). Supports named `preset` configs from matched vehicle profiles.
- `obd_capture_watch` returns the current window plus any auto-frozen stall events and saves them to SQLite.
- `obd_stop_watch` stops the background polling loop cleanly.
- `obd_record_trace` supports fixed-duration traces up to 600s.

## Vehicle Profiles
- `obd_list_profiles` lists all validated vehicle profiles from `<repo>/profiles/` and `~/.config/obd2-mcp/profiles/`.
- `obd_get_profile` returns a profile by ID or the auto-matched profile for the connected vehicle.

## Local History Database
`~/.local/share/obd2-mcp/history.db` (override with `OBD2_DB_PATH`).
