# OBD-II Vehicle Diagnostics

Toggleable Antigravity plugin providing the `obd2-diagnostics_obd2` MCP server for ELM327 OBD-II adapters with declarative per-vehicle JSON profiles.

## Transports
- **`macos_rfcomm` (default on macOS):** Native `IOBluetooth` RFCOMM connection via `bin/rfcomm-bridge`.
- **`serial`:** USB ELM327/OBDLink adapters (`/dev/cu.*` / `/dev/ttyUSB*`).
- **`tcp`:** Wi-Fi ELM327 adapters (`192.168.0.10:35000`) or Android Bluetooth-to-TCP bridge (`127.0.0.1:35000`).
- **`mock`:** Offline 2012 Chrysler 200 3.6L V6 simulator.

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
