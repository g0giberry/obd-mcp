"""FastMCP stdio server exposing OBD-II vehicle diagnostics tools."""

from __future__ import annotations

import logging
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from .analytics import compare_sessions as compute_session_diff, downsample_samples
from .bidirectional import BidirectionalEngine
from .elm327 import OBDClient
from .pii_guard import is_vin_masking_enabled, redact_vin_payload
from .storage import DiagnosticStore
from .transports import (
    discover_ble_adapters,
    discover_serial_ports,
    list_paired_bluetooth_adapters,
    load_saved_adapter_config,
)
from .ui_app import (
    APP_ONLY_META,
    DASHBOARD_APP_URI,
    DASHBOARD_MIME_TYPE,
    DASHBOARD_RESOURCE_META,
    DASHBOARD_TOOL_META,
    build_correlation_for_source,
    build_dashboard_bootstrap,
    build_live_poll_payload,
    load_dashboard_html,
    summarize_bootstrap_text,
)

# CRITICAL: Always log to stderr in a stdio MCP server so stdout stays pure JSON-RPC.
logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

mcp = MCPServer("obd2-diagnostics")
_client = OBDClient()
_store = DiagnosticStore()
_bidirectional = BidirectionalEngine(_client, _store)


def _extract_vin(summary: dict[str, Any]) -> str | None:
    for ecu_data in summary.get("identity", {}).values():
        if isinstance(ecu_data, dict) and ecu_data.get("vin"):
            return str(ecu_data["vin"])
    return _client.status().get("vin")


def _finalize(payload: Any) -> Any:
    """Apply runtime VIN masking at the MCP output boundary when OBD2_MASK_VIN is enabled."""
    if not is_vin_masking_enabled():
        return payload
    known = {_client.cached_vin} if _client.cached_vin else None
    return redact_vin_payload(payload, known_vins=known)


@mcp.tool()
def obd_discover_adapters(scan_ble: bool = True) -> dict[str, Any]:
    """Discover paired Classic Bluetooth, BLE (via bleak), USB serial OBD-II adapters, and saved default."""
    return _finalize({
        "status": _client.status(),
        "saved_default": load_saved_adapter_config(),
        "bluetooth_paired": list_paired_bluetooth_adapters(),
        "bluetooth_ble": (
            discover_ble_adapters()
            if scan_ble
            else {"available": None, "skipped": True, "devices": []}
        ),
        "serial_ports": discover_serial_ports(),
        "supported_transports": ["auto", "macos_rfcomm", "ble", "serial", "tcp", "mock"],
    })


@mcp.tool()
def obd_connect(
    transport: str = "auto",
    target: str | None = None,
    baudrate: int | None = None,
    save_default: bool = False,
) -> dict[str, Any]:
    """Connect to an OBD-II ELM327/STN adapter.

    Args:
        transport: One of 'auto', 'macos_rfcomm', 'ble', 'serial', 'tcp', or 'mock'.
        target: Optional MAC address, BLE UUID (or ble://...), serial path (/dev/cu.* or COM3, optional @baud), or host:port.
        baudrate: Optional explicit serial baudrate (omit for auto-baudrate negotiation).
        save_default: If True, persist this adapter as default in ~/.config/obd2-mcp/adapter.json.
    """
    return _finalize(_client.connect(
        transport=transport,
        target=target,
        baudrate=baudrate,
        save_default=save_default,
    ))


@mcp.tool()
def obd_disconnect() -> dict[str, Any]:
    """Cleanly disconnect from the active OBD-II adapter."""
    _client.disconnect()
    return {"connected": False}


@mcp.tool()
def obd_vehicle_summary(
    save_to_db: bool = True,
    include_mode06: bool = False,
) -> dict[str, Any]:
    """Run a full read-only vehicle scan: protocol, voltage, Mode 09 identity, I/M readiness, DTCs, live sensors, and optional Mode 06 results."""
    summary = _client.vehicle_summary()
    if include_mode06:
        summary["mode06"] = _client.read_mode06()
    if save_to_db:
        session_id = _store.save_snapshot(
            summary=summary,
            vin=_extract_vin(summary),
            transport=_client.transport_name,
        )
        summary["session_id"] = session_id
    return _finalize(summary)


