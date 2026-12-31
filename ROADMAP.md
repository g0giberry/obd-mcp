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
- [x] Donor-year profile matching hardening: VIN position-10 model-year decoding, `match.protocols` filtering, `match_confidence` reporting (`exact_cal_id` / `exact_year_vin` / `sibling_vin_prefix` / `ecu_name` / `make_fallback`), and `enhanced_pids.verified_cal_ids` Cal-ID gating

## v0.3 — Guarded Bidirectional Diagnostics (Implemented — Pending Live Vehicle Verification)
*Spec:* [`docs/specs/bidirectional-safety-spec.md`](docs/specs/bidirectional-safety-spec.md) · [`docs/specs/bidirectional-diagnostics-spec.md`](docs/specs/bidirectional-diagnostics-spec.md)
- [x] Pre-v0.3 safety & PID prerequisites (`"10"` in `_WRITE_SERVICE_PREFIXES` already shipped in `777fed0`; strict static actuator command allowlist/ECU validation in `save_profile`, normalized `TCPTransport.host` non-loopback actuation block, per-ECU `_cached_cal_ids_by_rx` caching, and Mode `01` PIDs `0x12`/`0x22`/`0x23`)
- [x] `ActuatorGuard` context manager implementing [`docs/specs/bidirectional-safety-spec.md`](docs/specs/bidirectional-safety-spec.md) (dual-path host opt-in: `OBD2_ALLOW_BIDIRECTIONAL=1` or hot-reloaded `~/.config/obd2-mcp/safety.json` via `obd2-bidirectional` CLI with optional `--for` TTL; mandatory per-ECU `verified_cal_ids` on all verified actuators; clean `stop_watch()` with `watch_stopped: true`)
- [x] KWP2000/UDS session lifecycle (`10 92`/`10 03`, Service `31` routines `31 01`/`03`/`02`) with single serialized control loop, `3E` TesterPresent keepalive (`<= 1.5s`), header/bus policy, and guaranteed `finally` release
- [x] 3-stage bidirectional discovery & verification workflow: Stage 1A read-only sensor eligibility in `obd_probe_vehicle_capabilities`, Stage 1B separate KOEO UDS readiness probe (`obd_probe_bidirectional_readiness`, `confirm=True` only, audited, no blind scanning), Stage 2 curated `"planned"` Make/Platform candidates, and Stage 3 supervised `ActuatorGuard` verification (`obd_verify_actuator_candidate`, DB-enforced prior `dry_run`) with out-of-band human promotion (`obd2-promote-actuator` CLI + `verified_cal_ids`, preserving `save_profile`'s verified-actuator guard)
- [x] Three execution primitives (`io_control`, composite closed-loop tests, `routine_control`) with automatic before/during/after `monitor_pids` tracing
- [x] Tiered whitelisted diagnostic tools ([`docs/specs/bidirectional-diagnostics-spec.md`](docs/specs/bidirectional-diagnostics-spec.md), enabled only for `status: "verified"` profile actuators):
  - **Tier 1 Core (v0.3.0):** `obd_test_evap_purge`, `obd_test_evap_vent`, `obd_test_evap_seal`, `obd_test_cooling_fan`, `obd_test_idle_rpm`, `obd_test_throttle_sweep`, `obd_test_injector_cut`, `obd_test_cylinder_balance`, `obd_test_fuel_pump`
  - **Tier 2 Expanded:** lambda step, O2 heater, EGR, secondary air, VVT solenoid, intake/TGV/wastegate, alternator control, A/C clutch, thermal actuators, guarded KOEO injector pulse
  - **Tier 3 Routines & Low-Risk:** KOEO transmission solenoid electrical check, low-risk BCM actuators, Service `31` relative compression (`koeo_crank`) / self-test / throttle relearn / adaptive reset
- [x] SQLite `actuator_audit` table logging every actuator invocation, bounds check, verification receipt, and before/during/after trace, plus read-only `obd_list_actuator_audits` / `obd_get_actuator_audit` tools

## v0.4 — Expanded Adapter & Bus Support (Shipped)
*Spec:* [`docs/specs/adapters-and-buses-spec.md`](docs/specs/adapters-and-buses-spec.md)
- [x] Native BLE transport via optional `bleak` (`uv sync --extra ble`) with GATT UUID matrix & generic fallback
- [x] Cross-platform USB serial discovery (`comports()`) with auto-baudrate negotiation & `port@baud` syntax
- [x] Smart `transport="auto"` routing, saved default adapter (`~/.config/obd2-mcp/adapter.json`), and adapter chipset detection (`ATI`/`STI`/`AT@1`/`ATAL`)
- [x] Dual-bus adapter support (OBDLink EX / MX+ / vLinker STN `STP 53` MS-CAN & `STP 61` SW-CAN with guaranteed `ATSP0` restore)

## v0.5 — Interactive UI (Antigravity MCP App) (Shipped)
*Spec:* [`docs/specs/mcp-app-ui-spec.md`](docs/specs/mcp-app-ui-spec.md)
- [x] Embedded live dashboard with gauges and real-time rolling watch waveforms
- [x] Bank 1 vs Bank 2 O2 overlay and STFT/EVAP correlation plots
- [x] Before/after repair diff viewer backed by SQLite sessions

## v0.6 — Service Manuals & NHTSA Intelligence (Planned)
*Spec:* [`docs/specs/service-manuals-and-nhtsa-spec.md`](docs/specs/service-manuals-and-nhtsa-spec.md) *(strictly read-only; independent of v0.3/v0.5)*
- [ ] NHTSA recalls, Manufacturer Communications (TSBs), optional complaints, and privacy-preserving masked-VIN vPIC decoding with SQLite caching (`obd_lookup_nhtsa`)
- [ ] One-step SSRF-guarded official OEM TSB PDF download into the local manual library (`obd_fetch_nhtsa_tsb_pdf`)
- [ ] Persistent per-vehicle BYO local manual library (`~/.local/share/obd2-mcp/manuals/`) with hybrid Markdown + SQLite FTS5 + DTC index, on-demand PDF diagram PNG rendering, and `obd2-import-manual` CLI
- [ ] Clean-room additive `profiles/schema.json` extensions (`nominal_sensor_ranges`, `dtc_overrides.*.enable_criteria`/`set_condition`, `bus_topology`) and local-only `knowledge_base` metadata in `obd_vehicle_summary`

## Deferred / Backlog
*Spec:* [`docs/specs/android-companion-sync-spec.md`](docs/specs/android-companion-sync-spec.md) *(independent; does not block v0.5 or v0.6)*
- [ ] Optional Android companion app for headless drive logging with SQLite sync and strictly read-only BT/BLE-to-TCP live bridge mode (loopback default, command allowlist, auto-disconnect for Pin 16 auto-sleep)
