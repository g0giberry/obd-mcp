# Repository Rules (`obd2-mcp`)

## Build & Test Commands
- Compile macOS Bluetooth RFCOMM bridge: `./scripts/build-rfcomm-bridge.sh`
- Build interactive MCP App UI bundle: `./scripts/build-ui.sh`
- Sync dependencies: `uv sync --extra dev` (add `--extra ble` for optional BLE adapter support via `bleak`)
- Run test suite: `uv run pytest -v`
- Enable git pre-commit privacy guard: `./scripts/install-hooks.sh` (or run `python3 scripts/check-pii.py --all`)
- Install Antigravity plugin pointing to this repo: `./scripts/install-plugin.sh`

## Safety & Protocol Rules
- **Stdio hygiene:** Never write non-JSON-RPC output to `stdout` in `src/obd2_mcp/server.py` (all logs go to `stderr`).
- **Read-only by default:** Never call `obd_clear_dtcs(confirm=True)` or `obd_raw_command(..., allow_write=True)` without explicit user confirmation and verifying the vehicle is stationary.
- **Bidirectional safety:** When implementing v0.3 actuator tools, never bypass `ActuatorGuard` (`confirm=True`, `SPEED == 0 km/h`, engine-state gate, hard clamps, `finally` release). See `docs/specs/bidirectional-safety-spec.md`.
- **Thread safety:** Never hold `OBDClient._io_lock` across `time.sleep` or `Event.wait`. Always call `stop_watch()` before tearing down a transport in `disconnect()`.

## Vehicle Profile Rules
- Every profile in `profiles/` (and `profiles/_template.json`) must validate against `profiles/schema.json`.
- Never mark an `enhanced_pids` or `actuators` entry as `"status": "verified"` until it has been probed and confirmed on live hardware. Keep placeholders as `"planned"` or `"experimental"`.
- Never commit real personal 17-character VINs or personal Bluetooth MAC addresses into profiles, tests, or docs—use synthetic placeholders (`...000001`, `00:11:22:33:44:55`) and 6–8 char `vin_prefixes`.

## Spec-First Development
- Every roadmap milestone and major feature must have a dedicated specification in `docs/specs/` (linked from `ROADMAP.md`) created or updated **before** implementation begins.