@mcp.tool()
def obd_read_dtcs(include_freeze_frame: bool = True) -> dict[str, Any]:
    """Read stored (Mode 03), pending (Mode 07), and permanent (Mode 0A) DTCs with descriptions and optional Mode 02 freeze frame."""
    return _finalize(_client.read_dtcs(include_freeze_frame=include_freeze_frame))


@mcp.tool()
def obd_read_sensors(pids: list[str] | None = None) -> dict[str, Any]:
    """Read live Mode 01 sensor values. Omit pids to read all supported decoded sensors, or pass names/hex codes like ['RPM', 'COOLANT_TEMP', 'O2_B1S1']."""
    return _finalize(_client.read_sensors(pids=pids))


@mcp.tool()
def obd_record_trace(
    pids: list[str],
    duration_seconds: float = 15.0,
    interval_ms: int = 250,
    label: str | None = None,
    save_to_db: bool = True,
) -> dict[str, Any]:
    """Record a time-series trace of selected PIDs (1-600s) with summary statistics (including O2 sensor switching counts)."""
    trace = _client.record_trace(
        pids=pids,
        duration_seconds=duration_seconds,
        interval_ms=interval_ms,
    )
    if save_to_db:
        summary_only = {k: v for k, v in trace.items() if k != "samples"}
        session_id = _store.save_trace(
            summary=summary_only,
            samples=trace["samples"],
            vin=_client.cached_vin,
            transport=_client.transport_name,
            label=label,
        )
        trace["session_id"] = session_id
    return _finalize(trace)


@mcp.tool()
def obd_list_profiles(include_traits: bool = False) -> dict[str, Any]:
    """List loaded declarative vehicle/make profiles (and optionally reusable trait packs)."""
    return {"profiles": _client.profiles.list_profiles(include_traits=include_traits)}


@mcp.tool()
def obd_get_profile(profile_id: str | None = None) -> dict[str, Any]:
    """Return a full resolved vehicle/make/trait profile by ID, or the auto-matched profile for the connected vehicle."""
    if profile_id:
        prof = _client.profiles.get_profile(profile_id)
        if prof is None:
            return {"found": False, "profile_id": profile_id}
        return {"found": True, "profile": prof}
    prof = _client.get_matched_profile()
    if prof is None:
        return {"found": False, "reason": "No matched profile for the current vehicle."}
    return {"found": True, "profile": prof}


@mcp.tool()
def obd_probe_vehicle_capabilities() -> dict[str, Any]:
    """Run a strictly read-only capability and diagnostic dialect probe for onboarding a new vehicle profile."""
    return _finalize(_client.probe_vehicle_capabilities())


@mcp.tool()
def obd_read_enhanced_dtcs(
    ecu: str | None = None,
    profile_id: str | None = None,
) -> dict[str, Any]:
    """Read enhanced manufacturer DTCs (KWP2000 18 / UDS 19 02) defined on the matched or specified vehicle profile."""
    return _finalize(_client.read_enhanced_dtcs(ecu=ecu, profile_id=profile_id))


@mcp.tool()
def obd_read_enhanced_pids(
    pid_ids: list[str] | None = None,
    ecu: str | None = None,
    include_experimental: bool = False,
    profile_id: str | None = None,
) -> dict[str, Any]:
    """Read declarative enhanced PIDs (Mode 21/22/SSM-over-CAN) defined on the matched or specified vehicle profile."""
    return _finalize(_client.read_enhanced_pids(
        pid_ids=pid_ids,
        ecu=ecu,
        include_experimental=include_experimental,
        profile_id=profile_id,
    ))


@mcp.tool()
def obd_save_vehicle_profile(
    profile: dict[str, Any],
    scope: str = "user",
    filename: str | None = None,
) -> dict[str, Any]:
    """Validate, save, and hot-reload a vehicle, make, or trait profile ('user' saves to ~/.config/obd2-mcp/profiles/, 'repo' saves to profiles/)."""
    return _client.save_profile(profile=profile, scope=scope, filename=filename)


@mcp.tool()
def obd_start_watch(
    pids: list[str] | None = None,
    window_seconds: float = 30.0,
    interval_ms: int = 200,
    auto_freeze_on_stall: bool = True,
    preset: str | None = None,
    profile_id: str | None = None,
) -> dict[str, Any]:
    """Start a background dashcam-style rolling watch buffer (default 30s).

    Continuously polls the selected PIDs (or a named watch preset from a vehicle profile)
    and automatically freezes a capture whenever RPM drops from running (>=300) to stalled (<150).
    """
    return _client.start_watch(
        pids=pids,
        window_seconds=window_seconds,
        interval_ms=interval_ms,
        auto_freeze_on_stall=auto_freeze_on_stall,
        preset=preset,
        profile_id=profile_id,
    )


