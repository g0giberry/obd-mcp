# Bidirectional Diagnostics & Active Testing Specification (v0.3 — Planned)

This specification defines the v0.3 bidirectional diagnostic features, execution primitives, tiered MCP tool catalog, closed-loop health metrics, and vehicle profile `actuators` schema extensions.

> **Mandatory Safety Contract:** Every tool defined in this specification executes **exclusively** through `ActuatorGuard` and must satisfy every invariant, exclusion, interlock, heartbeat, mid-test watchdog, and audit-logging requirement in [`docs/specs/bidirectional-safety-spec.md`](bidirectional-safety-spec.md). No tool may bypass `ActuatorGuard`.

## Closed-Loop Active Testing Philosophy
Rather than simply toggling an output and leaving interpretation to the user, every bidirectional tool in `obd2-mcp` performs **closed-loop active testing**:
1. **Before (baseline):** Capture a brief pre-test snapshot of paired `monitor_pids` before entering the extended diagnostic session.
2. **During (stimulus):** Command the verified actuator or ECU routine while continuously polling `monitor_pids` alongside `ActuatorGuard`'s watchdog sensors.
3. **After (recovery):** Release control back to the ECU, capture a short recovery tail, and compute objective health metrics (e.g., `ΔRPM`, leak decay rate `Pa/s`, sensor response latency, voltage sag).
4. **Persist & compare:** Store the synchronized trace in SQLite (`sessions` + `trace_samples`) linked by `trace_session_id` to the audit log entry for before/after repair diffs.

## Execution Primitives
1. **Momentary I/O Override (`io_control`):** KWP2000 Service `30` / UDS Service `2F` command held under a `TesterPresent` (`3E`) dead-man's switch with guaranteed `finally` release.
2. **Composite Closed-Loop Tests:** Python-orchestrated multi-step sequences combining 1–2 verified `io_control` actuators (e.g., vent seal + purge pulse, or sequential cylinder injector cuts) with live sensor feedback to produce a structured health verdict.
3. **ECU-Native Diagnostic Routines (`routine_control`):** KWP2000/UDS Service `31` (`31 01` start, `31 03` poll status, `31 02` stop) for diagnostics requiring ECU-internal sampling rates faster than Bluetooth ELM327 polling or OEM learned-state resets.

> **Hardware Auto-Revert Requirement (`TesterPresent`):** v0.3 `io_control` requires an ECU-side auto-timeout that releases overrides automatically within ~3–5 s if `TesterPresent` (`3E`) stops (UDS `2F` / KWP2000 `30`). RAM-write protocols without a hardware auto-revert (such as Subaru SSM-over-CAN `B8`) are deferred to post-v0.3 (or restricted strictly to `koeo_only` checks with exact `verified_cal_ids` and documented hardware revert behavior).

## 3-Stage Bidirectional Discovery & Verification
Because ECUs do not expose a universal "list my actuators" bitmap—and blind scanning of write services on a live car is unsafe—discovery uses three strictly separated stages:

### Stage 1A — Read-Only Sensor Eligibility (inside `obd_probe_vehicle_capabilities`)
- Remains **100% read-only** with zero new bus writes and no extended diagnostic session.
- Computes closed-loop eligibility purely from already-fetched Mode `01` supported PID bitmaps (`0x32` `EVAP_VAPOR_PRESSURE`, `0x2C`/`0x2D` EGR, `0x22`/`0x23` fuel rail pressure, `0x12` secondary air, `0x24`/`0x34`/`0x14` O2/AF, `bank_count`), Mode `0101` readiness monitor bits, and the matched profile's `actuators` counts (`verified` vs. `planned`).
- *v0.3 prerequisite:* Add `0x12` (`SECONDARY_AIR_STATUS`) and `0x22`/`0x23` (`FUEL_RAIL_PRESSURE`) decoders to `PID_SPECS` in `src/obd2_mcp/pids.py`.

### Stage 1B — Stationary KOEO Readiness Probe (`obd_probe_bidirectional_readiness`)
- Separate opt-in tool routed through `ActuatorGuard` (pauses watch loop, requires `SPEED == 0 km/h` **and** `RPM == 0` KOEO fail-closed, logs to the SQLite audit table).
- Enters only the matched ECU's declared `extended_session_cmd` and exits via `default_session_cmd` in `try/finally` (never sprays OEM-specific sessions like Chrysler `10 92` across unrelated makes).
- Restricts non-actuating `ReturnControlToECU` (`2F <DID> 00`) probing strictly to **UDS (`uds_can` / `uds_29bit`) ECUs at KOEO** using curated candidate DIDs from the matched profile only.
  - **Forbidden:** generic KWP2000 `30 <LID> 00` probing (on dialects such as Chrysler NGC4/GPEC2, subfunction `00` can command outputs OFF/0% rather than returning control) and Subaru SSM `B8` write-probing.
