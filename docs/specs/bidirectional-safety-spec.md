# Bidirectional Controls Safety Specification (`ActuatorGuard`, Planned v0.3)

Bidirectional actuator tests (KWP2000 Service `30` / UDS Service `2F` / Routine Control `31` / OEM active tests) command live vehicle hardware. This specification defines the mandatory defense-in-depth safety architecture (`ActuatorGuard`) that must be enforced **in code** before any actuator tool is enabled.

For the whitelisted MCP tool catalog, execution primitives, closed-loop health metrics, and profile schema extensions governed by this safety contract, see [`docs/specs/bidirectional-diagnostics-spec.md`](bidirectional-diagnostics-spec.md).

## Core Principles
1. **Allowlist only:** No arbitrary raw actuator writes. Every bidirectional command must come from a narrow, purpose-built MCP tool backed by a matched vehicle profile entry with `"status": "verified"`.
2. **Defense in depth:** Safety checks live inside `ActuatorGuard` in Python—never rely on LLM prompts alone.
3. **Fail closed:** If any required pre-flight sensor cannot be read, returns `NO DATA`, or falls outside safe bounds, **abort before opening an extended diagnostic session**.
4. **Fail-safe to ECU control:** Loss of connection, timeout, watchdog trigger, or exception must return control to the ECU immediately.

![v0.3 Bidirectional Safety Architecture](../diagrams/bidirectional-safety-architecture.drawio.svg)

## Permanent Exclusions
The following capabilities are permanently out of scope and must **never** be exposed as MCP tools or accepted in profile `actuators`:
- Safety-critical chassis systems: **ABS/brakes**, **SRS/airbags**, and **electric power steering (EPS)**.
- **Immobilizer, key programming, or security-access writes** (Service `27`).
- **ECU flashing or reprogramming** (Services `34`, `36`, `37`).
- **Arbitrary raw actuator commands** (generic Service `2F`/`30`/`31` passthrough).
- **Ignition/spark cut tests:** Cylinder power-balance tests must cut the **fuel injector** only, never ignition spark (cutting spark dumps unburned fuel into a hot catalytic converter and risks catalyst damage).
- **Running-engine transmission hydraulic/gear actuation:** Transmission solenoid checks are restricted strictly to `koeo_only` electrical click/current verification with `RPM == 0` (zero hydraulic line pressure).
- **Stationary DPF regeneration:** Exhaust reaches ~600 °C+ during forced regeneration, creating a severe fire hazard.
- **Ignition timing advance overrides:** Risk of knock/detonation and engine damage.
- **Blind or brute-force actuator scanning:** Never sweep or iterate unknown Service `2F`, `30`, `31`, `3D`, or `B8` DIDs, LIDs, Routine IDs, or RAM write addresses on a live vehicle.
- **Remote non-loopback TCP actuation:** `ActuatorGuard` must refuse bidirectional actuation over non-loopback `tcp` transports so physical operator presence at the vehicle is preserved.
- **Any test while the vehicle is moving** (`SPEED != 0 km/h`).

## Mandatory Pre-Flight Interlocks
Before opening an extended diagnostic session, `ActuatorGuard` must verify:
1. **Explicit approval:** `confirm is True` for the specific test and target value (bypassed only when `dry_run=True`).
2. **Verified profile & exact calibration matching:**
   - The connected vehicle matches a profile with an actuator entry marked `"status": "verified"`.
   - For **RAM-addressed protocols** (such as Subaru SSM-over-CAN) and whenever `verified_cal_ids` is present on an actuator entry, an **exact per-actuator `cal_id` match** is mandatory (preventing address shifts across ROM revisions and separating ECM vs. TCM `cal_id`s).
   - `obd_save_vehicle_profile` enforces in code that automated onboarding can never save an actuator with `"status": "verified"`, and statically rejects `actuators` entries referencing excluded services (`04`, `10`, `11`, `27`, `34`, `36`, `37`) or ABS/SRS/EPS ECUs.
   - *v0.3 prerequisite:* Add `"10"` (`DiagnosticSessionControl`) to `_WRITE_SERVICE_PREFIXES` in `src/obd2_mcp/elm327.py` so read-only paths cannot enter programming or extended diagnostic sessions.