@mcp.tool()
def obd_capture_watch(
    label: str | None = None,
    save_to_db: bool = True,
    stop_after: bool = False,
) -> dict[str, Any]:
    """Snapshot the rolling watch buffer and any auto-frozen stall events, optionally saving to SQLite."""
    capture = _client.capture_watch(stop_after=stop_after)
    if save_to_db:
        vin = _client.cached_vin
        if capture["samples"]:
            summary_only = {
                k: v for k, v in capture.items() if k not in ("samples", "auto_captured_events")
            }
            capture["session_id"] = _store.save_trace(
                summary=summary_only,
                samples=capture["samples"],
                vin=vin,
                transport=_client.transport_name,
                label=label or "Rolling watch capture",
            )
        for idx, ev in enumerate(capture.get("auto_captured_events", [])):
            if not ev.get("saved") and ev.get("samples"):
                ev_summary = {k: v for k, v in ev.items() if k != "samples"}
                ev_id = _store.save_trace(
                    summary=ev_summary,
                    samples=ev["samples"],
                    vin=vin,
                    transport=_client.transport_name,
                    label=(f"{label} (auto-stall #{idx + 1})" if label else f"Auto-stall capture #{idx + 1}"),
                )
                ev["session_id"] = ev_id
                ev["saved"] = True
    return _finalize(capture)


@mcp.tool()
def obd_stop_watch(save_final: bool = False, label: str | None = None) -> dict[str, Any]:
    """Stop the background rolling watch buffer, optionally saving the final window to SQLite."""
    if save_final:
        captured = obd_capture_watch(label=label, save_to_db=True, stop_after=True)
        return _finalize({"stopped": True, **captured})
    return _finalize({"stopped": True, **_client.stop_watch()})


@mcp.tool()
def obd_read_mode06(
    save_to_db: bool = True,
    label: str | None = None,
) -> dict[str, Any]:
    """Query Mode 06 on-board monitoring test results (catalyst, O2, EVAP, misfire counts) with limits and pass/fail status."""
    result = _client.read_mode06()
    if save_to_db:
        session_id = _store.save_mode06(
            mode06_result=result,
            vin=_client.cached_vin,
            transport=_client.transport_name,
            label=label,
        )
        result["session_id"] = session_id
    return _finalize(result)


@mcp.tool()
def obd_list_sessions(limit: int = 20) -> dict[str, Any]:
    """List previously saved diagnostic snapshots and telemetry traces from the local SQLite database."""
    return _finalize({"db_path": str(_store.path), "sessions": _store.list_sessions(limit=limit)})


@mcp.tool()
def obd_get_session(session_id: int) -> dict[str, Any]:
    """Retrieve a saved diagnostic snapshot or telemetry trace by session ID."""
    session = _store.get_session(session_id=session_id)
    if session is None:
        return {"found": False, "session_id": session_id}
    return _finalize({"found": True, "session": session})


@mcp.tool()
def obd_raw_command(command: str, allow_write: bool = False) -> dict[str, Any]:
    """Send a raw ELM327/OBD-II/UDS command (e.g. Mode 22 enhanced PIDs). State-changing services (including session control '10') are blocked unless allow_write=True AND OBD2_ALLOW_RAW_WRITES=1 is set in the server environment."""
    return _finalize(_client.raw_command(command=command, allow_write=allow_write))


@mcp.tool()
def obd_clear_dtcs(confirm: bool = False) -> dict[str, Any]:
    """Clear stored DTCs and reset readiness monitors (Mode 04). Requires OBD2_ALLOW_CLEAR_DTCS=1 in the server environment, confirm=True, and verified stationary speed (0 km/h). Automatically saves a pre-clear DTC/freeze-frame backup to SQLite."""
    def _save_backup(backup_summary: dict[str, Any]) -> int:
        return _store.save_snapshot(
            summary=backup_summary,
            vin=_client.cached_vin,
            transport=_client.transport_name,
            label="Pre-clear DTC backup",
        )

    return _finalize(_client.clear_dtcs(confirm=confirm, pre_clear_backup=_save_backup))