- **NRC Verdict Classification:**
  | Response | Classification |
  |---|---|
  | `0x6F` | `did_accepted_koeo` |
  | `0x31` (`requestOutOfRange`) | `unsupported_did` |
  | `0x11` (`serviceNotSupported`) | `service_unsupported` |
  | `0x33` (`securityAccessDenied`) | `blocked_requires_security_access` (permanently out of scope) |
  | `0x22` / `0x7E` / `0x7F` | `inconclusive_precondition` |
- Never promotes an actuator to `"status": "verified"`.

### Stage 2 — Curated Candidate Hypotheses
- Make/Platform Packs (`profiles/makes/*.json`) and community references (`FreeSSM`, `ddt4all`/`PyREN`, `OBDb` headers/PIDs) provide `"planned"` actuator candidates.
- Every `"planned"` candidate is treated strictly as an **unverified hypothesis** because trim options (e.g., NA vs. turbo, electric vs. clutch fan) and `cal_id` firmware revisions vary even within the same model year.

### Stage 3 — Supervised Live Verification & Out-of-Band Promotion
- Bounded `obd_verify_actuator_candidate(actuator_id, dry_run=True, confirm=False)` mode inside `ActuatorGuard`:
  - Accepts only `"planned"` entries with explicit, static-validated `control_cmd_template` + `release_cmd` (no `"TBD"`, no excluded services or chassis ECUs).
  - Enforces exact `cal_id` match for RAM-addressed protocols and tighter verification clamps (`duration_s <= 3`, conservative value caps, mandatory `dry_run=True` inspection first).
  - Persists a **verification receipt** in SQLite (`audit_id`, VIN prefix, `cal_id`, `actuator_id`, observed telemetry delta, `release_status == "ok"`).
- **Out-of-band human promotion gate:** No MCP tool may promote `"planned"` → `"verified"` (`obd_save_vehicle_profile` continues hard-rejecting `"status": "verified"`). Promotion happens only via a local CLI command run by the user (`uv run obd2-promote-actuator <profile_id> <actuator_id> --audit-id <id>`) or manual JSON edit, which verifies the SQLite receipt and writes `"status": "verified"` + `verified_cal_ids` onto `kind: "vehicle"` profiles only (never onto `kind: "make"` packs).

## Phased Diagnostic Tool Catalog

### Tier 1 — Core Powertrain & Emissions (v0.3 Initial Release)
| Tool | Primitive | `engine_state` | Paired `monitor_pids` | Finds / Health Signals |
|---|---|---|---|---|
| `obd_test_evap_purge(duty_pct, duration_s, confirm=False, dry_run=False)` | `io_control` | `running_idle` | `EVAP_VAPOR_PRESSURE`, `STFT_B1`, `STFT_B2`, `RPM` | Sticking/dead EVAP purge solenoid (`P0441`/hot-idle stalls); verifies vacuum pull and fuel-trim shift. |
| `obd_test_evap_vent(sealed=True, duration_s=15, confirm=False, dry_run=False)` | `io_control` | `koeo_only` / `any_stationary` | `EVAP_VAPOR_PRESSURE`, `MODULE_VOLTAGE` | Stuck-open or stuck-closed canister vent solenoid (`P0442`/`P0456`/`P0457`); confirms solenoid draw/seal response. |
| `obd_test_evap_seal(target_vacuum_kpa=-1.8, hold_s=15, confirm=False, dry_run=False)` | Composite / `routine_control` | `running_idle` | `EVAP_VAPOR_PRESSURE`, `EVAP_PURGE`, `RPM` | On-demand EVAP leak test without waiting for an OEM drive cycle. Fails closed if `EVAP_VAPOR_PRESSURE` is unreadable; computes leak decay (`Pa/s`) and verifies instant return to `0 Pa` when vent opens. |
| `obd_test_cooling_fan(speed="low", duration_s=8, confirm=False, dry_run=False)` | `io_control` | `any_stationary` | `MODULE_VOLTAGE`, `RPM`, `COOLANT_TEMP` | Dead fan relay, blown fuse, or failing fan motor; detects current draw via voltage sag. |
| `obd_test_idle_rpm(target_rpm, duration_s=10, confirm=False, dry_run=False)` | `io_control` | `running_idle` | `RPM`, `RELATIVE_THROTTLE`, `INTAKE_MAP`, `STFT_B1` | Throttle-body carbon buildup and idle recovery undershoot; park-only stepped RPM test. |
| `obd_test_throttle_sweep(duration_s=6, confirm=False, dry_run=False)` | `io_control` | `koeo_only` | `THROTTLE_POS`, `RELATIVE_THROTTLE` (plus dual-TPS if available) | Binding ETB butterfly, dead spots, or dual-TPS tracking divergence with `RPM == 0`. |
| `obd_test_injector_cut(cylinder, duration_s=3, confirm=False, dry_run=False)` | `io_control` | `running_warm_idle` | `RPM`, `INTAKE_MAP`, `STFT_B1`/`STFT_B2`, `O2`/`AF` | Single-cylinder contribution check (**fuel injector cut only, never spark**). |
| `obd_test_cylinder_balance(cylinders=None, cut_duration_s=2.5, recovery_s=5.0, confirm=False, dry_run=False)` | Composite (`injector_cut`) | `running_warm_idle` | `RPM`, `INTAKE_MAP`, `STFT_B1`/`STFT_B2`, `O2`/`AF` | Automated sequential cylinder power-balance sweep; computes per-cylinder `ΔRPM` and flags outlier weak cylinders (valve wear, low compression, clogged injector). |
| `obd_test_fuel_pump(duration_s=4, decay_watch_s=20, confirm=False, dry_run=False)` | `io_control` | `koeo_only` | `MODULE_VOLTAGE`, `FUEL_RAIL_PRESSURE` (if supported) | Weak pump, intermittent relay (e.g., TIPM), bad check valve, or leaking injector; measures voltage sag and prime/bleed-down rate. |

