# obd2-mcp Roadmap

## v0.1 — Core OBD-II MCP & Rolling Watch (Shipped)
*Spec:* [`docs/specs/architecture.md`](docs/specs/architecture.md) · [`docs/specs/vehicle-profiles-spec.md`](docs/specs/vehicle-profiles-spec.md)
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

## v0.2 — Enhanced Read-Only Diagnostics & Layered Profiles (Shipped)
*Spec:* [`docs/specs/enhanced-diagnostics-spec.md`](docs/specs/enhanced-diagnostics-spec.md) · [`docs/specs/vehicle-profiles-spec.md`](docs/specs/vehicle-profiles-spec.md) · [`docs/specs/privacy-and-pii-guard-spec.md`](docs/specs/privacy-and-pii-guard-spec.md)
- [x] Layered Trait Pack (`profiles/traits/`) + Make Pack (`profiles/makes/`) + Model/Year Pack inheritance (`extends`, `traits`, `quirks`, cycle detection, specificity-scored matching)
- [x] First-class `obd_read_enhanced_dtcs` using matched profile `ecus.*.enhanced_dtc_cmd` (Chrysler KWP2000 `18 00 FF 00`, UDS `19 02 FF`)
- [x] Declarative Mode `21`/`22`/SSM-over-CAN read-only enhanced PID runner (`obd_read_enhanced_pids`) with byte-slice, bit-slice, endianness, and `enum_map` decoding
- [x] Standardized vehicle onboarding tools (`obd_probe_vehicle_capabilities`, `obd_save_vehicle_profile` with hot-reload) and `obd2-onboard-vehicle` skill
- [x] Capability-aware `start_watch` (automatic `O2_B1S1` → `AF_B1S1` substitution and unsupported PID filtering)
- [x] Wideband A/F & extended Mode `01` PIDs (`0x24`, `0x28`, `0x2C`, `0x2D`, `0x34`, `0x38`, `0x4D`, `0x4E`, `0x5A`)
- [x] Second real profile: `2009 Subaru Impreza 2.5i EJ253` (`profiles/subaru/2009-subaru-impreza-2.5i.json`) with verified SSM-over-CAN PIDs
- [x] CLI importer (`obd2-import-obdb`) to convert community OBDb v3 signalsets into validated `profiles/*.json`
- [x] Starter Make Packs for Chrysler, Subaru, Ford, GM, Toyota, and Honda (including reusable `trait-can-29bit`)

## v0.3 — Guarded Bidirectional Diagnostics (Next)
*Spec:* [`docs/specs/bidirectional-safety-spec.md`](docs/specs/bidirectional-safety-spec.md) · [`docs/specs/bidirectional-diagnostics-spec.md`](docs/specs/bidirectional-diagnostics-spec.md)
- [ ] `ActuatorGuard` context manager implementing [`docs/specs/bidirectional-safety-spec.md`](docs/specs/bidirectional-safety-spec.md)
- [ ] KWP2000/UDS session lifecycle (`10 92`/`10 03`, Service `31` routines `31 01`/`03`/`02`) with background `3E` TesterPresent keepalive and guaranteed `finally` release
- [ ] Three execution primitives (`io_control`, composite closed-loop tests, `routine_control`) with automatic before/during/after `monitor_pids` tracing
- [ ] Tiered whitelisted diagnostic tools ([`docs/specs/bidirectional-diagnostics-spec.md`](docs/specs/bidirectional-diagnostics-spec.md), enabled only for `status: "verified"` profile actuators):
  - **Tier 1 Core:** `obd_test_evap_purge`, `obd_test_evap_vent`, `obd_test_evap_seal`, `obd_test_cooling_fan`, `obd_test_idle_rpm`, `obd_test_throttle_sweep`, `obd_test_injector_cut`, `obd_test_cylinder_balance`, `obd_test_fuel_pump`
  - **Tier 2 Expanded:** lambda step, O2 heater, EGR, secondary air, VVT solenoid, intake/TGV/wastegate, alternator control, A/C clutch, thermal actuators, guarded KOEO injector pulse
  - **Tier 3 Routines & Low-Risk:** KOEO transmission solenoid electrical check, low-risk BCM actuators, Service `31` relative compression / self-test / throttle relearn / adaptive reset
- [ ] SQLite audit table logging every actuator invocation, bounds check, and before/during/after trace

## v0.4 — Expanded Adapter & Bus Support
*Spec:* [`docs/specs/adapters-and-buses-spec.md`](docs/specs/adapters-and-buses-spec.md) · [`docs/specs/android-companion-sync-spec.md`](docs/specs/android-companion-sync-spec.md)
- [x] Native BLE transport via optional `bleak` (`uv sync --extra ble`) with GATT UUID matrix & generic fallback
- [x] Cross-platform USB serial discovery (`comports()`) with auto-baudrate negotiation & `port@baud` syntax
- [x] Smart `transport="auto"` routing, saved default adapter (`~/.config/obd2-mcp/adapter.json`), and adapter chipset detection (`ATI`/`STI`/`AT@1`/`ATAL`)
- [x] Dual-bus adapter support (OBDLink EX / MX+ / vLinker STN `STP 53` MS-CAN & `STP 61` SW-CAN with guaranteed `ATSP0` restore)
- [ ] Optional Android companion logger to capture headless drives and sync SQLite logs into `obd2-mcp`

## v0.5 — Interactive UI (Antigravity MCP App)
*Spec:* [`docs/specs/mcp-app-ui-spec.md`](docs/specs/mcp-app-ui-spec.md)
- [ ] Embedded live dashboard with gauges and real-time rolling watch waveforms
- [ ] Bank 1 vs Bank 2 O2 overlay and STFT/EVAP correlation plots
- [ ] Before/after repair diff viewer backed by SQLite sessions