3. **Stationary check (fail-closed):** Live `SPEED` (`010D`) reads `0 km/h`. If speed cannot be read, **abort**.
4. **Engine-state gate:** Live `RPM` (`010C`) — and `COOLANT_TEMP` (`0105`) where required — satisfies the actuator's `engine_state`:
   - `koeo_only`: requires `RPM == 0` (e.g., throttle sweep, fuel pump prime, EVAP vent seal, KOEO injector pulse, KOEO transmission solenoid click).
   - `running_idle`: requires `400 <= RPM <= 1200` (e.g., EVAP purge step, idle RPM step, alternator voltage step, A/C clutch).
   - `running_warm_idle`: requires `400 <= RPM <= 1200` **and** `COOLANT_TEMP >= min_coolant_c` (default `70 °C`) (e.g., injector cut / cylinder balance, lambda step, EGR step, secondary air, VVT solenoid).
   - `any_stationary`: any RPM while `SPEED == 0` (e.g., cooling fan relay, low-risk BCM outputs).
   - When a verified gear-position enhanced PID is available for `running_idle` / `running_warm_idle` tests, verify the transmission is in Park or Neutral.
5. **Thermal, electrical & closed-loop sensor sanity bounds:**
   - Default abort if `COOLANT_TEMP` (`0105`) `> 110 °C` (configurable per actuator via `max_coolant_c`; minimum via `min_coolant_c`).
   - Default abort if `MODULE_VOLTAGE` (`0142` or `ATRV`) `< 11.5 V` (configurable per actuator via `min_voltage_v` / `max_voltage_v`).
   - **Closed-loop sensor fail-closed:** Every sensor listed in `required_sensors` must return a valid live reading pre-flight (e.g., `EVAP_VAPOR_PRESSURE` for EVAP vacuum pull-down, `FUEL_RAIL_PRESSURE` for KOEO injector pulse, `MODULE_VOLTAGE` for alternator step).
6. **Hard parameter & duration clamps:**
   - Requested target value is clamped to `[min_value, max_value]` (e.g., EVAP purge capped at `60%`, idle step capped at `2000 rpm`, alternator setpoint clamped to `[12.8 V, 14.6 V]`).
   - Duration is clamped to `[1, min(max_duration_s, 30)]`.
   - **Hydro-lock lockout (KOEO injector pulse):** Enforce a hard millisecond pulse-width cap and `safety_bounds.max_pulses_per_session` per cylinder (default `1`) with a mandatory cooldown lockout.
7. **Per-actuator cooldown:** Enforce a minimum cooldown window (`cooldown_s`) between repeated invocations of the same actuator (preventing relay hammering, solenoid overheating, or catalyst stress).
8. **Dry-run mode (`dry_run=True`):** Execute every interlock, profile lookup, and parameter clamp, then return the exact command sequence that *would* be sent without transmitting any control frames.

## Session Lifecycle, Dead-Man's Switch & Mid-Test Watchdog
1. **Pause background polling:** Stop or pause any active rolling watch loop before acquiring `OBDClient._io_lock`, so no interleaved reads disturb the active session.
   - Remember repository thread-safety rule: never hold `_io_lock` across `time.sleep` or `Event.wait`.