### Tier 2 — Expanded Engine, A/F, Valvetrain & Charging Health
| Tool | Primitive | `engine_state` | Paired `monitor_pids` | Finds / Health Signals |
|---|---|---|---|---|
| `obd_test_lambda_step(delta_pct=8, duration_s=4, confirm=False, dry_run=False)` | `io_control` | `running_warm_idle` | Upstream/downstream `O2`/`AF`, `CAT_TEMP_B1S1` | Separates true `P0420` catalyst depletion from sluggish upstream or biased downstream O2 sensors via response latency and damping lag. |
| `obd_test_o2_heater(sensor="B1S1", duration_s=5, confirm=False, dry_run=False)` | `io_control` | `koeo_only` | Heater current/status (if available), `MODULE_VOLTAGE` | Open/high-resistance heater elements (`P0030`–`P0057`), fuses, or ECU heater drivers. |
| `obd_test_egr(duty_pct=30, duration_s=5, confirm=False, dry_run=False)` | `io_control` | `running_warm_idle` | `INTAKE_MAP`, `MAF`, `RPM`, `EGR_ERROR` | Separates carbon-blocked EGR passages from dead valves (`P0401`/`P0402`/`P0404`). |
| `obd_test_secondary_air(duration_s=8, confirm=False, dry_run=False)` | `io_control` | `running_warm_idle` | Upstream `O2`/`AF`, `MODULE_VOLTAGE` | Seized SAI pumps or stuck combi/switching valves (`P0410`/`P0411`/`P2440`); checks for immediate lean swing. |
| `obd_test_vvt_solenoid(bank=1, duty_pct=30, duration_s=3, confirm=False, dry_run=False)` | `io_control` | `running_warm_idle` | Commanded vs. actual cam angle (enhanced PID), `RPM`, `INTAKE_MAP` | Sludged OCVs, low head oil pressure, sticking cam phasers, or i-AVLS faults (`P0011`–`P0028`). |
| `obd_test_intake_actuator(actuator_id, duration_s=5, confirm=False, dry_run=False)` | `io_control` | `koeo_only` | Actuator position feedback `%`/V | Seized IMRC/swirl/TGV flaps (`P2004`–`P2022`) or binding electronic turbo wastegate linkages. |
| `obd_test_alternator_control(target_voltage_v=14.4, duration_s=8, confirm=False, dry_run=False)` | `io_control` | `running_idle` | `MODULE_VOLTAGE`, `RPM`, `ENGINE_LOAD` | Failing smart/LIN regulator, slipping belt, or high-resistance B+/ground cables. Clamped `[12.8 V, 14.6 V]`; hard abort `> 15.2 V` or `< 11.5 V`. |
| `obd_test_ac_clutch(duration_s=6, confirm=False, dry_run=False)` | `io_control` | `running_idle` | `RPM`, `RELATIVE_THROTTLE`, `ENGINE_LOAD`, cooling fan | Bad A/C clutch coil/relay, pressure switch lockouts, or idle-load stall dips; measures RPM dip/recovery time. |
| `obd_test_thermal_actuator(actuator_id, duration_s=8, confirm=False, dry_run=False)` | `io_control` | `any_stationary` / `koeo_only` | Position feedback (if shutter), `MODULE_VOLTAGE`, `COOLANT_TEMP` | Stuck active grille shutters, dead auxiliary electric coolant pumps, or map-controlled thermostat heater faults. |
| `obd_test_injector_pulse(cylinder, pulse_ms=50, confirm=False, dry_run=False)` | `io_control` | `koeo_only` | `FUEL_RAIL_PRESSURE` (required) | Partially clogged injector vs. ignition/compression fault via `ΔPressure` comparison. Requires live `FUEL_RAIL_PRESSURE` + hard hydro-lock lockout (max 1 pulse/cylinder per cooldown window). |

