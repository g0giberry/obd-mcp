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
1. **Explicit approval & dual-path host-side opt-in:**
   - Live actuation (`dry_run=False` on Tier 1–3 tools and Stage 3 `obd_verify_actuator_candidate`) requires `confirm is True` for the specific test and target value **and** a host-side opt-in via **either**:
     - `OBD2_ALLOW_BIDIRECTIONAL=1` in the MCP server environment, **or**
     - `~/.config/obd2-mcp/safety.json` containing `"allow_bidirectional": true` (with an optional `"expires_at"` Unix epoch TTL), **hot-reloaded on every call** so no MCP server restart is needed.
   - `safety.json` is written strictly out-of-band by the local human CLI (`uv run obd2-bidirectional enable [--for <duration>]`, `disable`, `status`) — never writable by any MCP tool.
   - When blocked by the host gate, the tool returns `status: "aborted"` with the exact `uv run obd2-bidirectional enable` one-liner and suggests retrying with `dry_run=True`.
   - `dry_run=True` is **always** allowed without host opt-in or `confirm=True`.
   - Stage 1B (`obd_probe_bidirectional_readiness`) requires `confirm=True` only (no host opt-in gate).
2. **Verified profile, mandatory per-ECU calibration pinning & strict command/ECU allowlist:**
   - The connected vehicle matches a profile with an actuator entry marked `"status": "verified"`.
   - **Mandatory per-ECU `verified_cal_ids` pinning:** Every `"status": "verified"` actuator must define a non-empty `verified_cal_ids` list, matched specifically against the target ECU's `cal_id` via per-ECU `rx_header` caching (`OBDClient._cached_cal_ids_by_rx`, separating ECM vs. TCM `cal_id`s). If the target ECU's `cal_id` cannot be read or does not match `verified_cal_ids`, **fail closed and abort**.
   - `obd_save_vehicle_profile` enforces in code that automated onboarding can never save an actuator with `"status": "verified"`.
   - **Strict per-field static command allowlist** (enforced in both `save_profile()` and `ActuatorGuard`, rejecting `AT`/`ST` adapter commands and all other services):
     - `kind: "io_control"` (default when omitted): `control_cmd_template` and `release_cmd` must start with `2F` or `30`.
     - `kind: "routine_control"`: `control_cmd_template` must start with `31 01`, `routine_status_cmd` with `31 03`, and `routine_stop_cmd` with `31 02`.
     - `session_cmd` (and `ecus.*.extended_session_cmd`): must start with `10` using a non-programming subfunction (explicitly rejecting `10 02` programming session). Precedence is `actuator.session_cmd` → `ecus.<ecu>.extended_session_cmd`.
   - **Static ABS/SRS/EPS ECU exclusion:** Reject any actuator whose `ecu` key matches chassis-safety tokens (`abs`, `esp`, `esc`, `ebcm`, `srs`, `airbag`, `rcm`, `orc`, `sdm`, `eps`, `pscm`, `ehps`, `brake`, `steer`).
   - **Non-loopback TCP host validation:** `TCPTransport` exposes a normalized `host` attribute (stripping `[...]` brackets around IPv6 addresses). `ActuatorGuard` allows `tcp` actuation **only** when `host == "localhost"` or `ipaddress.ip_address(host).is_loopback` (blocking LAN, Wi-Fi, WAN IPs, and non-literal hostnames).
   - *Prerequisite status:* `"10"` (`DiagnosticSessionControl`) is already in `_WRITE_SERVICE_PREFIXES` in `src/obd2_mcp/elm327.py` (shipped in `777fed0`). Remaining pre-v0.3 prerequisites: static actuator command allowlist/ECU check in `save_profile`, normalized `TCPTransport.host` + loopback check, per-ECU `_cached_cal_ids_by_rx` caching, and Mode `01` PIDs `0x12`, `0x22`, `0x23`.
