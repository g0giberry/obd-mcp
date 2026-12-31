"""Comprehensive v0.3 guarded bidirectional diagnostics test suite."""

from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from obd2_mcp import server
from obd2_mcp.bidirectional import (
    BidirectionalEngine,
    format_control_cmd,
    is_loopback_tcp_target,
)
from obd2_mcp.bidirectional_cli import read_safety_status, set_bidirectional_enabled
from obd2_mcp.elm327 import OBDClient
from obd2_mcp.pids import decode_pid_payload, resolve_pid
from obd2_mcp.profiles import ProfileRegistry, validate_actuator_static
from obd2_mcp.promote_actuator import promote_actuator
from obd2_mcp.storage import DiagnosticStore
from obd2_mcp.transports import MockTransport, TCPTransport


def _make_vehicle_profile(
    profile_id: str = "test-mock-chrysler-200",
    *,
    protocol: str = "kwp2000_can",
    ext_cmd: str = "10 92",
    def_cmd: str = "10 81",
    tp_cmd: str = "3E",
    actuators: list[dict] | None = None,
    enhanced_pids: list[dict] | None = None,
    extra_ecus: dict | None = None,
) -> dict:
    ecus = {
        "pcm": {
            "tx_header": "7E0",
            "rx_header": "7E8",
            "protocol": protocol,
            "extended_session_cmd": ext_cmd,
            "default_session_cmd": def_cmd,
            "tester_present_cmd": tp_cmd,
        },
        **(extra_ecus or {}),
    }
    return {
        "id": profile_id,
        "schema_version": "1.0",
        "kind": "vehicle",
        "make": "Chrysler",
        "model": "200 Test",
        "years": [2012],
        "match": {
            "cal_ids": ["68068449AD"],
            "vin_prefixes": ["1C3CCBBG0CN"],
            "ecu_names": ["PCM-PowertrainCtrl", "PCM -PowertrainCtrl"],
            "protocols": ["ISO 15765-4 (CAN 11/500)"],
        },
        "ecus": ecus,
        "enhanced_pids": enhanced_pids or [],
        "actuators": actuators or [],
    }


def _setup_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: dict,
    *,
    enable_bidirectional: bool = True,
    baseline_s: float = 0.0,
    recovery_s: float = 0.0,
    poll_interval_s: float = 0.01,
    tp_interval_s: float = 0.05,
):
    safety_path = tmp_path / "safety.json"
    monkeypatch.setenv("OBD2_SAFETY_CONFIG_PATH", str(safety_path))
    monkeypatch.delenv("OBD2_ALLOW_BIDIRECTIONAL", raising=False)
    if enable_bidirectional:
        set_bidirectional_enabled(True, duration="30m", path=safety_path)

    user_dir = tmp_path / "user_profiles"
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / f"{profile['id']}.json").write_text(json.dumps(profile, indent=2), encoding="utf-8")
    registry = ProfileRegistry(user_profiles_dir=user_dir)
    store = DiagnosticStore(db_path=tmp_path / "history.db")
    client = OBDClient(profile_registry=registry)
    client.connect(transport="mock")
    client.read_identity()
    engine = BidirectionalEngine(
        client,
        store,
        baseline_s=baseline_s,
        recovery_s=recovery_s,
        poll_interval_s=poll_interval_s,
        tp_interval_s=tp_interval_s,
    )
    mock: MockTransport = client._transport  # type: ignore[assignment]
    return client, store, engine, mock, user_dir, safety_path