# ---- v0.3 Guarded Bidirectional Diagnostics (ActuatorGuard) ----

@mcp.tool()
def obd_list_actuator_audits(
    limit: int = 20,
    actuator_id: str | None = None,
    outcome: str | None = None,
) -> dict[str, Any]:
    """List SQLite audit log entries for bidirectional probes, dry runs, and active tests."""
    return _finalize({
        "db_path": str(_store.path),
        "audits": _store.list_actuator_audits(limit=limit, actuator_id=actuator_id, outcome=outcome),
    })


@mcp.tool()
def obd_get_actuator_audit(audit_id: int) -> dict[str, Any]:
    """Retrieve a single SQLite actuator_audit record / Stage 3 verification receipt by ID."""
    audit = _store.get_actuator_audit(audit_id=audit_id)
    if audit is None:
        return {"found": False, "audit_id": audit_id}
    return _finalize({"found": True, "audit": audit})


@mcp.tool()
def obd_probe_bidirectional_readiness(
    ecu: str | None = None,
    profile_id: str | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Stage 1B strictly KOEO non-actuating UDS 2F <DID> 00 readiness probe (requires confirm=True, skips KWP2000/SSM, never promotes)."""
    return _finalize(_bidirectional.probe_bidirectional_readiness(ecu=ecu, profile_id=profile_id, confirm=confirm))


@mcp.tool()
def obd_verify_actuator_candidate(
    actuator_id: str,
    value: float | None = None,
    duration_s: float = 2.0,
    dry_run: bool = True,
    confirm: bool = False,
    profile_id: str | None = None,
) -> dict[str, Any]:
    """Stage 3 supervised verification of a 'planned' actuator (<=3s, requires dry_run=True first, never modifies profiles)."""
    return _finalize(_bidirectional.verify_actuator_candidate(
        actuator_id=actuator_id,
        value=value,
        duration_s=duration_s,
        dry_run=dry_run,
        confirm=confirm,
        profile_id=profile_id,
    ))


# Tier 1 — Core Powertrain & Emissions
@mcp.tool()
def obd_test_evap_purge(
    duty_pct: float = 30.0,
    duration_s: float = 8.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded EVAP purge solenoid duty-cycle test (verified actuator only, running_idle)."""
    return _finalize(_bidirectional.test_evap_purge(duty_pct=duty_pct, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_evap_vent(
    sealed: bool = True,
    duration_s: float = 15.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded EVAP canister vent solenoid test (verified actuator only)."""
    return _finalize(_bidirectional.test_evap_vent(sealed=sealed, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_evap_seal(
    target_vacuum_kpa: float = -1.8,
    hold_s: float = 15.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded closed-loop EVAP seal & leak-decay test (fails closed without EVAP_VAPOR_PRESSURE)."""
    return _finalize(_bidirectional.test_evap_seal(target_vacuum_kpa=target_vacuum_kpa, hold_s=hold_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_cooling_fan(
    speed: str = "low",
    duration_s: float = 8.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded cooling fan relay/motor test ('low' or 'high', stationary only)."""
    return _finalize(_bidirectional.test_cooling_fan(speed=speed, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_idle_rpm(
    target_rpm: float = 1200.0,
    duration_s: float = 10.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded target idle RPM step test (running_idle, capped 600-2000 rpm)."""
    return _finalize(_bidirectional.test_idle_rpm(target_rpm=target_rpm, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_throttle_sweep(
    duration_s: float = 6.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded KOEO electronic throttle body sweep (strictly RPM == 0)."""
    return _finalize(_bidirectional.test_throttle_sweep(duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_injector_cut(
    cylinder: int,
    duration_s: float = 3.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded single-cylinder fuel injector cut test (running_warm_idle; never cuts spark)."""
    return _finalize(_bidirectional.test_injector_cut(cylinder=cylinder, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_cylinder_balance(
    cylinders: list[int] | None = None,
    cut_duration_s: float = 2.5,
    recovery_s: float = 5.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded sequential cylinder power-balance sweep (fuel injector cut only, never spark)."""
    return _finalize(_bidirectional.test_cylinder_balance(
        cylinders=cylinders,
        cut_duration_s=cut_duration_s,
        recovery_s=recovery_s,
        confirm=confirm,
        dry_run=dry_run,
    ))


@mcp.tool()
def obd_test_fuel_pump(
    duration_s: float = 4.0,
    decay_watch_s: float = 20.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded KOEO fuel pump prime & pressure bleed-down test (strictly RPM == 0)."""
    return _finalize(_bidirectional.test_fuel_pump(
        duration_s=duration_s,
        decay_watch_s=decay_watch_s,
        confirm=confirm,
        dry_run=dry_run,
    ))


# Tier 2 — Expanded Engine, A/F, Valvetrain & Charging Health
@mcp.tool()
def obd_test_lambda_step(
    delta_pct: float = 8.0,
    duration_s: float = 4.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded fuel/lambda step test for O2 vs catalyst response diagnosis (running_warm_idle)."""
    return _finalize(_bidirectional.test_lambda_step(delta_pct=delta_pct, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_o2_heater(
    sensor: str = "B1S1",
    duration_s: float = 5.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded KOEO O2 sensor heater circuit test (strictly RPM == 0)."""
    return _finalize(_bidirectional.test_o2_heater(sensor=sensor, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_egr(
    duty_pct: float = 30.0,
    duration_s: float = 5.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded EGR valve step test (running_warm_idle)."""
    return _finalize(_bidirectional.test_egr(duty_pct=duty_pct, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_secondary_air(
    duration_s: float = 8.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded secondary air injection pump/valve test (running_warm_idle)."""
    return _finalize(_bidirectional.test_secondary_air(duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_vvt_solenoid(
    bank: int = 1,
    duty_pct: float = 30.0,
    duration_s: float = 3.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded VVT oil control solenoid test (running_warm_idle)."""
    return _finalize(_bidirectional.test_vvt_solenoid(bank=bank, duty_pct=duty_pct, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_intake_actuator(
    actuator_id: str,
    duration_s: float = 5.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded KOEO intake/IMRC/TGV/wastegate actuator test (strictly RPM == 0)."""
    return _finalize(_bidirectional.test_intake_actuator(actuator_id=actuator_id, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_alternator_control(
    target_voltage_v: float = 14.4,
    duration_s: float = 8.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded smart alternator voltage setpoint test (clamped 12.8-14.6V, hard abort >15.2V)."""
    return _finalize(_bidirectional.test_alternator_control(target_voltage_v=target_voltage_v, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_ac_clutch(
    duration_s: float = 6.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded A/C compressor clutch relay test (running_idle)."""
    return _finalize(_bidirectional.test_ac_clutch(duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_thermal_actuator(
    actuator_id: str,
    duration_s: float = 8.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded thermal actuator test (grille shutters, aux coolant pump, map thermostat)."""
    return _finalize(_bidirectional.test_thermal_actuator(actuator_id=actuator_id, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_injector_pulse(
    cylinder: int,
    pulse_ms: float = 50.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded KOEO fuel injector pulse test (requires FUEL_RAIL_PRESSURE, hard hydro-lock lockout)."""
    return _finalize(_bidirectional.test_injector_pulse(cylinder=cylinder, pulse_ms=pulse_ms, confirm=confirm, dry_run=dry_run))


# Tier 3 — KOEO Transmission Electrical, Low-Risk BCM & OEM Service 31 Routines
@mcp.tool()
def obd_test_trans_solenoid(
    solenoid_id: str,
    duration_s: float = 2.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded KOEO transmission solenoid electrical click/current check (strictly RPM == 0)."""
    return _finalize(_bidirectional.test_trans_solenoid(solenoid_id=solenoid_id, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_test_bcm_actuator(
    actuator_id: str,
    duration_s: float = 5.0,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded low-risk BCM comfort/indicator output test (allowlisted bcm_* only)."""
    return _finalize(_bidirectional.test_bcm_actuator(actuator_id=actuator_id, duration_s=duration_s, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_routine_relative_compression(
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded Service 31 relative compression routine (KOEO, user cranking)."""
    return _finalize(_bidirectional.routine_relative_compression(confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_routine_self_test(
    mode: str = "koeo",
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded Service 31 OEM on-demand self-test routine ('koeo' or 'koer')."""
    return _finalize(_bidirectional.routine_self_test(mode=mode, confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_routine_throttle_relearn(
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded Service 31 ETB throttle relearn routine (KOEO)."""
    return _finalize(_bidirectional.routine_throttle_relearn(confirm=confirm, dry_run=dry_run))


@mcp.tool()
def obd_routine_reset_adaptives(
    confirm: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Guarded Service 31 learned adaptive/KAM reset routine (KOEO)."""
    return _finalize(_bidirectional.routine_reset_adaptives(confirm=confirm, dry_run=dry_run))


# ---- v0.5 Interactive MCP App UI (strictly read-only) ----

@mcp.resource(
    DASHBOARD_APP_URI,
    name="OBD-II Diagnostics Dashboard",
    title="OBD-II Diagnostics Dashboard",
    description="Interactive OBD-II live gauges, rolling watch waveforms, O2/EVAP correlation plots, and before/after repair diff viewer.",
    mime_type=DASHBOARD_MIME_TYPE,
    meta=DASHBOARD_RESOURCE_META,
)
def dashboard_app_resource() -> str:
    return load_dashboard_html()


@mcp.tool(
    title="OBD-II Diagnostics Dashboard",
    meta=DASHBOARD_TOOL_META,
)
def obd_open_dashboard(
    view: str = "live",
    session_id: int | None = None,
    compare_session_id: int | None = None,
    trace_session_id: int | None = None,
) -> CallToolResult:
    """Open the interactive OBD-II diagnostics MCP App dashboard (live gauges, correlation plots, and before/after repair diff)."""
    raw_payload = build_dashboard_bootstrap(
        client=_client,
        store=_store,
        view=view,
        session_id=session_id,
        compare_session_id=compare_session_id,
        trace_session_id=trace_session_id,
    )
    payload = _finalize(raw_payload)
    summary_text = summarize_bootstrap_text(payload)
    return CallToolResult(
        content=[TextContent(type="text", text=summary_text)],
        structured_content=payload,
    )


@mcp.tool(structured_output=True)
def obd_compare_sessions(
    before_session_id: int,
    after_session_id: int,
) -> dict[str, Any]:
    """Compare any two saved SQLite diagnostic sessions (snapshots, Mode 06 results, or traces) for before/after repair verification."""
    before = _store.get_session(before_session_id)
    if before is None:
        return {"found": False, "error": f"Before session #{before_session_id} not found."}
    after = _store.get_session(after_session_id)
    if after is None:
        return {"found": False, "error": f"After session #{after_session_id} not found."}
    diff = compute_session_diff(before, after)
    return _finalize({"found": True, **diff})


@mcp.tool(meta=APP_ONLY_META, structured_output=True)
def obd_ui_poll_live(
    pids: list[str] | None = None,
    poll_sensors: bool = False,
    include_watch: bool = True,
) -> dict[str, Any]:
    """App-only read-only live status, core gauges, and rolling watch buffer poll."""
    return _finalize(
        build_live_poll_payload(
            client=_client,
            pids=pids,
            poll_sensors=poll_sensors,
            include_watch=include_watch,
        )
    )


@mcp.tool(meta=APP_ONLY_META, structured_output=True)
def obd_ui_get_correlation(
    session_id: int | None = None,
    preset: str = "auto",
) -> dict[str, Any]:
    """App-only read-only O2/catalyst and EVAP/fuel-trim correlation analytics for a trace session or live watch buffer."""
    return _finalize(
        build_correlation_for_source(
            client=_client,
            store=_store,
            session_id=session_id,
            preset=preset,
        )
    )


@mcp.tool(meta=APP_ONLY_META, structured_output=True)
def obd_ui_list_sessions(
    limit: int = 50,
    vin: str | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    """App-only read-only SQLite session list with optional VIN and kind filters."""
    return _finalize({
        "db_path": str(_store.path),
        "sessions": _store.list_sessions(limit=limit, vin=vin, kind=kind),
    })


@mcp.tool(meta=APP_ONLY_META, structured_output=True)
def obd_ui_get_session(
    session_id: int,
    max_points: int = 1200,
) -> dict[str, Any]:
    """App-only read-only session fetch with extrema-preserving downsampling for traces."""
    session = _store.get_session(session_id)
    if session is None:
        return {"found": False, "session_id": session_id}
    if session.get("kind") == "trace" and session.get("samples"):
        raw_samples = session["samples"]
        down = downsample_samples(raw_samples, max_points=max_points)
        session["total_samples"] = len(raw_samples)
        session["downsampled"] = len(down) < len(raw_samples)
        session["samples"] = down
    return _finalize({"found": True, "session": session})


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