3. **Stationary check (fail-closed):** Live `SPEED` (`010D`) reads `0 km/h`. If speed cannot be read, **abort**.
4. **Engine-state gate:** Live `RPM` (`010C`) — and `COOLANT_TEMP` (`0105`) where required — satisfies the actuator's `engine_state`:
   - `koeo_only`: requires `RPM == 0` (e.g., throttle sweep, fuel pump prime, EVAP vent seal, KOEO injector pulse, KOEO transmission solenoid click).
   - `koeo_crank`: pre-flight requires `RPM == 0` and pre-flight `min_voltage_v` (default `11.5 V`); during the active window, allows cranking `0 <= RPM <= 500` (or `safety_bounds.max_rpm`) and a cranking voltage floor `safety_bounds.min_voltage_v` (default `9.0 V`) — used for `obd_routine_relative_compression`.
   - `running_idle`: requires `400 <= RPM <= 1200` (e.g., EVAP purge step, idle RPM step, alternator voltage step, A/C clutch).
   - `running_warm_idle`: requires `400 <= RPM <= 1200` **and** `COOLANT_TEMP >= min_coolant_c` (default `70 °C`) (e.g., injector cut / cylinder balance, lambda step, EGR step, secondary air, VVT solenoid).
   - `any_stationary`: any RPM while `SPEED == 0` (e.g., cooling fan relay, low-risk BCM outputs).
   - When a verified gear-position enhanced PID is available for `running_idle` / `running_warm_idle` tests, verify the transmission is in Park or Neutral.
5. **Thermal, electrical & closed-loop sensor sanity bounds:**
   - Default pre-flight abort if `COOLANT_TEMP` (`0105`) `> 110 °C` (configurable per actuator via `max_coolant_c`; minimum via `min_coolant_c`).
   - Default pre-flight abort if `MODULE_VOLTAGE` (`0142`, falling back to `ATRV` when `0x42` is unsupported) `< 11.5 V` (configurable per actuator via pre-flight `min_voltage_v` / `max_voltage_v`). Mid-test voltage watchdogs use `safety_bounds.min_voltage_v` / `safety_bounds.max_voltage_v` separately.
   - **Unit normalization:** `EVAP_VAPOR_PRESSURE` (`0x32`) decodes in **Pascals (`Pa`)** in `src/obd2_mcp/pids.py`; `ActuatorGuard` must convert `Pa / 1000.0 → kPa` before comparing against `safety_bounds.min_evap_vapor_kpa` and `target_vacuum_kpa`.
   - **Closed-loop sensor fail-closed:** Every sensor listed in `required_sensors` must return a valid live reading pre-flight (e.g., `EVAP_VAPOR_PRESSURE` for EVAP vacuum pull-down, `FUEL_RAIL_PRESSURE` resolved via logical alias for KOEO injector pulse, `MODULE_VOLTAGE` for alternator step).
6. **Hard parameter & active-window duration clamps:**
   - Requested target value is clamped to `[min_value, max_value]` (e.g., EVAP purge capped at `60%`, idle step capped at `2000 rpm`, alternator setpoint clamped to `[12.8 V, 14.6 V]`).
   - Duration is clamped to `[1, min(max_duration_s, 30)]`. `max_duration_s` and the `30 s` hard cap apply strictly to the **active actuation window**, not passive baseline, recovery, or fuel-pump `decay_watch_s` observation tails.
   - **Hydro-lock lockout (KOEO injector pulse):** Enforce a hard millisecond pulse-width cap and `safety_bounds.max_pulses_per_session` per cylinder (default `1`) with a mandatory cooldown lockout.
7. **Per-actuator cooldown:** Enforce a minimum cooldown window (`cooldown_s`) between repeated invocations of the same actuator (preventing relay hammering, solenoid overheating, or catalyst stress).
8. **Dry-run mode (`dry_run=True`):** Execute every interlock (except host opt-in and `confirm=True`), profile lookup, Cal-ID check, and parameter clamp, then return the exact command sequence that *would* be sent without transmitting any control frames.

