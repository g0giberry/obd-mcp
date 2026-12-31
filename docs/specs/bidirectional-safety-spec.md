# Bidirectional Controls Safety Specification (`ActuatorGuard`, Planned v0.3)

Bidirectional actuator tests (KWP2000 Service `30` / UDS Service `2F` / Routine Control `31`) command live vehicle hardware. This specification defines the mandatory safety architecture that must be enforced **in code** before any actuator tool is enabled.

## Core Principles
1. **Whitelist only:** No arbitrary raw actuator writes. Every bidirectional command must come from a matched vehicle profile entry with `"status": "verified"`.
2. **Defense in depth:** Safety checks live inside `ActuatorGuard` in Python—never rely on LLM prompts alone.
3. **Fail-safe to ECU control:** Loss of connection, timeout, or exception must return control to the ECU immediately.

## Mandatory Pre-Flight Interlocks
Before opening an extended diagnostic session, `ActuatorGuard` must verify:
1. `confirm is True` (explicit user approval for the specific test).
2. Active vehicle profile matches the connected vehicle (`cal_id` or `vin_prefix`), and the requested actuator has `"status": "verified"`.
3. Live `SPEED` (`010D`) reads `0 km/h`. If speed cannot be read, **abort**.
4. Live `RPM` (`010C`) satisfies the actuator's `engine_state`:
   - `koeo_only`: requires `RPM == 0`
   - `running_idle`: requires `400 <= RPM <= 1200`
   - `any_stationary`: any RPM while `SPEED == 0`
5. Requested target value is clamped to `[min_value, max_value]`, and duration is clamped to `[1, min(max_duration_s, 30)]`.

## Session Lifecycle & Heartbeat Failsafe
1. Acquire `OBDClient._io_lock` and pause any active rolling watch loop (or route test telemetry through the guard).
2. Capture a brief **pre-test baseline** snapshot (e.g., 2s of relevant PIDs).
3. Switch header (`ATSH <tx_header>`) and enter `extended_session_cmd` (e.g., Chrysler `10 92` or UDS `10 03`).
4. Send the control command while a heartbeat sends `tester_present_cmd` (`3E` / `3E 00`) every ~1.5–2.0s.
5. **Guaranteed cleanup (`finally` block):**
   - Send `release_cmd` (Return Control to ECU).
   - Send `default_session_cmd` (`10 81` or `10 01`).
   - Restore broadcast header (`ATSH 7DF`).
   - Even if Bluetooth drops mid-test, Chrysler/UDS ECUs cancel active overrides automatically within ~3–5s when `3E` TesterPresent stops.

## Audit Logging
Every invocation (allowed or aborted) must record an audit entry in SQLite containing: timestamp, VIN, profile ID, actuator ID, clamped parameters, pre-flight sensor snapshot, outcome, release status, and any recorded trace `session_id`.
