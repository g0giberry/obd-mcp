# obd2-mcp Roadmap

## v0.1 — Core OBD-II MCP & Rolling Watch (Shipped)
- [x] Native macOS `IOBluetooth` RFCOMM helper (`swift/rfcomm_bridge.swift` → `bin/rfcomm-bridge`)
- [x] Transport abstraction: `macos_rfcomm`, `serial`, `tcp`, and `mock` (2012 Chrysler 200 simulator)
- [x] ISO 15765-4 CAN (`ATH1`/`ATS1`) single/multi-frame parser & NRC `0x78` handling
- [x] Standard OBD-II Modes `01`, `02`, `03`, `06`, `07`, `09`, `0A` decoders
- [x] Guarded Mode `04` DTC clearing (`confirm=True` + `SPEED == 0 km/h`) & write-service filter on `obd_raw_command`
- [x] Local SQLite history store (`~/.local/share/obd2-mcp/history.db`)
- [x] Fixed-duration trace recorder (`obd_record_trace`, up to `600s`) with O2 switching statistics
- [x] Dashcam-style rolling watch buffer (`obd_start_watch`, `obd_capture_watch`, `obd_stop_watch`) with auto-freeze on stall
- [x] Declarative JSON vehicle profile engine (`profiles/schema.json`, `ProfileRegistry`, `obd_list_profiles`, `obd_get_profile`, watch presets)
- [x] First real profile: `2012 Chrysler 200 3.6L Pentastar` (`profiles/chrysler/2012-chrysler-200-3.6l.json`)
- [x] Shareable Antigravity plugin bundle (`plugin/` + `scripts/install-plugin.sh`)

## v0.2 — Enhanced Read-Only Diagnostics & Multi-Vehicle Configs (Next)
- [ ] First-class `obd_read_enhanced_dtcs` using matched profile `ecus.*.enhanced_dtc_cmd` (e.g., Chrysler KWP2000 `18 00 FF 00` / UDS `19 02 FF`)
- [ ] Declarative Mode `21`/`22` read-only enhanced PID runner (`obd_read_enhanced_pids`) driven by profile `enhanced_pids`
- [ ] CLI importer (`obd2-import-obdb`) to convert community OBDb signalsets into validated `profiles/*.json`
- [ ] Expand vehicle profile library (Chrysler/Dodge/Jeep, Ford, GM, Toyota, Honda)

## v0.3 — Guarded Bidirectional Diagnostics
- [ ] `ActuatorGuard` context manager implementing [`docs/specs/bidirectional-safety-spec.md`](docs/specs/bidirectional-safety-spec.md)
- [ ] KWP2000/UDS diagnostic session lifecycle (`10 92`/`10 03`) with background `3E` TesterPresent keepalive and guaranteed `finally` release
- [ ] Whitelisted bidirectional test tools (enabled only for `status: "verified"` profile actuators):
  - `obd_test_evap_purge` (duty cycle step test while logging `EVAP_VAPOR_PRESSURE` + `STFT`)
  - `obd_test_cooling_fan` (low/high relay test while logging `MODULE_VOLTAGE` + `RPM`)
  - `obd_test_idle_rpm` (park-only stepped idle RPM recovery test)
  - `obd_test_throttle_sweep` (KOEO-only `RPM == 0` butterfly & dual-TPS tracking sweep)
- [ ] SQLite audit table logging every actuator invocation, bounds check, and before/during/after trace

## v0.4 — Expanded Adapter & Bus Support
- [ ] Native BLE transport via `bleak` (Veepeak OBDCheck BLE / BLE+ and iOS-compatible adapters)
- [ ] Dual-bus adapter support (OBDLink EX / MX+ MS-CAN & SW-CAN for body/TIPM/ABS/SRS modules)
- [ ] Optional Android companion logger to capture headless drives and sync SQLite logs into `obd2-mcp`

## v0.5 — Interactive UI (Antigravity MCP App)
- [ ] Embedded live dashboard with gauges and real-time rolling watch waveforms
- [ ] Bank 1 vs Bank 2 O2 overlay and STFT/EVAP correlation plots
- [ ] Before/after repair diff viewer backed by SQLite sessions