2. **Pre-test baseline:** Capture a brief baseline snapshot (e.g., ~2s of relevant PIDs) before entering the extended session.
3. **Enter extended session:** Switch header via `_target_ecu(tx_header, rx_header, ...)` and send `extended_session_cmd` (e.g., Chrysler `10 92` or UDS `10 03`).
4. **Heartbeat failsafe (dead-man's switch):** Send `tester_present_cmd` (`3E` / `3E 00`) every ~1.5–2.0s while the control is active. Even if Bluetooth drops, the process crashes, or the adapter is unplugged, standard KWP2000/UDS ECUs cancel active overrides automatically within ~3–5s when TesterPresent stops. v0.3 `io_control` requires this ECU-side auto-revert; RAM-write protocols without hardware timeout (e.g., Subaru SSM `B8`) are excluded from running v0.3 tests.
5. **Live mid-test abort watchdog:** While polling sensors during the active window:
   - If `SPEED > 0 km/h` (vehicle begins moving), **immediately release and abort**.
   - If `RPM` drops/spikes outside safe bounds for the test's `engine_state` (or `safety_bounds.min_rpm` / `safety_bounds.max_rpm`), **immediately release and abort**.
   - If `MODULE_VOLTAGE` falls below `min_voltage_v` (or exceeds `safety_bounds.max_voltage_v`, e.g., `<= 15.2 V` for alternator control), **immediately release and abort**.
   - If `EVAP_VAPOR_PRESSURE` drops below `safety_bounds.min_evap_vapor_kpa`, **immediately release and abort**.
6. **Guaranteed cleanup (`try / finally`):**
   - Send `release_cmd` (Return Control to ECU) or `routine_stop_cmd` (`31 02`) if a Service `31` routine is active.
   - Send `default_session_cmd` (`10 81` or `10 01`).
   - Restore broadcast header (`ATSH 7DF` for 11-bit; `ATCP <prio>` + `ATSH <addr>` defaulting to `18DB33F1` for 29-bit) and clear `ATCRA` if set.

### Service `31` Routine Control Lifecycle
For `kind: "routine_control"` entries:
1. Execute the same pre-flight interlocks and enter the extended session.
2. Send `control_cmd_template` (`31 01 <routine_id>`) to start the routine.
3. Poll `routine_status_cmd` (`31 03 <routine_id>`) while maintaining `TesterPresent` (`3E`) and enforcing the live watchdog and hard timeout.
4. On abort, timeout, or exception, send `routine_stop_cmd` (`31 02 <routine_id>`) in `finally`, then exit to default session and restore broadcast headers.

### Discovery & Verification Boundaries
The following two tightly-bounded `ActuatorGuard` modes are the **only** exceptions to Core Principle #1's `"status": "verified"` execution requirement:
1. **Stage 1B non-actuating readiness probe (`obd_probe_bidirectional_readiness`):** Strictly KOEO (`SPEED == 0 km/h` and `RPM == 0`), pauses rolling watch, uses only the matched ECU's declared `extended_session_cmd`/`default_session_cmd` with `try/finally` restoration, sends UDS `2F <DID> 00` only on curated profile candidates (never generic KWP2000 `30 <LID> 00`, never `31`, never SSM `B8`), logs to SQLite, and never promotes an actuator to `"verified"`.
2. **Stage 3 supervised candidate verification (`obd_verify_actuator_candidate`):** Accepts only `"planned"` entries passing static command/ECU exclusion checks, enforces stricter duration/value clamps (`duration_s <= 3`, mandatory `dry_run=True` first), records an SQLite verification receipt, and never modifies profile files. Promotion to `"verified"` (with `verified_cal_ids`) is strictly out-of-band by the human (local CLI `obd2-promote-actuator` or manual JSON edit on `kind: "vehicle"` profiles only).

## Governed Tool Catalog
The whitelisted MCP tools, execution primitives, closed-loop telemetry pairings, and rollout tiers governed by this safety contract are defined in [`docs/specs/bidirectional-diagnostics-spec.md`](bidirectional-diagnostics-spec.md).

## SQLite Audit Logging
Every invocation (`allowed`, `dry_run`, `aborted`, or `failed`) must record an audit entry in SQLite containing:
- Timestamp, VIN, `cal_id`, profile ID, actuator ID, and primitive `kind` (`io_control` | `routine_control`)
- Requested vs. clamped parameters and duration
- Pre-flight sensor snapshot (`SPEED`, `RPM`, `COOLANT_TEMP`, `MODULE_VOLTAGE`)
- Outcome (`ok` | `dry_run` | `aborted` | `failed`) and abort reason (if any)
- Release confirmation status (`release_cmd` / `default_session_cmd` result)
- Paired before/during/after trace `session_id` (when a trace was captured)
