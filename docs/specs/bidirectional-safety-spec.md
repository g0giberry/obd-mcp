# Bidirectional Controls Safety Specification (`ActuatorGuard`, Planned v0.3)

Bidirectional actuator tests (KWP2000 Service `30` / UDS Service `2F` / Routine Control `31` / OEM active tests) command live vehicle hardware. This specification defines the mandatory defense-in-depth safety architecture that must be enforced **in code** before any actuator tool is enabled.

## Core Principles
1. **Allowlist only:** No arbitrary raw actuator writes. Every bidirectional command must come from a narrow, purpose-built MCP tool backed by a matched vehicle profile entry with `"status": "verified"`.
2. **Defense in depth:** Safety checks live inside `ActuatorGuard` in Python—never rely on LLM prompts alone.
3. **Fail closed:** If any required pre-flight sensor cannot be read, returns `NO DATA`, or falls outside safe bounds, **abort before opening an extended diagnostic session**.
4. **Fail-safe to ECU control:** Loss of connection, timeout, watchdog trigger, or exception must return control to the ECU immediately.

## Permanent Exclusions
The following capabilities are permanently out of scope and must **never** be exposed as MCP tools or accepted in profile `actuators`:
- Safety-critical chassis systems: **ABS/brakes**, **SRS/airbags**, and **electric power steering (EPS)**.
- **Immobilizer, key programming, or security-access writes** (Service `27`).
- **ECU flashing or reprogramming** (Services `34`, `36`, `37`).
- **Arbitrary raw actuator commands** (generic Service `2F`/`30`/`31` passthrough).
- **Ignition/spark cut tests:** Cylinder power-balance tests must cut the **fuel injector** only, never ignition spark (cutting spark dumps unburned fuel into a hot catalytic converter and risks catalyst damage).
- **Any test while the vehicle is moving** (`SPEED != 0 km/h`).

## Mandatory Pre-Flight Interlocks
Before opening an extended diagnostic session, `ActuatorGuard` must verify:
1. **Explicit approval:** `confirm is True` for the specific test and target value (bypassed only when `dry_run=True`).
2. **Verified profile & exact calibration matching:**
   - The connected vehicle matches a profile with an actuator entry marked `"status": "verified"`.
   - For **RAM-addressed protocols** (such as Subaru SSM-over-CAN), an **exact `cal_id` match** is mandatory because memory addresses can shift across ROM revisions.
   - `obd_save_vehicle_profile` enforces in code that automated onboarding can never save an actuator with `"status": "verified"`.
3. **Stationary check (fail-closed):** Live `SPEED` (`010D`) reads `0 km/h`. If speed cannot be read, **abort**.
4. **Engine-state gate:** Live `RPM` (`010C`) satisfies the actuator's `engine_state`:
   - `koeo_only`: requires `RPM == 0` (e.g., throttle sweep, fuel pump prime, EVAP vent seal).
   - `running_idle`: requires `400 <= RPM <= 1200` (e.g., EVAP purge step, idle RPM step, single-cylinder injector cut).
   - `any_stationary`: any RPM while `SPEED == 0` (e.g., cooling fan relay).
5. **Thermal & electrical sanity bounds:**
   - Default abort if `COOLANT_TEMP` (`0105`) `> 110 °C` (configurable per actuator).
   - Default abort if `MODULE_VOLTAGE` (`0142` or `ATRV`) `< 11.5 V` (configurable per actuator).
6. **Hard parameter & duration clamps:**
   - Requested target value is clamped to `[min_value, max_value]` (e.g., EVAP purge capped at `60%`, idle step capped at `2000 rpm`).
   - Duration is clamped to `[1, min(max_duration_s, 30)]`.
7. **Per-actuator cooldown:** Enforce a minimum cooldown window between repeated invocations of the same actuator (preventing relay hammering, solenoid overheating, or catalyst stress).
8. **Dry-run mode (`dry_run=True`):** Execute every interlock, profile lookup, and parameter clamp, then return the exact command sequence that *would* be sent without transmitting any control frames.

## Session Lifecycle, Dead-Man's Switch & Mid-Test Watchdog
1. **Pause background polling:** Stop or pause any active rolling watch loop before acquiring `OBDClient._io_lock`, so no interleaved reads disturb the active session.
   - Remember repository thread-safety rule: never hold `_io_lock` across `time.sleep` or `Event.wait`.
2. **Pre-test baseline:** Capture a brief baseline snapshot (e.g., ~2s of relevant PIDs) before entering the extended session.
3. **Enter extended session:** Switch header via `_target_ecu(tx_header, rx_header, ...)` and send `extended_session_cmd` (e.g., Chrysler `10 92` or UDS `10 03`).
4. **Heartbeat failsafe (dead-man's switch):** Send `tester_present_cmd` (`3E` / `3E 00`) every ~1.5–2.0s while the control is active. Even if Bluetooth drops, the process crashes, or the adapter is unplugged, standard KWP2000/UDS ECUs cancel active overrides automatically within ~3–5s when TesterPresent stops.
5. **Live mid-test abort watchdog:** While polling sensors during the active window:
   - If `SPEED > 0 km/h` (vehicle begins moving), **immediately release and abort**.
   - If `RPM` drops/spikes outside safe bounds for the test's `engine_state`, **immediately release and abort**.
   - If `MODULE_VOLTAGE` falls below the floor threshold, **immediately release and abort**.
6. **Guaranteed cleanup (`try / finally`):**
   - Send `release_cmd` (Return Control to ECU).
   - Send `default_session_cmd` (`10 81` or `10 01`).
   - Restore broadcast header (`ATSH 7DF` for 11-bit; `ATCP <prio>` + `ATSH <addr>` defaulting to `18DB33F1` for 29-bit) and clear `ATCRA` if set.

## Planned Whitelisted Tools (v0.3)
- `obd_test_evap_purge(duty_pct, duration_s, confirm=False, dry_run=False)`
- `obd_test_evap_vent(sealed=True, duration_s=15, confirm=False, dry_run=False)`
- `obd_test_cooling_fan(speed="low", duration_s=8, confirm=False, dry_run=False)`
- `obd_test_idle_rpm(target_rpm, duration_s=10, confirm=False, dry_run=False)`
- `obd_test_throttle_sweep(duration_s=6, confirm=False, dry_run=False)`
- `obd_test_injector_cut(cylinder, duration_s=3, confirm=False, dry_run=False)` *(fuel injector only, never spark)*

## SQLite Audit Logging
Every invocation (`allowed`, `dry_run`, `aborted`, or `failed`) must record an audit entry in SQLite containing:
- Timestamp, VIN, `cal_id`, profile ID, and actuator ID
- Requested vs. clamped parameters and duration
- Pre-flight sensor snapshot (`SPEED`, `RPM`, `COOLANT_TEMP`, `MODULE_VOLTAGE`)
- Outcome (`ok` | `dry_run` | `aborted` | `failed`) and abort reason (if any)
- Release confirmation status (`release_cmd` / `default_session_cmd` result)
- Paired before/during/after trace `session_id` (when a trace was captured)
