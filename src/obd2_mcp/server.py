"""FastMCP stdio server exposing OBD-II vehicle diagnostics tools."""

from __future__ import annotations

import logging
import sys
from typing import Any

from mcp.server.mcpserver import MCPServer

from .elm327 import OBDClient
from .pii_guard import is_vin_masking_enabled, redact_vin_payload
from .storage import DiagnosticStore
from .transports import (
    discover_ble_adapters,
    discover_serial_ports,
    list_paired_bluetooth_adapters,
    load_saved_adapter_config,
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
def obd_vehicle_summary(save_to_db: bool = True) -> dict[str, Any]:
    """Run a full read-only vehicle scan: protocol, voltage, Mode 09 identity, I/M readiness, DTCs, and live sensors."""
    summary = _client.vehicle_summary()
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
def obd_read_mode06() -> dict[str, Any]:
    """Query Mode 06 on-board monitoring test results (catalyst, O2, EVAP, misfire counts) with limits and pass/fail status."""
    return _finalize(_client.read_mode06())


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


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