def test_new_mode01_pids_and_stage1a_bidirectional_eligibility(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_pid("SECONDARY_AIR_STATUS").pid == 0x12
    assert resolve_pid("FUEL_RAIL_PRESSURE_VAC").pid == 0x22
    assert resolve_pid("FUEL_RAIL_GAUGE_PRESSURE").pid == 0x23

    assert decode_pid_payload(bytes([0x41, 0x12, 0x04])) == (0x12, "From the outside atmosphere or off")
    assert decode_pid_payload(bytes([0x41, 0x22, 0x0F, 0x00])) == (0x22, round(0x0F00 * 0.079, 2))
    assert decode_pid_payload(bytes([0x41, 0x23, 0x00, 0x26])) == (0x23, 380.0)

    prof = _make_vehicle_profile(
        protocol="uds_can",
        ext_cmd="10 03",
        def_cmd="10 01",
        tp_cmd="3E 00",
        actuators=[
            {
                "id": "evap_purge_solenoid",
                "name": "EVAP Purge",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "2F 03 01 03 {value}",
                "release_cmd": "2F 03 01 00",
                "value_encoding": {"scale": 2.55, "offset": 0, "byte_length": 1},
                "engine_state": "running_idle",
                "max_duration_s": 10,
                "status": "planned",
            }
        ],
    )
    client, _store, _engine, _mock, _, _ = _setup_env(tmp_path, monkeypatch, prof, enable_bidirectional=False)
    caps = client.probe_vehicle_capabilities()
    elig = caps["bidirectional_eligibility"]
    assert elig["profile_actuators"]["planned_count"] == 1
    assert elig["profile_actuators"]["verified_count"] == 0
    assert elig["uds_readiness_probe_eligible"] is True
    assert elig["sensor_eligibility"]["evap_purge"]["eligible"] is True
    assert elig["sensor_eligibility"]["injector_pulse"]["eligible"] is False


def test_host_opt_in_cli_and_ttl_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _make_vehicle_profile(
        actuators=[
            {
                "id": "cooling_fan_low",
                "name": "Fan Low",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 40 07",
                "release_cmd": "30 40 00",
                "engine_state": "any_stationary",
                "max_duration_s": 8,
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            }
        ]
    )
    client, _store, engine, _mock, _user_dir, safety_path = _setup_env(
        tmp_path, monkeypatch, prof, enable_bidirectional=False
    )

    # Blocked when disabled, dry_run still allowed
    r_blk = engine.test_cooling_fan(confirm=True)
    assert r_blk["status"] == "aborted"
    assert "obd2-bidirectional enable" in r_blk["abort_reason"]
    r_dry = engine.test_cooling_fan(dry_run=True)
    assert r_dry["status"] == "dry_run"

    # Expired TTL fails closed
    safety_path.write_text(
        json.dumps({"allow_bidirectional": True, "expires_at": time.time() - 5}),
        encoding="utf-8",
    )
    st = read_safety_status(safety_path)
    assert st["enabled"] is False
    assert st["expired"] is True

    # Hot-reload enable via safety.json allows live call without restart
    set_bidirectional_enabled(True, duration="10m", path=safety_path)
    r_ok = engine.test_cooling_fan(duration_s=1.0, confirm=True)
    assert r_ok["status"] == "ok"


def test_value_encoding_and_value_map_formatting() -> None:
    assert format_control_cmd(
        "30 10 07 {value}",
        value=50.0,
        value_encoding={"scale": 2.55, "offset": 0, "byte_length": 1},
    ) == "30 10 07 7F"
    assert format_control_cmd(
        "2F 03 01 03 {value}",
        raw_key="true",
        value_map={"true": "FF", "false": "00"},
    ) == "2F 03 01 03 FF"
    with pytest.raises(ValueError, match="value_map"):
        format_control_cmd("2F 03 01 03 {value}", raw_key="invalid", value_map={"true": "FF"})


def test_static_actuator_validation_and_save_profile_rejection(tmp_path: Path) -> None:
    registry = ProfileRegistry(user_profiles_dir=tmp_path)

    for ecu in ("abs", "ebcm", "srs", "rcm", "eps", "pscm"):
        with pytest.raises(ValueError, match="excluded safety-critical ECU"):
            validate_actuator_static({
                "id": "test_out",
                "name": "Test Out",
                "ecu": ecu,
                "engine_state": "koeo_only",
                "max_duration_s": 5,
                "status": "planned",
            })

    for bad_id in ("spark_cut_cyl1", "dpf_regen_forced", "immobilizer_reset"):
        with pytest.raises(ValueError, match="excluded capability keyword"):
            validate_actuator_static({
                "id": bad_id,
                "name": bad_id,
                "ecu": "pcm",
                "engine_state": "koeo_only",
                "max_duration_s": 5,
                "status": "planned",
            })

    with pytest.raises(ValueError, match="koeo_only"):
        validate_actuator_static({
            "id": "trans_solenoid_a",
            "name": "Shift Solenoid A",
            "ecu": "tcm",
            "engine_state": "running_idle",
            "max_duration_s": 3,
            "status": "planned",
        })

    with pytest.raises(ValueError, match="10 02"):
        validate_actuator_static({
            "id": "cooling_fan_low",
            "name": "Fan",
            "ecu": "pcm",
            "session_cmd": "10 02",
            "engine_state": "any_stationary",
            "max_duration_s": 5,
            "status": "planned",
        })

    bad_prof = _make_vehicle_profile(
        actuators=[
            {
                "id": "evap_purge_solenoid",
                "name": "EVAP",
                "ecu": "pcm",
                "engine_state": "running_idle",
                "max_duration_s": 5,
                "status": "verified",
            }
        ]
    )
    with pytest.raises(ValueError, match="status='verified'"):
        registry.save_profile(bad_prof, scope="user")


def test_loopback_tcp_host_and_non_loopback_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert TCPTransport(target="tcp://[::1]:35000").host == "::1"
    assert TCPTransport(target="127.0.0.1:35000").host == "127.0.0.1"
    assert is_loopback_tcp_target("localhost:35000") is True
    assert is_loopback_tcp_target("192.168.0.10:35000") is False

    prof = _make_vehicle_profile()
    client, store, engine, _mock, _, _ = _setup_env(tmp_path, monkeypatch, prof)
    client._transport = TCPTransport(target="192.168.0.10:35000")
    client._transport._sock = object()  # type: ignore[assignment]
    res = engine.test_cooling_fan(confirm=True)
    assert res["status"] == "aborted"
    assert "non-loopback TCP" in res["abort_reason"]
    client._transport._sock = None
    assert store.list_actuator_audits(limit=1)[0]["outcome"] == "aborted"


def test_preflight_interlocks_mandatory_cal_id_and_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _make_vehicle_profile(
        actuators=[
            {
                "id": "evap_purge_solenoid",
                "name": "EVAP Purge",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 10 07 {value_pct_u8}",
                "release_cmd": "30 10 00",
                "engine_state": "running_idle",
                "max_duration_s": 10,
                "cooldown_s": 60,
                "min_value": 0,
                "max_value": 60,
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            },
            {
                "id": "injector_cut",
                "name": "Injector Cut",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 20 07 {cylinder_hex}",
                "release_cmd": "30 20 00",
                "engine_state": "running_warm_idle",
                "min_coolant_c": 70,
                "max_duration_s": 4,
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            },
            {
                "id": "koeo_throttle_sweep",
                "name": "Throttle Sweep",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 30 07 {value_pct_u8}",
                "release_cmd": "30 30 00",
                "engine_state": "koeo_only",
                "max_duration_s": 6,
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            },
            {
                "id": "cooling_fan_low",
                "name": "Fan Low",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 40 07",
                "release_cmd": "30 40 00",
                "engine_state": "any_stationary",
                "max_duration_s": 8,
                "status": "verified",  # Missing mandatory verified_cal_ids
            },
        ]
    )
    client, store, engine, mock, _, _ = _setup_env(tmp_path, monkeypatch, prof)

    # Missing confirm=True
    r = engine.test_evap_purge(duty_pct=30, confirm=False)
    assert r["status"] == "aborted"
    assert "confirm=True" in r["abort_reason"]

    # Missing mandatory verified_cal_ids
    r = engine.test_cooling_fan(confirm=True)
    assert r["status"] == "aborted"
    assert "mandatory verified_cal_ids" in r["abort_reason"]

    # Moving vehicle
    mock.set_speed_override(12)
    r = engine.test_evap_purge(duty_pct=30, confirm=True)
    assert r["status"] == "aborted"
    assert "moving" in r["abort_reason"]

    # Unreadable speed (fail-closed)
    mock.set_speed_override(-1)
    r = engine.test_evap_purge(duty_pct=30, confirm=True)
    assert r["status"] == "aborted"
    assert "SPEED" in r["abort_reason"]
    mock.set_speed_override(0)

    # KOEO refused while running
    r = engine.test_throttle_sweep(confirm=True)
    assert r["status"] == "aborted"
    assert "koeo_only" in r["abort_reason"]

    # Warm idle refused when coolant cold
    mock.set_coolant_override(45.0)
    r = engine.test_injector_cut(cylinder=1, confirm=True)
    assert r["status"] == "aborted"
    assert "coolant temp" in r["abort_reason"]
    mock.set_coolant_override(None)

    # Dry run clamps value & duration, sends NO 30/10 92 commands, logs mode='dry_run'
    before_len = len(mock._sent_commands)
    r = engine.test_evap_purge(duty_pct=95, duration_s=99, dry_run=True)
    assert r["status"] == "dry_run"
    assert r["cal_id"] == "68068449AD"
    assert r["applied_params"]["value"] == 60.0
    assert r["applied_params"]["duration_s"] == 10.0
    new_cmds = mock._sent_commands[before_len:]
    assert not any(c.startswith(("1092", "30")) for c in new_cmds)
    assert store.get_actuator_audit(r["audit_id"])["mode"] == "dry_run"


def test_live_io_control_watch_stopped_and_finally_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _make_vehicle_profile(
        actuators=[
            {
                "id": "evap_purge_solenoid",
                "name": "EVAP Purge",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 10 07 {value_pct_u8}",
                "release_cmd": "30 10 00",
                "engine_state": "running_idle",
                "max_duration_s": 10,
                "cooldown_s": 30,
                "min_value": 0,
                "max_value": 60,
                "monitor_pids": ["EVAP_VAPOR_PRESSURE", "RPM"],
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            }
        ]
    )
    client, store, engine, mock, _, _ = _setup_env(
        tmp_path, monkeypatch, prof, baseline_s=0.02, recovery_s=0.02, poll_interval_s=0.01, tp_interval_s=0.05
    )

    client.start_watch(pids=["RPM", "MODULE_VOLTAGE"], window_seconds=10, interval_ms=50)
    assert client.watch_status()["watching"] is True

    mock._sent_commands.clear()
    res = engine.test_evap_purge(duty_pct=40, duration_s=1.0, confirm=True)
    assert res["status"] == "ok"
    assert res["watch_stopped"] is True
    assert client.watch_status()["watching"] is False
    assert res["release_status"]["release_cmd"] == "ok"
    assert res["release_status"]["default_session_cmd"] == "ok"
    assert res["release_status"]["header_restore"] == "ok"
    assert "3E" in mock._sent_commands
    assert "301000" in mock._sent_commands
    assert "1081" in mock._sent_commands
    assert mock._tx_header == "7DF"
    assert store.get_session(res["trace_session_id"]) is not None


def test_watchdog_abort_and_koeo_crank_voltage_floor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _make_vehicle_profile(
        actuators=[
            {
                "id": "alternator_voltage",
                "name": "Alternator Setpoint",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 50 07 {value_mv_u16}",
                "release_cmd": "30 50 00",
                "engine_state": "running_idle",
                "max_duration_s": 8,
                "min_value": 12.8,
                "max_value": 14.6,
                "safety_bounds": {"max_voltage_v": 15.2},
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            },
            {
                "id": "routine_relative_compression",
                "name": "Relative Compression",
                "ecu": "pcm",
                "kind": "routine_control",
                "control_cmd_template": "31 01 FF 02",
                "routine_status_cmd": "31 03 FF 02",
                "routine_stop_cmd": "31 02 FF 02",
                "engine_state": "koeo_crank",
                "max_duration_s": 15,
                "min_voltage_v": 11.5,
                "safety_bounds": {"min_voltage_v": 9.0, "max_rpm": 500},
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            },
        ]
    )
    client, _store, engine, mock, _, _ = _setup_env(tmp_path, monkeypatch, prof, baseline_s=0.0, recovery_s=0.0, poll_interval_s=0.01)

    orig_send = mock.send

    def _spike_after_control(command: str, timeout: float = 3.0) -> list[str]:
        out = orig_send(command, timeout=timeout)
        if command.strip().upper().replace(" ", "").startswith("305007"):
            mock.set_voltage_override(15.8)
        return out

    mock.send = _spike_after_control  # type: ignore[method-assign]
    res = engine.test_alternator_control(target_voltage_v=14.4, duration_s=2.0, confirm=True)
    assert res["status"] == "aborted"
    assert "overvoltage" in res["abort_reason"]
    assert res["release_status"]["release_cmd"] == "ok"

    # koeo_crank allows starter sag to 9.8V and cranking RPM 220 once pre-flight passed at 12.6V / 0 RPM
    mock.send = orig_send  # type: ignore[method-assign]
    mock.set_voltage_override(12.6)
    mock.set_rpm_override(0.0)
    mock.set_routine_polls_until_done(2)

    def _crank_after_start(command: str, timeout: float = 3.0) -> list[str]:
        out = orig_send(command, timeout=timeout)
        if command.strip().upper().replace(" ", "").startswith("3101FF02"):
            mock.set_voltage_override(9.8)
            mock.set_rpm_override(220.0)
        return out

    mock.send = _crank_after_start  # type: ignore[method-assign]
    r_crank = engine.routine_relative_compression(confirm=True)
    assert r_crank["status"] == "ok"
    assert r_crank["health_metrics"]["routine_completed"] is True


def test_composite_evap_seal_cylinder_balance_and_tool_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _make_vehicle_profile(
        actuators=[
            {
                "id": "evap_vent_solenoid",
                "name": "EVAP Vent",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 11 07 {value}",
                "release_cmd": "30 11 00",
                "value_map": {"true": "01", "false": "00"},
                "engine_state": "running_idle",
                "max_duration_s": 15,
                "required_sensors": ["EVAP_VAPOR_PRESSURE"],
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            },
            {
                "id": "evap_purge_solenoid",
                "name": "EVAP Purge",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 10 07 {value_pct_u8}",
                "release_cmd": "30 10 00",
                "engine_state": "running_idle",
                "max_duration_s": 10,
                "required_sensors": ["EVAP_VAPOR_PRESSURE"],
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            },
            {
                "id": "injector_cut",
                "name": "Injector Cut",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 20 07 {value}",
                "release_cmd": "30 20 00",
                "value_map": {"1": "01", "2": "02"},
                "engine_state": "running_warm_idle",
                "max_duration_s": 4,
                "cooldown_s": 30,
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            },
            {
                "id": "injector_pulse",
                "name": "KOEO Injector Pulse",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 21 07 {cylinder_hex} {value_u8}",
                "release_cmd": "30 21 00",
                "engine_state": "koeo_only",
                "max_duration_s": 2,
                "safety_bounds": {"max_pulses_per_session": 1},
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            },
            {
                "id": "bcm_hvac_door",
                "name": "HVAC Blend Door",
                "ecu": "pcm",
                "kind": "io_control",
                "tool": "obd_test_bcm_actuator",
                "control_cmd_template": "30 60 07",
                "release_cmd": "30 60 00",
                "engine_state": "any_stationary",
                "max_duration_s": 5,
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            },
        ]
    )
    client, _store, engine, mock, _, _ = _setup_env(tmp_path, monkeypatch, prof, baseline_s=0.0, recovery_s=0.0, poll_interval_s=0.01)

    # Generic tool domain isolation: bcm_hvac_door cannot be invoked via thermal tool
    iso = engine.test_thermal_actuator("bcm_hvac_door", confirm=True)
    assert iso["status"] == "aborted"
    assert "tool='obd_test_thermal_actuator'" in iso["abort_reason"]

    # Evap seal composite
    evap_res = engine.test_evap_seal(hold_s=1.0, confirm=True)
    assert evap_res["status"] == "ok"
    assert evap_res["actuator_id"] == "evap_seal_composite"

    # Cylinder balance infers [1, 2] from value_map and exempts sibling cooldown
    bal_res = engine.test_cylinder_balance(cylinders=None, cut_duration_s=1.0, recovery_s=0.0, confirm=True)
    assert bal_res["status"] == "ok"
    assert list(bal_res["health_metrics"]["cylinders"].keys()) == ["cyl_1", "cyl_2"]

    # KOEO injector pulse hydro-lock lockout
    mock.set_rpm_override(0.0)
    assert engine.test_injector_pulse(cylinder=1, pulse_ms=50, confirm=True)["status"] == "ok"
    r_lock = engine.test_injector_pulse(cylinder=1, pulse_ms=50, confirm=True)
    assert r_lock["status"] == "aborted"
    assert "hydro-lock" in r_lock["abort_reason"]


def test_stage1b_readiness_probe_confirm_and_uds_vs_kwp_ssm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _make_vehicle_profile(
        protocol="uds_can",
        ext_cmd="10 03",
        def_cmd="10 01",
        tp_cmd="3E 00",
        extra_ecus={
            "kwp_aux": {"tx_header": "7E1", "rx_header": "7E9", "protocol": "kwp2000_can"},
            "ssm_aux": {"tx_header": "7E2", "rx_header": "7EA", "protocol": "ssm_can"},
        },
        actuators=[
            {
                "id": "cand_ok",
                "name": "OK DID",
                "ecu": "pcm",
                "control_cmd_template": "2F 01 01 03 {value_pct_u8}",
                "engine_state": "running_idle",
                "max_duration_s": 5,
                "status": "planned",
            },
            {
                "id": "cand_rel_only",
                "name": "DID in release_cmd",
                "ecu": "pcm",
                "release_cmd": "2F 01 02 00",
                "engine_state": "running_idle",
                "max_duration_s": 5,
                "status": "planned",
            },
        ],
    )
    # Works WITHOUT host opt-in, but requires confirm=True
    client, _store, engine, mock, _, _ = _setup_env(tmp_path, monkeypatch, prof, enable_bidirectional=False)
    assert engine.probe_bidirectional_readiness(confirm=False)["status"] == "aborted"

    mock.set_rpm_override(0.0)
    mock.set_nrc_map({"2F 01 02 00": 0x31})
    res = engine.probe_bidirectional_readiness(confirm=True)
    assert res["status"] == "ok"
    verdicts = {item["actuator_id"]: item["classification"] for item in res["results"]["pcm"]}
    assert verdicts == {"cand_ok": "did_accepted_koeo", "cand_rel_only": "unsupported_did"}
    assert "kwp_aux" in res["skipped_ecus"]
    assert "ssm_aux" in res["skipped_ecus"]


def test_stage3_verify_candidate_and_out_of_band_promotion_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prof = _make_vehicle_profile(
        actuators=[
            {
                "id": "cooling_fan_low",
                "name": "Cooling Fan Low",
                "ecu": "pcm",
                "kind": "io_control",
                "control_cmd_template": "30 40 07",
                "release_cmd": "30 40 00",
                "engine_state": "any_stationary",
                "max_duration_s": 10,
                "status": "planned",
            }
        ]
    )
    client, store, engine, _mock, user_dir, _ = _setup_env(
        tmp_path, monkeypatch, prof, baseline_s=0.0, recovery_s=0.0, poll_interval_s=0.01
    )

    r_no_dry = engine.verify_actuator_candidate("cooling_fan_low", duration_s=10.0, dry_run=False, confirm=True)
    assert r_no_dry["status"] == "aborted"
    assert "dry_run=True" in r_no_dry["abort_reason"]

    r_dry = engine.verify_actuator_candidate("cooling_fan_low", duration_s=10.0, dry_run=True)
    assert r_dry["status"] == "dry_run"
    assert r_dry["applied_params"]["duration_s"] == 3.0

    r_live = engine.verify_actuator_candidate("cooling_fan_low", duration_s=10.0, dry_run=False, confirm=True)
    assert r_live["status"] == "ok"
    assert store.get_actuator_audit(r_live["audit_id"])["mode"] == "verify_3"
    assert json.loads((user_dir / f"{prof['id']}.json").read_text(encoding="utf-8"))["actuators"][0]["status"] == "planned"

    promo = promote_actuator(
        prof["id"],
        "cooling_fan_low",
        r_live["audit_id"],
        db_path=store.path,
        profiles_dir=Path("profiles"),
        user_profiles_dir=user_dir,
    )
    assert promo["promoted"] is True
    assert promo["verified_cal_ids"] == ["68068449AD"]

    make_prof = {
        "id": "make-test-promo",
        "schema_version": "1.0",
        "kind": "make",
        "make": "TestMake",
        "actuators": [
            {
                "id": "cooling_fan_low",
                "name": "Cooling Fan Low",
                "ecu": "pcm",
                "engine_state": "any_stationary",
                "max_duration_s": 10,
                "status": "planned",
            }
        ],
    }
    (user_dir / "make-test-promo.json").write_text(json.dumps(make_prof, indent=2), encoding="utf-8")
    make_audit_id = store.save_actuator_audit(
        actuator_id="cooling_fan_low",
        kind="io_control",
        mode="verify_3",
        outcome="ok",
        profile_id="make-test-promo",
        cal_id="68068449AD",
        release_status={"release_cmd": "ok", "default_session_cmd": "ok"},
    )
    with pytest.raises(ValueError, match="kind='vehicle'"):
        promote_actuator(
            "make-test-promo",
            "cooling_fan_low",
            make_audit_id,
            db_path=store.path,
            profiles_dir=Path("profiles"),
            user_profiles_dir=user_dir,
        )


def test_bcm_allowlist_and_server_tool_registration() -> None:
    res = server.obd_test_bcm_actuator("security_door_unlock", confirm=False)
    assert res["status"] == "aborted"
    assert "bcm_*" in res["abort_reason"]

    expected_tools = (
        "obd_list_actuator_audits",
        "obd_get_actuator_audit",
        "obd_probe_bidirectional_readiness",
        "obd_verify_actuator_candidate",
        "obd_test_evap_purge",
        "obd_test_evap_vent",
        "obd_test_evap_seal",
        "obd_test_cooling_fan",
        "obd_test_idle_rpm",
        "obd_test_throttle_sweep",
        "obd_test_injector_cut",
        "obd_test_cylinder_balance",
        "obd_test_fuel_pump",
        "obd_test_lambda_step",
        "obd_test_o2_heater",
        "obd_test_egr",
        "obd_test_secondary_air",
        "obd_test_vvt_solenoid",
        "obd_test_intake_actuator",
        "obd_test_alternator_control",
        "obd_test_ac_clutch",
        "obd_test_thermal_actuator",
        "obd_test_injector_pulse",
        "obd_test_trans_solenoid",
        "obd_test_bcm_actuator",
        "obd_routine_relative_compression",
        "obd_routine_self_test",
        "obd_routine_throttle_relearn",
        "obd_routine_reset_adaptives",
    )
    for name in expected_tools:
        assert callable(getattr(server, name, None)), f"Missing MCP tool {name}"