## Session Lifecycle, Dead-Man's Switch & Mid-Test Watchdog
1. **Stop active rolling watch:** Cleanly stop any active rolling watch loop via `stop_watch()` before entering an extended session, and report `"watch_stopped": true` in the return payload (no auto-resume; user/agent restarts if desired).
   - Remember repository thread-safety rule: never hold `OBDClient._io_lock` across `time.sleep` or `Event.wait`.
2. **Pre-test baseline:** Capture a brief baseline snapshot (e.g., ~2s of relevant PIDs) before entering the extended session.
3. **Enter extended session:** Switch header via `_target_ecu(tx_header, rx_header, ...)` and send `extended_session_cmd` (e.g., Chrysler `10 92` or UDS `10 03`).
4. **Single serialized control loop & heartbeat failsafe (dead-man's switch):**
   - `ActuatorGuard` executes a **single serialized loop** that acquires `OBDClient._io_lock` per frame exchange (never across sleeps/waits), interleaving `tester_present_cmd` (`3E` / `3E 00`) every `<= 1.5 s` with watchdog and `monitor_pids` polling.
   - Even if Bluetooth drops, the process crashes, or the adapter is unplugged, standard KWP2000/UDS ECUs cancel active overrides automatically within ~3–5s when TesterPresent stops. v0.3 `io_control` requires this ECU-side auto-revert; RAM-write protocols without hardware timeout (e.g., Subaru SSM `B8`) are excluded from running v0.3 tests.
   - **Header & bus policy during active tests:**
     - When target ECU != ECM/PCM on HS-CAN, explicitly set the target ECU's TX/RX header before each `3E`/control/release frame and switch to broadcast `7DF` (or ECM header) for HS-CAN Mode `01` watchdog queries.
     - For secondary-bus ECUs (`ms_can` / `sw_can` via `STP 53` / `STP 61`), **mid-test bus toggling is prohibited** (calling `ATSP0` mid-session resets the bus and drops the session). Allow `ms_can`/`sw_can` actuators only with pre-flight HS-CAN `SPEED == 0` verification and `koeo_only` (or `any_stationary` with `ATRV` voltage-only mid-test watchdog), restoring `ATSP0` + broadcast header in `finally`.
5. **Live mid-test abort watchdog:** While polling sensors during the active window:
   - If `SPEED > 0 km/h` (vehicle begins moving), **immediately release and abort**.
   - If `RPM` drops/spikes outside safe bounds for the test's `engine_state` (including `0 <= RPM <= 500` for `koeo_crank`, or `safety_bounds.min_rpm` / `safety_bounds.max_rpm`), **immediately release and abort**.
   - If `MODULE_VOLTAGE` falls below `safety_bounds.min_voltage_v` (default `11.5 V`; `9.0 V` for `koeo_crank`) or exceeds `safety_bounds.max_voltage_v` (e.g., `<= 15.2 V` for alternator control), **immediately release and abort**.
   - If `EVAP_VAPOR_PRESSURE` (converted from `Pa` to `kPa`) drops below `safety_bounds.min_evap_vapor_kpa`, **immediately release and abort**.
6. **Guaranteed cleanup (`try / finally`):**
   - Send `release_cmd` (Return Control to ECU) or `routine_stop_cmd` (`31 02`) if a Service `31` routine is active.
   - Send `default_session_cmd` (`10 81` or `10 01`).
   - Restore broadcast header (`ATSH 7DF` for 11-bit; `ATCP <prio>` + `ATSH <addr>` defaulting to `18DB33F1` for 29-bit), restore `ATSP0` if on a secondary bus, and clear `ATCRA` if set.

### Service `31` Routine Control Lifecycle
For `kind: "routine_control"` entries:
1. Execute the same pre-flight interlocks and enter the extended session.
2. Send `control_cmd_template` (`31 01 <routine_id>`) to start the routine.
3. Poll `routine_status_cmd` (`31 03 <routine_id>`) while maintaining `TesterPresent` (`3E`) and enforcing the live watchdog and hard timeout.
4. On abort, timeout, or exception, send `routine_stop_cmd` (`31 02 <routine_id>`) in `finally`, then exit to default session and restore broadcast headers.

### Discovery & Verification Boundaries
The following two tightly-bounded `ActuatorGuard` modes are the **only** exceptions to Core Principle #1's `"status": "verified"` execution requirement:
1. **Stage 1B non-actuating readiness probe (`obd_probe_bidirectional_readiness(ecu=None, profile_id=None, confirm=False)`):** Requires `confirm=True` only (no host opt-in gate). Strictly KOEO (`SPEED == 0 km/h` and `RPM == 0`), stops any active rolling watch, uses only the matched ECU's declared `extended_session_cmd`/`default_session_cmd` with `try/finally` restoration, extracts DIDs from `2F <DID>` in `control_cmd_template` or `release_cmd` on curated profile candidates (including `make_fallback`), sends UDS `2F <DID> 00` only (never generic KWP2000 `30 <LID> 00`, never `31`, never SSM `B8`), logs to `actuator_audit`, and never promotes an actuator to `"verified"`.
2. **Stage 3 supervised candidate verification (`obd_verify_actuator_candidate(actuator_id, value=None, duration_s=2.0, dry_run=True, confirm=False, profile_id=None)`):** Accepts only `"planned"` entries passing the strict static command/ECU allowlist, requires dual-path host opt-in when `dry_run=False`, enforces stricter clamps (`duration_s <= 3`, conservative value caps), enforces **mandatory prior `dry_run=True` inspection in code** (requires a `dry_run` row in `actuator_audit` for the same `(profile_id, actuator_id, cal_id)` within the last `30 min`), records a SQLite verification receipt, and never modifies profile files. Promotion to `"verified"` (with `verified_cal_ids`) is strictly out-of-band by the human (`uv run obd2-promote-actuator` or manual JSON edit on `kind: "vehicle"` profiles only).

## Governed Tool Catalog
The whitelisted MCP tools, execution primitives, closed-loop telemetry pairings, and rollout tiers governed by this safety contract are defined in [`docs/specs/bidirectional-diagnostics-spec.md`](bidirectional-diagnostics-spec.md).

## SQLite Audit Logging
Every invocation (`ok`, `dry_run`, `aborted`, or `failed`) must record a row in SQLite table `actuator_audit` (default `~/.local/share/obd2-mcp/history.db`, honoring `OBD2_DB_PATH`):
```sql
CREATE TABLE IF NOT EXISTS actuator_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    vin TEXT,
    cal_id TEXT,
    ecu TEXT,
    profile_id TEXT,
    actuator_id TEXT NOT NULL,
    kind TEXT,
    mode TEXT NOT NULL,            -- 'execute' | 'dry_run' | 'probe_1b' | 'verify_3'
    requested_params_json TEXT NOT NULL,
    applied_params_json TEXT NOT NULL,
    pre_flight_json TEXT NOT NULL,
    outcome TEXT NOT NULL,         -- 'ok' | 'dry_run' | 'aborted' | 'failed'
    abort_reason TEXT,
    release_status_json TEXT,
    telemetry_delta_json TEXT,
    trace_session_id INTEGER,
    FOREIGN KEY(trace_session_id) REFERENCES sessions(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_actuator_audit_lookup
    ON actuator_audit(profile_id, actuator_id, cal_id, created_at);
```
- **VIN privacy alignment:** Per [`docs/specs/privacy-and-pii-guard-spec.md`](privacy-and-pii-guard-spec.md), exact VINs are persisted locally in SQLite while all MCP tool outputs (including `obd_list_actuator_audits` and `obd_get_actuator_audit`) are masked via `_finalize()` when `OBD2_MASK_VIN` is enabled.
- **Read-only audit tools:** `obd_list_actuator_audits(limit=20, actuator_id=None, outcome=None)` and `obd_get_actuator_audit(audit_id)` expose saved audit records and receipts without allowing edits.