### Tier 3 — KOEO Transmission Electrical, Low-Risk BCM & OEM Service `31` Routines
| Tool | Primitive | `engine_state` | Paired `monitor_pids` | Finds / Health Signals |
|---|---|---|---|---|
| `obd_test_trans_solenoid(solenoid_id, duration_s=2, confirm=False, dry_run=False)` | `io_control` | `koeo_only` (strictly) | Solenoid current/status, `MODULE_VOLTAGE` | Open/shorted shift, line-pressure, or TCC solenoid circuits (`P0750`–`P0770`). Zero hydraulic line pressure (`RPM == 0`) so clutches/gears cannot engage. |
| `obd_test_bcm_actuator(actuator_id, duration_s=5, confirm=False, dry_run=False)` | `io_control` | `any_stationary` | Position feedback (if HVAC door), `MODULE_VOLTAGE` | Low-risk comfort/indicator outputs only: HVAC blend-door sweep, cluster gauge/MIL bulb check, wiper/lamp relay. Never security, immobilizer, or chassis systems. |
| `obd_routine_relative_compression(confirm=False, dry_run=False)` | `routine_control` | `koeo_only` (user cranking) | ECU routine status/result | ECU-native per-cylinder relative compression `%` scores without pulling spark plugs. |
| `obd_routine_self_test(mode="koeo", confirm=False, dry_run=False)` | `routine_control` | `koeo_only` / `running_warm_idle` | Routine result DTCs | OEM KOEO/KOER on-demand self-test triggering the ECU's internal actuator sweep. |
| `obd_routine_throttle_relearn(confirm=False, dry_run=False)` | `routine_control` | `koeo_only` | `THROTTLE_POS`, `RELATIVE_THROTTLE`, routine status | ETB idle/min-max relearn after throttle body cleaning. |
| `obd_routine_reset_adaptives(confirm=False, dry_run=False)` | `routine_control` | `koeo_only` | Routine status | Resets learned KAM/fuel-trim/idle adaptives after a repair without clearing I/M readiness monitors like Mode `04`. |

## Standardized Tool Return Payload
Every bidirectional tool returns a consistent JSON structure:
```json
{
  "status": "ok",
  "actuator_id": "evap_purge_solenoid",
  "profile_id": "chrysler-200-2012-3.6l-pentastar",
  "dry_run": false,
  "applied_params": { "duty_pct": 30, "duration_s": 8 },
  "pre_flight": {
    "speed_kmh": 0,
    "rpm": 720,
    "coolant_c": 91.0,
    "module_voltage_v": 13.8
  },
  "health_metrics": {},
  "trace_session_id": 42,
  "audit_id": 7,
  "release_status": { "release_cmd": "ok", "default_session_cmd": "ok" },
  "notes": []
}
```
Possible `status` values: `"ok"`, `"dry_run"`, `"aborted"`, `"failed"`.

## Vehicle Profile `actuators` Schema Extensions
[`profiles/schema.json`](../../profiles/schema.json) extends `actuators[]` entries backwards-compatibly with optional fields to support all three primitives and closed-loop telemetry:
- `kind`: `"io_control" | "routine_control"`
- `engine_state`: adds `"running_warm_idle"` alongside `"koeo_only"`, `"running_idle"`, and `"any_stationary"`
- `routine_status_cmd`, `routine_stop_cmd`: Service `31` status polling (`31 03`) and abort/stop (`31 02`) commands
- `monitor_pids`: PIDs automatically sampled before, during, and after the test
- `required_sensors`: PIDs that must be readable pre-flight and during the test (fail-closed)
- `cooldown_s`: minimum cooldown window between repeated invocations (`0`–`600`)
- `min_coolant_c`, `max_coolant_c`, `min_voltage_v`, `max_voltage_v`: per-actuator pre-flight thermal/electrical bounds
- `safety_bounds`: live mid-test abort limits (`min_evap_vapor_kpa`, `max_voltage_v`, `min_rpm`, `max_rpm`, `max_pulses_per_session`)
- `verified_cal_ids`: calibration IDs on which the actuator has been live-verified (used for per-actuator pinning and separating ECM vs. TCM `cal_id`s)
