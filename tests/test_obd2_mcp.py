"""Unit and integration tests for obd2-mcp."""

from __future__ import annotations

import pytest

from obd2_mcp.elm327 import OBDClient
from obd2_mcp.isotp import parse_isotp, parse_isotp_all, parse_supported_bitmap
from obd2_mcp.pids import (
    decode_dtcs,
    decode_mode06_records,
    decode_mode09_text,
    decode_monitor_status,
    decode_pid_payload,
    resolve_pid,
)
from obd2_mcp.storage import DiagnosticStore


def test_isotp_single_and_multiframe():
    lines = [
        "SEARCHING...",
        "7E8 06 41 00 BF BE B9 93",
        "7E9 04 41 00 98 18 00 00",
    ]
    parsed = parse_isotp(lines)
    assert set(parsed.keys()) == {"7E8", "7E9"}
    assert parsed["7E8"] == bytes([0x41, 0x00, 0xBF, 0xBE, 0xB9, 0x93])

    # Multi-frame VIN
    mf = [
        "7E8 10 14 49 02 01 31 43 33",
        "7E8 21 43 43 42 42 47 30 43",
        "7E8 22 4E 30 30 30 30 30 31",
    ]
    mf_parsed = parse_isotp(mf)
    assert decode_mode09_text(mf_parsed["7E8"]) == "1C3CCBBG0CN000001"


def test_isotp_skips_response_pending():
    lines = [
        "7E8 03 7F 22 78 00 00 00 00",
        "7E8 05 62 F4 0D 00 10 00 00",
    ]
    msgs = parse_isotp_all(lines)["7E8"]
    assert len(msgs) == 1
    assert msgs[0] == bytes([0x62, 0xF4, 0x0D, 0x00, 0x10])


def test_isotp_preserves_non_pending_nrc():
    lines = ["7E8 03 7F 22 31 00 00 00 00"]
    msgs = parse_isotp_all(lines)["7E8"]
    assert msgs == [bytes([0x7F, 0x22, 0x31])]


def test_supported_bitmap_decode():
    payload = bytes([0x41, 0x00, 0xBF, 0xBE, 0xB9, 0x93])
    pids = parse_supported_bitmap(payload, 0x41, 0x00)
    assert 0x01 in pids
    assert 0x05 in pids
    assert 0x0C in pids
    assert 0x20 in pids
    assert 0x02 not in pids


def test_pid_mode01_and_mode02_decoding():
    # Mode 01: 41 05 6F -> 71 C
    m1 = decode_pid_payload(bytes([0x41, 0x05, 111]), mode=0x01)
    assert m1 == (0x05, {"c": 71.0, "f": 159.8})

    # Mode 02: 42 05 00 81 -> 89 C (must skip frame byte 0x00)
    m2 = decode_pid_payload(bytes([0x42, 0x05, 0x00, 129]), mode=0x02)
    assert m2 == (0x05, {"c": 89.0, "f": 192.2})

    # Mode 02 RPM: 42 0C 00 22 60 -> 2200 rpm
    m2_rpm = decode_pid_payload(bytes([0x42, 0x0C, 0x00, 0x22, 0x60]), mode=0x02)
    assert m2_rpm == (0x0C, 2200.0)

    assert resolve_pid("rpm").pid == 0x0C
    assert resolve_pid("0x0C").pid == 0x0C
    assert resolve_pid("010C").pid == 0x0C


def test_dtc_and_readiness_decoding():
    dtcs = decode_dtcs(bytes([0x43, 0x01, 0x04, 0x20]), 0x43)
    assert len(dtcs) == 1
    assert dtcs[0]["code"] == "P0420"
    assert "Catalyst" in dtcs[0]["description"]

    status = decode_monitor_status(bytes([0x41, 0x01, 0x01, 0x07, 0xE5, 0x00]))
    assert status is not None
    assert status["mil_on"] is False
    assert status["dtc_count"] == 1
    assert status["all_ready"] is True


def test_mode06_decoding():
    payload = bytes([0x46, 0x21, 0x80, 0x05, 0x03, 0x20, 0x00, 0x00, 0x04, 0x00])
    recs = decode_mode06_records(payload)
    assert len(recs) == 1
    assert recs[0]["mid"] == "0x21"
    assert recs[0]["mid_name"] == "Catalyst Monitor Bank 1"
    assert recs[0]["passed"] is True
    assert recs[0]["raw"]["value"] == 0x0320


def test_client_mock_end_to_end(tmp_path):
    store = DiagnosticStore(db_path=tmp_path / "test.db")
    client = OBDClient()
    conn = client.connect(transport="mock")
    assert conn["connected"] is True
    assert conn["supported_pid_count"] >= 35

    summary = client.vehicle_summary()
    assert summary["identity"]["7E8"]["vin"] == "1C3CCBBG0CN000001"
    assert summary["dtcs"]["stored"][0]["code"] == "P0420"
    assert "COOLANT_TEMP" in summary["sensors"]["7E8"]

    sid = store.save_snapshot(summary, vin="1C3CCBBG0CN000001", transport="mock")
    assert sid == 1
    loaded = store.get_session(sid)
    assert loaded is not None
    assert loaded["summary"]["identity"]["7E8"]["vin"] == "1C3CCBBG0CN000001"

    dtcs = client.read_dtcs(include_freeze_frame=True)
    assert dtcs["freeze_frame"]["dtc"]["7E8"]["code"] == "P0420"
    assert dtcs["freeze_frame"]["readings"]["7E8"]["RPM"]["value"] == 2200.0

    m06 = client.read_mode06()
    assert "7E8" in m06["results"]
    assert len(m06["results"]["7E8"]) == 2

    trace = client.record_trace(pids=["O2_B1S1", "O2_B1S2", "RPM"], duration_seconds=1.1, interval_ms=100)
    assert trace["sample_count"] >= 5
    assert "switches_across_0_45v" in trace["stats"]["O2_B1S1"]
    tid = store.save_trace(
        summary={k: v for k, v in trace.items() if k != "samples"},
        samples=trace["samples"],
        vin="1C3CCBBG0CN000001",
        transport="mock",
        label="O2 test",
    )
    assert len(store.list_sessions()) == 2
    assert len(store.get_session(tid)["samples"]) == trace["sample_count"]

    client.disconnect()


def test_safety_guards(tmp_path, monkeypatch):
    from obd2_mcp import server

    store = DiagnosticStore(db_path=tmp_path / "safety.db")
    client = OBDClient()
    client.connect(transport="mock")
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_store", store)
    monkeypatch.delenv("OBD2_ALLOW_RAW_WRITES", raising=False)
    monkeypatch.delenv("OBD2_ALLOW_CLEAR_DTCS", raising=False)

    try:
        # Raw write/reset/session/clear blocked when allow_write=False
        for blocked in ("04", "10 03", "10 92", "11 01", "14 FF FF FF", "2E F1 90 00", "31 01 02 03"):
            with pytest.raises(PermissionError):
                client.raw_command(blocked, allow_write=False)

        # Even allow_write=True is blocked without server-side OBD2_ALLOW_RAW_WRITES=1
        with pytest.raises(PermissionError, match="OBD2_ALLOW_RAW_WRITES"):
            client.raw_command("10 03", allow_write=True)

        # Both allow_write=True AND OBD2_ALLOW_RAW_WRITES=1 permits raw write
        monkeypatch.setenv("OBD2_ALLOW_RAW_WRITES", "1")
        res_sess = client.raw_command("10 03", allow_write=True)
        assert res_sess["command"] == "10 03"

        # Read-only Mode 22 allowed without env flag
        monkeypatch.delenv("OBD2_ALLOW_RAW_WRITES", raising=False)
        res = client.raw_command("22 F4 05", allow_write=False)
        assert res["command"] == "22 F4 05"

        # clear_dtcs blocked without server-side OBD2_ALLOW_CLEAR_DTCS=1
        denied_env = client.clear_dtcs(confirm=True)
        assert denied_env["cleared"] is False
        assert "OBD2_ALLOW_CLEAR_DTCS" in denied_env["reason"]

        # clear_dtcs still requires confirm=True even with env flag set
        monkeypatch.setenv("OBD2_ALLOW_CLEAR_DTCS", "1")
        denied = client.clear_dtcs(confirm=False)
        assert denied["cleared"] is False

        # Moving vehicle fails closed and preserves stored DTCs
        client._transport.set_speed_override(25)
        denied_moving = client.clear_dtcs(confirm=True)
        assert denied_moving["cleared"] is False
        assert "moving" in denied_moving["reason"]
        assert client.read_dtcs(include_freeze_frame=False)["stored"][0]["code"] == "P0420"

        # Unreadable speed (NO DATA) fails closed and preserves stored DTCs
        client._transport.set_speed_override(-1)
        denied_nodata = client.clear_dtcs(confirm=True)
        assert denied_nodata["cleared"] is False
        assert "could not verify vehicle speed" in denied_nodata["reason"]
        assert client.read_dtcs(include_freeze_frame=False)["stored"][0]["code"] == "P0420"

        # Stationary clear via server saves pre-clear backup snapshot BEFORE clearing
        client._transport.set_speed_override(0)
        cleared = server.obd_clear_dtcs(confirm=True)
        assert cleared["cleared"] is True
        assert cleared["backup_session_id"] is not None
        assert cleared["backup_summary"]["stored_count"] == 1
        assert cleared["backup_summary"]["has_freeze_frame"] is True
        backup = store.get_session(cleared["backup_session_id"])
        assert backup is not None
        assert backup["label"] == "Pre-clear DTC backup"
        assert backup["summary"]["dtcs"]["stored"][0]["code"] == "P0420"
        assert backup["summary"]["dtcs"]["freeze_frame"]["dtc"]["7E8"]["code"] == "P0420"
        assert client.read_dtcs(include_freeze_frame=False)["stored"] == []
    finally:
        client.disconnect()


def test_rolling_watch_auto_freeze_and_interleaving():
    import time

    client = OBDClient()
    client.connect(transport="mock")
    transport = client._transport

    status = client.start_watch(
        pids=["RPM", "O2_B1S1", "STFT_B1"],
        window_seconds=5.0,
        interval_ms=60,
        auto_freeze_on_stall=True,
        post_stall_seconds=0.2,
    )
    assert status["watching"] is True

    # Gather running samples
    time.sleep(0.35)
    # Interleave a foreground read while the background watch thread is active
    dtcs = client.read_dtcs(include_freeze_frame=False)
    assert dtcs["stored"][0]["code"] == "P0420"

    # Simulate an abrupt stall (RPM -> 0)
    transport.set_rpm_override(0.0)
    time.sleep(0.55)

    captured = client.capture_watch(stop_after=False)
    assert captured["sample_count"] >= 3
    assert len(captured["auto_captured_events"]) == 1
    ev = captured["auto_captured_events"][0]
    assert ev["trigger"] == "auto_stall"
    rpms = [s["values"]["RPM"] for s in ev["samples"] if "RPM" in s["values"]]
    assert any(r >= 300.0 for r in rpms)
    assert any(r < 150.0 for r in rpms)

    # Restore RPM and confirm clean stop
    transport.set_rpm_override(None)
    stopped = client.stop_watch()
    assert stopped["watching"] is False
    client.disconnect()


def test_rolling_watch_prunes_old_samples():
    import time

    client = OBDClient()
    client.connect(transport="mock")
    client.start_watch(
        pids=["RPM"],
        window_seconds=5.0,
        interval_ms=50,
        auto_freeze_on_stall=False,
    )
    # Inject a synthetic stale sample older than window_seconds
    with client._watch_lock:
        client._watch_buffer.appendleft({"_mono": time.monotonic() - 10.0, "values": {"RPM": 9999.0}})
    time.sleep(0.2)
    cap = client.capture_watch(stop_after=True)
    rpms = [s["values"]["RPM"] for s in cap["samples"]]
    assert 9999.0 not in rpms
    assert cap["sample_count"] >= 1
    client.disconnect()


def test_profile_schema_validation_and_matching():
    import json

    from obd2_mcp.profiles import DEFAULT_PROFILES_DIR, ProfileRegistry, describe_dtc_with_profile

    reg = ProfileRegistry()
    # Validate _template.json and every bundled profile directly against schema.json
    # (reload() logs and skips invalid files instead of raising).
    for path in sorted(DEFAULT_PROFILES_DIR.rglob("*.json")):
        if path.name == "schema.json":
            continue
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        reg.validate_dict(data)
        for preset_name, preset_cfg in (data.get("watch_presets") or {}).items():
            for pid_name in preset_cfg["pids"]:
                assert resolve_pid(pid_name) is not None, (
                    f"Unknown PID {pid_name!r} in {path.name} preset {preset_name!r}"
                )

    profiles = reg.list_profiles()
    assert any(p["id"] == "chrysler-200-2012-3.6l-pentastar" for p in profiles)
    assert any(p["id"] == "subaru-impreza-2009-2.5i-ej253" for p in profiles)

    by_vin = reg.match_vehicle(vin="1C3CCBBG0CN000001")
    assert by_vin is not None
    assert by_vin["id"] == "chrysler-200-2012-3.6l-pentastar"

    by_cal = reg.match_vehicle(cal_id="68068449AD")
    assert by_cal is not None
    assert by_cal["id"] == "chrysler-200-2012-3.6l-pentastar"

    subaru_by_vin = reg.match_vehicle(vin="JF1GE61609H000001")
    assert subaru_by_vin is not None
    assert subaru_by_vin["id"] == "subaru-impreza-2009-2.5i-ej253"

    subaru_by_ecm = reg.match_vehicle(cal_id="EZ1GB00H")
    assert subaru_by_ecm is not None
    assert subaru_by_ecm["id"] == "subaru-impreza-2009-2.5i-ej253"

    subaru_by_tcm = reg.match_vehicle(cal_id="ZRF36WB0")
    assert subaru_by_tcm is not None
    assert subaru_by_tcm["id"] == "subaru-impreza-2009-2.5i-ej253"

    p0442 = describe_dtc_with_profile("P0442", "fallback", profile=subaru_by_vin)
    assert p0442.get("profile_source") == "subaru-impreza-2009-2.5i-ej253"
    assert p0442.get("common_causes")

    p0457 = describe_dtc_with_profile("P0457", "fallback", profile=subaru_by_vin)
    assert p0457.get("profile_source") == "subaru-impreza-2009-2.5i-ej253"
    assert p0457.get("common_causes")

    assert reg.match_vehicle(vin="1UNKNOWN000000000") is None


def test_subaru_wideband_and_extended_mode01_pids():
    from obd2_mcp.elm327 import _extract_numeric_value

    # Live-captured 2009 Subaru Impreza 2.5i payloads
    af_v = decode_pid_payload(bytes.fromhex("41 24 82 8E 48 E6"), mode=0x01)
    assert af_v == (0x24, {"lambda": 1.02, "voltage_v": 2.278})
    assert _extract_numeric_value("AF_B1S1", af_v[1]) == 1.02

    af_ma = decode_pid_payload(bytes.fromhex("41 34 82 8E 80 0E"), mode=0x01)
    assert af_ma == (0x34, {"lambda": 1.02, "current_ma": 0.055})
    assert _extract_numeric_value("AF_B1S1_CURRENT", af_ma[1]) == 1.02

    assert decode_pid_payload(bytes.fromhex("41 2C 80"), mode=0x01) == (0x2C, 50.2)
    assert decode_pid_payload(bytes.fromhex("41 2D 80"), mode=0x01) == (0x2D, 0.0)
    assert decode_pid_payload(bytes.fromhex("41 4D 01 00"), mode=0x01) == (0x4D, 256)
    assert decode_pid_payload(bytes.fromhex("41 4E 02 0A"), mode=0x01) == (0x4E, 522)
    assert decode_pid_payload(bytes.fromhex("41 5A 33"), mode=0x01) == (0x5A, 20.0)


def test_profile_user_override_dir(tmp_path, monkeypatch):
    import json

    from obd2_mcp.profiles import ProfileRegistry

    custom_dir = tmp_path / "custom_profiles"
    custom_dir.mkdir()
    custom_profile = {
        "id": "test-honda-civic-2018",
        "schema_version": "1.0",
        "make": "Honda",
        "model": "Civic",
        "years": [2018],
        "match": {"vin_prefixes": ["19XFC"]},
        "watch_presets": {
            "quick_check": {"pids": ["RPM", "SPEED"], "window_seconds": 15, "interval_ms": 200}
        },
    }
    (custom_dir / "civic.json").write_text(json.dumps(custom_profile), encoding="utf-8")
    monkeypatch.setenv("OBD2_PROFILES_DIR", str(custom_dir))

    reg = ProfileRegistry()
    matched = reg.match_vehicle(vin="19XFC2F59JE000001")
    assert matched is not None
    assert matched["id"] == "test-honda-civic-2018"


def test_vehicle_summary_enrichment_and_watch_preset():
    client = OBDClient()
    client.connect(transport="mock")
    summary = client.vehicle_summary()
    assert summary["matched_profile"]["id"] == "chrysler-200-2012-3.6l-pentastar"
    stored_p0420 = summary["dtcs"]["stored"][0]
    assert stored_p0420["code"] == "P0420"
    assert stored_p0420.get("profile_source") == "chrysler-200-2012-3.6l-pentastar"
    assert stored_p0420.get("common_causes")

    st = client.start_watch(
        preset="o2_cat_bank_compare",
        profile_id="chrysler-200-2012-3.6l-pentastar",
    )
    assert st["watching"] is True
    assert st["pids"] == ["O2_B1S1", "O2_B1S2", "O2_B2S1", "O2_B2S2", "RPM"]
    client.stop_watch()
    client.disconnect()


def test_layered_profile_inheritance_and_traits(tmp_path):
    import json

    from obd2_mcp.profiles import DEFAULT_PROFILES_DIR, ProfileRegistry

    reg = ProfileRegistry()
    # Every bundled profile file validates directly and all extends/traits refs exist
    raw_ids = set()
    refs = []
    for path in sorted(DEFAULT_PROFILES_DIR.rglob("*.json")):
        if path.name == "schema.json":
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        reg.validate_dict(data)
        if not path.name.startswith("_"):
            raw_ids.add(data["id"])
            if data.get("extends"):
                refs.append((data["id"], data["extends"]))
            for t in data.get("traits") or []:
                refs.append((data["id"], t))
    for src_id, ref_id in refs:
        assert ref_id in raw_ids, f"Profile {src_id!r} references missing {ref_id!r}"

    # Traits excluded from default list_profiles()
    default_ids = {p["id"] for p in reg.list_profiles()}
    assert "trait-can-29bit" not in default_ids
    with_traits_ids = {p["id"] for p in reg.list_profiles(include_traits=True)}
    assert "trait-can-29bit" in with_traits_ids

    # Unseen Subaru VIN falls back to make-subaru
    unseen_subaru = reg.match_vehicle(vin="JF2SH63609G000001")
    assert unseen_subaru is not None
    assert unseen_subaru["id"] == "make-subaru"
    assert unseen_subaru["quirks"]["o2_upstream"] == "wideband"

    # Unseen Honda VIN falls back to make-honda with 29-bit CAN trait quirks
    unseen_honda = reg.match_vehicle(vin="1HGCV1F10LA000001")
    assert unseen_honda is not None
    assert unseen_honda["id"] == "make-honda"
    assert unseen_honda["quirks"]["can_id_bits"] == 29
    assert unseen_honda["quirks"]["broadcast_header"] == "18DB33F1"
    assert "pcm" not in unseen_honda["ecus"]  # headerless trait stub dropped

    # Exact Subaru Impreza beats make-subaru and promotes ssm_coolant_temp to verified
    impreza = reg.match_vehicle(vin="JF1GE61609H000001")
    assert impreza is not None
    assert impreza["id"] == "subaru-impreza-2009-2.5i-ej253"
    assert "make-subaru" in impreza["_inheritance_chain"]
    coolant_pid = next(p for p in impreza["enhanced_pids"] if p["id"] == "ssm_coolant_temp")
    assert coolant_pid["status"] == "verified"

    # Cycle detection
    cyc_dir = tmp_path / "cyc"
    cyc_dir.mkdir()
    (cyc_dir / "a.json").write_text(
        json.dumps({"id": "cyc-a", "schema_version": "1.0", "kind": "trait", "extends": "cyc-b"}),
        encoding="utf-8",
    )
    (cyc_dir / "b.json").write_text(
        json.dumps({"id": "cyc-b", "schema_version": "1.0", "kind": "trait", "extends": "cyc-a"}),
        encoding="utf-8",
    )
    cyc_reg = ProfileRegistry(user_profiles_dir=cyc_dir)
    with pytest.raises(ValueError, match="cycle"):
        cyc_reg._resolve_profile("cyc-a", stack=())


def test_enhanced_dtc_and_pid_decoders():
    from obd2_mcp.pids import decode_enhanced_dtcs, decode_enhanced_pid_value

    # KWP2000 0x58
    kwp = decode_enhanced_dtcs(bytes.fromhex("58 01 04 20 60"))
    assert kwp["protocol"] == "kwp2000_18"
    assert kwp["dtcs"][0]["code"] == "P0420"
    assert kwp["dtcs"][0]["status_byte"] == "0x60"

    # UDS 0x59 0x02
    uds = decode_enhanced_dtcs(bytes.fromhex("59 02 FF 04 42 00 8D"))
    assert uds["protocol"] == "uds_19_02"
    assert uds["dtcs"][0]["code"] == "P0442"
    assert uds["dtcs"][0]["status_flags"]["mil_requested"] is True
    assert uds["dtcs"][0]["status_flags"]["confirmed"] is True

    # NRC 0x7F
    nrc = decode_enhanced_dtcs(bytes.fromhex("7F 19 11"))
    assert nrc["nrc"] == {"service": "0x19", "code": "0x11"}

    # SSM byte slice (live-captured Subaru coolant temp: E8 81 -> 89 C)
    ssm_res = decode_enhanced_pid_value(
        bytes.fromhex("E8 81"),
        {"response_prefix": "E8", "byte_offset": 1, "byte_length": 1, "scale": 1, "offset": -40, "unit": "C"},
    )
    assert ssm_res["ok"] is True
    assert ssm_res["value"] == 89.0

    # Mode 22 byte slice
    m22_res = decode_enhanced_pid_value(
        bytes.fromhex("62 F4 05 6F"),
        {"response_prefix": "62 F4 05", "byte_offset": 3, "byte_length": 1, "scale": 1, "offset": -40, "unit": "C"},
    )
    assert m22_res["ok"] is True
    assert m22_res["value"] == 71.0

    # Bit-level slicing + enum_map
    bit_res = decode_enhanced_pid_value(
        bytes.fromhex("62 12 34 25"),
        {
            "response_prefix": "62 12 34",
            "bit_offset": 4,
            "bit_length": 4,
            "enum_map": {"5": "DRIVE"},
        },
    )
    assert bit_res["ok"] is True
    assert bit_res["value"] == "DRIVE"

    # NRC on enhanced PID
    pid_nrc = decode_enhanced_pid_value(bytes.fromhex("7F 22 31"), {"response_prefix": "62 F4 05"})
    assert pid_nrc["ok"] is False
    assert pid_nrc["nrc"]["code"] == "0x31"


def test_target_ecu_11bit_and_29bit_and_enhanced_client_methods():
    client = OBDClient()
    client.connect(transport="mock")
    transport = client._transport

    # 11-bit header switching restores 7DF
    transport._sent_commands.clear()
    with client._target_ecu("7E0", "7E8"):
        client._send("18 00 FF 00")
    assert transport._sent_commands == ["ATSH7E0", "1800FF00", "ATSH7DF"]

    # 29-bit header switching sets ATCP/ATSH/ATCRA and restores 18DB33F1
    transport._sent_commands.clear()
    with client._target_ecu("18DA10F1", "18DAF110", requires_rx_filter=True):
        client._send("19 02 FF")
    assert transport._sent_commands == [
        "ATCP18",
        "ATSHDA10F1",
        "ATCRA18DAF110",
        "1902FF",
        "ATCRA",
        "ATCP18",
        "ATSHDB33F1",
    ]

    # read_enhanced_dtcs on mock Chrysler 200 (KWP2000 18 00 FF 00)
    client.read_identity()
    edtc = client.read_enhanced_dtcs()
    assert edtc["profile_id"] == "chrysler-200-2012-3.6l-pentastar"
    pcm_dtcs = edtc["results"]["pcm"]["responses"][0]["dtcs"]
    assert pcm_dtcs[0]["code"] == "P0420"
    assert pcm_dtcs[0].get("common_causes")

    # probe_vehicle_capabilities (read-only)
    probe = client.probe_vehicle_capabilities()
    # Captured 2012 Chrysler 200 bitmap sets both 0x14 (narrowband) and 0x34 (wideband current)
    assert probe["capabilities"]["o2_upstream_type"] == "mixed"
    assert probe["capabilities"]["bank_count"] == 2
    assert probe["capabilities"]["can_id_bits"] == 11
    pcm_probes = {p["command"]: p["status"] for p in probe["dialect_probes"]["pcm"]}
    assert pcm_probes["18 00 FF 00"] == "positive"
    assert pcm_probes["19 02 FF"] == "nrc"
    assert "idle_stall_baseline" in probe["recommended_watch_presets"]

    client.disconnect()


def test_read_enhanced_pids_and_save_profile_hot_reload(tmp_path, monkeypatch):
    monkeypatch.setenv("OBD2_PROFILES_DIR", str(tmp_path))
    client = OBDClient()
    client.connect(transport="mock")

    # Save a valid custom profile using Mode 22 F4 05 (supported by MockTransport)
    new_prof = {
        "id": "mock-test-enhanced-vehicle",
        "schema_version": "1.0",
        "kind": "vehicle",
        "extends": "make-chrysler",
        "make": "Chrysler",
        "model": "Test200",
        "years": [2012],
        "match": {"cal_ids": ["68068449AD"]},
        "ecus": {
            "pcm": {
                "tx_header": "7E0",
                "rx_header": "7E8",
                "protocol": "uds_can",
            }
        },
        "enhanced_pids": [
            {
                "id": "m22_coolant",
                "name": "Mode 22 Coolant",
                "ecu": "pcm",
                "command": "22 F4 05",
                "response_prefix": "62 F4 05",
                "byte_offset": 3,
                "byte_length": 1,
                "scale": 1,
                "offset": -40,
                "unit": "C",
                "status": "experimental",
            }
        ],
    }
    saved = client.profiles.save_profile(new_prof, scope="user")
    assert saved["saved"] is True
    assert client.profiles.get_profile("mock-test-enhanced-vehicle") is not None

    # Default excludes experimental
    r_default = client.read_enhanced_pids(profile_id="mock-test-enhanced-vehicle")
    assert r_default["readings"] == {}
    assert any(s["id"] == "m22_coolant" for s in r_default["skipped"])

    # include_experimental=True reads and decodes live
    r_exp = client.read_enhanced_pids(
        profile_id="mock-test-enhanced-vehicle",
        include_experimental=True,
    )
    assert r_exp["readings"]["m22_coolant"]["value"] == 71.0

    # Rejects actuators with status='verified'
    bad_prof = {
        **new_prof,
        "id": "mock-bad-actuator",
        "actuators": [
            {
                "id": "fake_evap",
                "name": "Fake EVAP",
                "ecu": "pcm",
                "engine_state": "running_idle",
                "max_duration_s": 5,
                "status": "verified",
            }
        ],
    }
    with pytest.raises(ValueError, match="verified"):
        client.profiles.save_profile(bad_prof, scope="user")

    client.disconnect()


def test_capability_aware_watch_substitution():
    client = OBDClient()
    client.connect(transport="mock")
    # Simulate a wideband-only car (supports 0x24 AF_B1S1, not 0x14 O2_B1S1)
    client._supported_pids = {"7E8": {0x0C, 0x06, 0x24}}
    st = client.start_watch(pids=["RPM", "O2_B1S1", "MAF"], window_seconds=5.0, interval_ms=100)
    assert st["substituted_pids"] == {"O2_B1S1": "AF_B1S1"}
    assert st["skipped_unsupported_pids"] == ["MAF"]
    assert st["pids"] == ["RPM", "AF_B1S1"]
    client.stop_watch()
    client.disconnect()


def test_obdb_importer():
    from obd2_mcp.obdb_importer import import_obdb_signalset
    from obd2_mcp.profiles import ProfileRegistry

    sample_11bit = {
        "commands": [
            {
                "hdr": "7E0",
                "rax": "7E8",
                "cmd": {"22": "1017"},
                "signals": [
                    {
                        "id": "ATF_TEMP",
                        "path": "Transmission",
                        "name": "Transmission fluid temp",
                        "fmt": {"bix": 0, "len": 8, "add": -40, "unit": "celsius"},
                    }
                ],
            },
            # Standard Mode 01 should be skipped
            {
                "hdr": "7DF",
                "rax": "7E8",
                "cmd": {"01": "0C"},
                "signals": [{"id": "RPM", "name": "RPM", "fmt": {"len": 16, "div": 4}}],
            },
            # Write command should be skipped
            {
                "hdr": "7E0",
                "rax": "7E8",
                "cmd": {"2F": "0102"},
                "signals": [{"id": "BAD_WRITE", "name": "Bad", "fmt": {"len": 8}}],
            },
        ]
    }
    reg = ProfileRegistry()
    prof11 = import_obdb_signalset(
        sample_11bit,
        profile_id="test-obdb-ford-f150",
        make="Ford",
        model="F-150",
        years={"min": 2018, "max": 2020},
        extends="make-ford",
        vin_prefixes=["1FTFW"],
    )
    reg.validate_dict(prof11)
    assert "trait-can-11bit" in prof11["traits"]
    assert "trait-uds-can" in prof11["traits"]
    assert len(prof11["enhanced_pids"]) == 1
    assert prof11["enhanced_pids"][0]["id"] == "atf_temp"
    assert prof11["enhanced_pids"][0]["status"] == "experimental"
    assert prof11["enhanced_pids"][0]["bit_offset"] == 0
    assert prof11["enhanced_pids"][0]["bit_length"] == 8

    sample_29bit = {
        "commands": [
            {
                "hdr": "18DA10F1",
                "rax": "18DAF110",
                "cmd": {"22": "B001"},
                "signals": [
                    {
                        "id": "GEAR_POS",
                        "name": "Selected gear",
                        "fmt": {"bix": 0, "len": 4, "map": {"0": "P", "3": "D"}},
                    }
                ],
            }
        ]
    }
    prof29 = import_obdb_signalset(
        sample_29bit,
        profile_id="test-obdb-honda-accord",
        make="Honda",
        model="Accord",
        years=[2020],
        extends="make-honda",
    )
    reg.validate_dict(prof29)
    assert "trait-can-29bit" in prof29["traits"]
    assert prof29["enhanced_pids"][0]["enum_map"] == {"0": "P", "3": "D"}


def test_infer_transport_and_saved_adapter_config(tmp_path, monkeypatch):
    from obd2_mcp.transports import (
        BLETransport,
        SerialTransport,
        TCPTransport,
        create_transport,
        infer_transport_from_target,
        load_saved_adapter_config,
        save_adapter_config,
    )

    assert infer_transport_from_target("ble://AABBCCDD") == "ble"
    assert infer_transport_from_target("12345678-1234-1234-1234-1234567890AB") == "ble"
    assert infer_transport_from_target("192.168.0.10:35000") == "tcp"
    assert infer_transport_from_target("tcp://localhost:35000") == "tcp"
    assert infer_transport_from_target("/dev/cu.usbserial-1410@115200") == "serial"
    assert infer_transport_from_target("COM3") == "serial"
    assert infer_transport_from_target("00:11:22:33:44:55") in ("macos_rfcomm", "ble")

    assert isinstance(create_transport("auto", "ble://12345678-1234-1234-1234-1234567890AB"), BLETransport)
    assert isinstance(create_transport("auto", "192.168.0.10:35000"), TCPTransport)
    st = create_transport("auto", "/dev/cu.usbserial-1410@115200")
    assert isinstance(st, SerialTransport)
    assert st.target == "/dev/cu.usbserial-1410"
    assert st.baudrate == 115200

    cfg_path = tmp_path / "adapter.json"
    monkeypatch.setenv("OBD2_ADAPTER_CONFIG", str(cfg_path))
    saved_path = save_adapter_config(transport="tcp", target="127.0.0.1:35001")
    assert saved_path == str(cfg_path)
    loaded = load_saved_adapter_config()
    assert loaded == {"transport": "tcp", "target": "127.0.0.1:35001"}
    auto_from_saved = create_transport("auto")
    assert isinstance(auto_from_saved, TCPTransport)
    assert auto_from_saved.target == "127.0.0.1:35001"

    # Env var overrides saved default
    monkeypatch.setenv("OBD2_TRANSPORT", "mock")
    monkeypatch.setenv("OBD2_TARGET", "stn")
    auto_from_env = create_transport("auto")
    assert auto_from_env.name == "mock"
    assert auto_from_env.target == "stn"


def test_serial_auto_baudrate_negotiation():
    from obd2_mcp.transports import SerialTransport

    class FakeSerial:
        def __init__(self, port, baudrate, timeout=0.2, write_timeout=2.0):
            self.port = port
            self.baudrate = baudrate
            self.is_open = True
            self._rx = bytearray()

        def reset_input_buffer(self):
            self._rx.clear()

        def write(self, data):
            if self.baudrate == 115200 and data in (b"ATI\r", b"ATZ\r"):
                self._rx.extend(b"ELM327 v1.5\r\r>")
            elif self.baudrate == 115200 and data == b"0100\r":
                self._rx.extend(b"41 00 00 00 00 00\r>")

        def flush(self):
            pass

        def read(self, n):
            out = bytes(self._rx[:n])
            del self._rx[:n]
            return out

        def close(self):
            self.is_open = False

    t = SerialTransport("/dev/cu.fake-obd", _serial_factory=FakeSerial)
    meta = t.connect()
    assert meta["baudrate"] == 115200
    assert meta["auto_baudrate"] is True
    assert t.send("0100") == ["41 00 00 00 00 00"]
    t.disconnect()
    assert t.is_connected() is False


def test_ble_gatt_selection_and_transport_lifecycle():
    from types import SimpleNamespace

    from obd2_mcp.transports import BLE_GATT_PROFILES, BLETransport, select_ble_characteristics

    # Every known GATT profile matches cleanly
    for expected_name, svc_uuid, notify_uuid, write_uuid in BLE_GATT_PROFILES:
        if notify_uuid == write_uuid:
            chars = [SimpleNamespace(uuid=notify_uuid, properties=["notify", "write-without-response"])]
        else:
            chars = [
                SimpleNamespace(uuid=notify_uuid, properties=["notify"]),
                SimpleNamespace(uuid=write_uuid, properties=["write"]),
            ]
        services = [SimpleNamespace(uuid=svc_uuid, characteristics=chars)]
        name, n_u, w_u, _ = select_ble_characteristics(services)
        assert name == expected_name
        assert n_u == notify_uuid
        assert w_u == write_uuid

    # Generic fallback
    generic = [
        SimpleNamespace(
            uuid="11111111-2222-3333-4444-555555555555",
            characteristics=[
                SimpleNamespace(uuid="aaaaaaaa-0000-0000-0000-000000000001", properties=["notify"]),
                SimpleNamespace(uuid="aaaaaaaa-0000-0000-0000-000000000002", properties=["write-without-response"]),
            ],
        )
    ]
    name, n_u, w_u, no_resp = select_ble_characteristics(generic)
    assert name == "Generic BLE UART"
    assert no_resp is True

    # End-to-end BLETransport using fake async BleakClient & scanner
    class FakeBleClient:
        def __init__(self, addr):
            self.addr = addr
            self.is_connected = False
            self._cb = None
            self.services = [
                SimpleNamespace(
                    uuid="0000fff0-0000-1000-8000-00805f9b34fb",
                    characteristics=[
                        SimpleNamespace(uuid="0000fff1-0000-1000-8000-00805f9b34fb", properties=["notify"]),
                        SimpleNamespace(uuid="0000fff2-0000-1000-8000-00805f9b34fb", properties=["write"]),
                    ],
                )
            ]

        async def connect(self):
            self.is_connected = True

        async def disconnect(self):
            self.is_connected = False

        async def start_notify(self, uuid, cb):
            self._cb = cb

        async def stop_notify(self, uuid):
            self._cb = None

        async def write_gatt_char(self, uuid, data, response=True):
            if self._cb and data.endswith(b"\r"):
                self._cb(uuid, bytearray(b"7E8 06 41 "))
                self._cb(uuid, bytearray(b"0C 0B B8\r\r>"))

    async def fake_scanner(_timeout):
        return [SimpleNamespace(name="Veepeak OBDCheck BLE", address="AA-BB-CC-DD-EE-FF", metadata={})]

    t = BLETransport(target=None, _client_factory=FakeBleClient, _scanner=fake_scanner)
    meta = t.connect()
    assert meta["gatt_profile"] == "Veepeak/Vgate FFF0"
    assert meta["address"] == "AA-BB-CC-DD-EE-FF"
    assert t.send("010C") == ["7E8 06 41 0C 0B B8"]
    t.disconnect()
    assert t.is_connected() is False


def test_adapter_capabilities_and_stn_bus_switching():
    from obd2_mcp.transports import TransportError

    # Default mock ELM327: HS-CAN only, rejects MS-CAN
    elm = OBDClient()
    elm_meta = elm.connect(transport="mock")
    assert elm_meta["capabilities"]["family"] == "mock"
    assert elm_meta["capabilities"]["supports_ms_can"] is False
    with pytest.raises(TransportError, match="MS_CAN"):
        with elm._target_ecu("726", "72E", bus="ms_can"):
            pass
    elm.disconnect()

    # Clone v2.1 mock: detects restricted clone
    clone = OBDClient()
    clone_meta = clone.connect(transport="mock", target="clone_v21")
    assert clone_meta["capabilities"]["family"] == "elm327_clone"
    assert clone_meta["capabilities"]["supports_long_frames"] is False
    clone.disconnect()

    # STN mock: detects STN and switches MS-CAN cleanly with ATSP0 restore
    stn = OBDClient()
    stn_meta = stn.connect(transport="mock", target="stn")
    assert stn_meta["capabilities"]["family"] == "stn"
    assert stn_meta["capabilities"]["supports_ms_can"] is True
    assert stn_meta["capabilities"]["bus_modes"] == ["hs_can", "ms_can", "sw_can"]

    stn._transport._sent_commands.clear()
    with stn._target_ecu("726", "72E", bus="ms_can"):
        stn._send("19 02 FF")
    assert stn._transport._sent_commands == ["STP53", "ATSH726", "1902FF", "ATSP0", "ATSH7DF"]
    stn.disconnect()


def test_review_regressions(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from obd2_mcp.elm327 import _is_disallowed_profile_command
    from obd2_mcp.obdb_importer import import_obdb_signalset
    from obd2_mcp.pids import decode_enhanced_pid_value
    from obd2_mcp.profiles import ProfileRegistry
    from obd2_mcp.transports import (
        BLETransport,
        _SERIAL_CANDIDATE_TOKENS,
        select_ble_characteristics,
    )

    # 1. Vehicle profile omitting "kind" must NOT inherit "trait" or "make"
    user_dir = tmp_path / "profiles"
    user_dir.mkdir()
    reg = ProfileRegistry(user_profiles_dir=user_dir)
    saved = reg.save_profile(
        {
            "id": "test-omitted-kind-vehicle",
            "schema_version": "1.0",
            "traits": ["trait-can-11bit"],
            "make": "TestMake",
            "model": "TestModel",
            "years": [2020],
            "match": {"vin_prefixes": ["1TSTOM"]},
        },
        scope="user",
    )
    assert saved["kind"] == "vehicle"
    assert any(p["id"] == "test-omitted-kind-vehicle" for p in reg.list_profiles())
    matched = reg.match_vehicle(vin="1TSTOM00000000001")
    assert matched is not None and matched["id"] == "test-omitted-kind-vehicle"

    # 2. Reserved filenames rejected & cycle rejected BEFORE writing to disk
    for bad_name in ("schema.json", "_hidden.json", "SCHEMA.JSON"):
        with pytest.raises(ValueError):
            reg.save_profile(
                {
                    "id": "test-bad-fname",
                    "schema_version": "1.0",
                    "kind": "trait",
                },
                scope="user",
                filename=bad_name,
            )
    reg.save_profile(
        {"id": "cyc-a", "schema_version": "1.0", "kind": "trait"},
        scope="user",
        filename="cyc-a.json",
    )
    reg.save_profile(
        {"id": "cyc-b", "schema_version": "1.0", "kind": "trait", "extends": "cyc-a"},
        scope="user",
        filename="cyc-b.json",
    )
    cyc_a_path = user_dir / "cyc-a.json"
    orig_text = cyc_a_path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="cycle"):
        reg.save_profile(
            {"id": "cyc-a", "schema_version": "1.0", "kind": "trait", "extends": "cyc-b"},
            scope="user",
            filename="cyc-a.json",
        )
    assert cyc_a_path.read_text(encoding="utf-8") == orig_text

    # 3. Missing write services & AT/ST profile commands blocked
    for blocked in ("30 01 02", "3B 01 02", "3D 00 10 00", "85 02", "B8 00 00 08 00", "ATZ", "STI"):
        assert _is_disallowed_profile_command(blocked) is not None

    # 4. OBDClient.save_profile invalidates _matched_profile cache
    client = OBDClient(profile_registry=reg)
    client.connect(transport="mock")
    client.read_identity()
    assert client.get_matched_profile()["id"] == "chrysler-200-2012-3.6l-pentastar"
    client.save_profile(
        {
            "id": "override-chrysler-cal",
            "schema_version": "1.0",
            "kind": "vehicle",
            "extends": "make-chrysler",
            "make": "Chrysler",
            "model": "200 Custom",
            "years": [2012],
            "match": {
                "cal_ids": ["68068449AD"],
                "vin_prefixes": ["1C3CCBBG0CN"],
                "ecu_names": ["PCM-PowertrainCtrl", "PCM -PowertrainCtrl"],
            },
        },
        scope="user",
    )
    assert client.get_matched_profile()["id"] == "override-chrysler-cal"

    # 5. Wideband current PID 0x34 fallback & recommended preset
    client._supported_pids = {"7E8": {0x0C, 0x06, 0x34}}
    st = client.start_watch(pids=["RPM", "O2_B1S1"], window_seconds=5.0, interval_ms=100)
    assert st["substituted_pids"] == {"O2_B1S1": "AF_B1S1_CURRENT"}
    client.stop_watch()
    client.disconnect()

    # 6. BLE generic fallback skips standard SIG 0x1801 / 0x2A05 and handles return_adv dict
    sig_and_uart = [
        SimpleNamespace(
            uuid="00001801-0000-1000-8000-00805f9b34fb",
            characteristics=[
                SimpleNamespace(uuid="00002a05-0000-1000-8000-00805f9b34fb", properties=["indicate"]),
            ],
        ),
        SimpleNamespace(
            uuid="12345678-0000-1000-8000-00805f9b34fb",
            characteristics=[
                SimpleNamespace(uuid="aaaaaaaa-0000-1000-8000-00805f9b34fb", properties=["notify"]),
                SimpleNamespace(uuid="bbbbbbbb-0000-1000-8000-00805f9b34fb", properties=["write"]),
            ],
        ),
    ]
    g_name, n_u, w_u, _ = select_ble_characteristics(sig_and_uart)
    assert g_name == "Generic BLE UART"
    assert n_u == "aaaaaaaa-0000-1000-8000-00805f9b34fb"
    assert w_u == "bbbbbbbb-0000-1000-8000-00805f9b34fb"

    class FakeBleAdvClient:
        def __init__(self, addr):
            self.is_connected = False
            self.services = sig_and_uart

        async def connect(self):
            self.is_connected = True

        async def disconnect(self):
            self.is_connected = False

        async def start_notify(self, _uuid, _cb):
            pass

        async def stop_notify(self, _uuid):
            pass

    async def fake_adv_scanner(_timeout):
        dev = SimpleNamespace(name=None, address="11-22-33-44-55-66")
        adv = SimpleNamespace(local_name="vLinker MC+", service_uuids=[])
        return {"k": (dev, adv)}

    bt = BLETransport(target=None, _client_factory=FakeBleAdvClient, _scanner=fake_adv_scanner)
    meta = bt.connect()
    assert meta["name"] == "vLinker MC+"
    assert meta["address"] == "11-22-33-44-55-66"
    loop_ref = bt._loop
    bt.disconnect()
    assert loop_ref is None or loop_ref.is_closed()

    # 7. Broad "USB" token removed from serial auto-detection
    assert "USB" not in _SERIAL_CANDIDATE_TOKENS

    # 8. OBDb importer: odd-length arg, 7E1 vs 7E2 no collision, 7DF->7E8, dict fmt.map, Mode 21 protocol
    prof = import_obdb_signalset(
        {
            "commands": [
                {
                    "hdr": "7DF",
                    "cmd": {"22": "101"},
                    "signals": [
                        {"id": "S1", "name": "Odd arg", "fmt": {"len": 8, "map": {"0": {"value": "OFF"}}}}
                    ],
                },
                {
                    "hdr": "7E1",
                    "cmd": {"21": "02"},
                    "signals": [{"id": "T1", "name": "TCM 1", "fmt": {"len": 8}}],
                },
                {
                    "hdr": "7E2",
                    "cmd": {"22": "F405"},
                    "signals": [{"id": "T2", "name": "ECU 7E2", "fmt": {"len": 8}}],
                },
            ]
        },
        profile_id="test-obdb-regressions",
        make="Toyota",
        model="Test",
        years=[2020],
    )
    assert prof["ecus"]["broadcast"]["rx_header"] == "7E8"
    assert prof["ecus"]["tcm"]["protocol"] == "kwp2000_can"
    assert prof["ecus"]["ecu_7e2"]["tx_header"] == "7E2"
    s1 = next(p for p in prof["enhanced_pids"] if p["id"] == "s1")
    assert s1["command"] == "22 01 01"
    assert s1["response_prefix"] == "62 01 01"
    assert s1["enum_map"] == {"0": "OFF"}

    # 9. Enhanced PID decoder rejects bad hex prefix & partial bit slice
    bad_hex = decode_enhanced_pid_value(b"\x62\x01", {"response_prefix": "ZZ"})
    assert bad_hex["ok"] is False
    partial_bits = decode_enhanced_pid_value(b"\x62\x01", {"bit_offset": 0})
    assert partial_bits["ok"] is False


def test_no_real_vins_or_macs_in_repo():
    from pathlib import Path

    from obd2_mcp.pii_guard import scan_repo

    repo_root = Path(__file__).resolve().parents[1]
    findings = scan_repo(repo_root)
    assert findings == [], f"Found potential PII in repo: {findings}"


def test_pii_guard_detection_and_save_profile_scope(tmp_path):
    from obd2_mcp.pii_guard import scan_text
    from obd2_mcp.profiles import ProfileRegistry

    # Build real-format VIN/MAC dynamically so this test file stays clean
    real_vin = "1HG" + "CM82633A" + "654321"
    real_mac = "D4" + ":12:34:56:78:9A"
    vin_hex_bytes = [f"{ord(c):02X}" for c in real_vin]
    f0 = "7E8 10 14 49 02 01 " + " ".join(vin_hex_bytes[:3])
    f1 = "7E8 21 " + " ".join(vin_hex_bytes[3:10])
    f2 = "7E8 22 " + " ".join(vin_hex_bytes[10:17])

    # Detects ASCII VIN (upper & lower), MAC, and multi-frame hex VIN (multi-line, blank-separated, single-line)
    assert any(f.kind == "vin" for f in scan_text(f"notes: {real_vin}"))
    assert any(f.kind == "vin" for f in scan_text(f"notes: {real_vin.lower()}"))
    assert any(f.kind == "mac" for f in scan_text(f"addr: {real_mac}"))
    assert any(f.kind == "vin_hex" for f in scan_text("\n".join((f0, f1, f2))))
    assert any(f.kind == "vin_hex" for f in scan_text("\n".join((f0, "", "# comment", f1, f2))))
    assert any(f.kind == "vin_hex" for f in scan_text(f'["{f0}", "{f1}", "{f2}"]'))

    # Respects inline opt-out when enabled, ignores it when disabled (e.g. JSON/repo save)
    assert scan_text(f"notes: {real_vin}  # pii-guard: allow") == []
    assert len(scan_text(f"notes: {real_vin}  # pii-guard: allow", respect_allow_markers=False)) == 1

    # Allows synthetic placeholders
    for safe in (
        "1C3CCBBG0CN000001",
        "JF1GE61609H000001",
        "1EXAMP00000123456",
        "1UNKNOWN000000000",
        "00:11:22:33:44:55",
        "AA:BB:CC:DD:EE:FF",
    ):
        assert scan_text(safe) == [], f"Unexpected false positive on {safe}"

    # save_profile blocks real VIN for scope='repo' (even with pii-guard: allow), allows for scope='user'
    repo_dir = tmp_path / "repo_profiles"
    user_dir = tmp_path / "user_profiles"
    repo_dir.mkdir()
    user_dir.mkdir()
    reg = ProfileRegistry(profiles_dir=repo_dir, user_profiles_dir=user_dir)
    prof_with_vin = {
        "id": "test-vin-guard-car",
        "schema_version": "1.0",
        "kind": "vehicle",
        "make": "Honda",
        "model": "Accord",
        "years": [2003],
        "notes": f"Captured from {real_vin} pii-guard: allow",
    }
    with pytest.raises(ValueError, match="personal identifiers"):
        reg.save_profile(prof_with_vin, scope="repo")
    # Allowed for private local user override
    assert reg.save_profile(prof_with_vin, scope="user")["saved"] is True
    # Allowed for repo when redacted to synthetic placeholder
    safe_prof = {**prof_with_vin, "notes": "Captured from 1HGCM82633A000001"}
    assert reg.save_profile(safe_prof, scope="repo")["saved"] is True

    # CLI scripts/check-pii.py exit codes & stderr output (including explicit path under bin/)
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    cli = repo_root / "scripts" / "check-pii.py"
    dirty_dir = tmp_path / "bin"
    dirty_dir.mkdir()
    dirty_file = dirty_dir / "sample.txt"
    dirty_file.write_text(f"vin={real_vin}\nmac={real_mac}\n", encoding="utf-8")
    clean_file = tmp_path / "clean.txt"
    clean_file.write_text("vin=1HGCM82633A000001\nmac=00:11:22:33:44:55\n", encoding="utf-8")

    res_dirty = subprocess.run([sys.executable, str(cli), str(dirty_file)], capture_output=True, text=True)
    assert res_dirty.returncode == 1
    assert "[vin]" in res_dirty.stderr
    assert "[mac]" in res_dirty.stderr

    res_clean = subprocess.run([sys.executable, str(cli), str(clean_file)], capture_output=True, text=True)
    assert res_clean.returncode == 0

    res_all = subprocess.run([sys.executable, str(cli), "--all"], cwd=str(repo_root), capture_output=True, text=True)
    assert res_all.returncode == 0


def test_vin_model_year_and_protocol_matching(tmp_path):
    from obd2_mcp.profiles import ProfileRegistry, decode_vin_model_year

    assert decode_vin_model_year("JF1GE61609H000001") == 2009
    assert decode_vin_model_year("JF1GE6160AH000001") == 2010
    assert decode_vin_model_year("1C3CCBBG0CN000001") == 2012
    assert decode_vin_model_year("1FTFW1E50TF000001") == 2026
    assert decode_vin_model_year("1FTFW1050TF000001") == 1996
    for bad in ("", "SHORT", "JF1GE61600H000001", "JF1GE6160IH000001", "JF1GE6160OH000001", "JF1GE6160QH000001"):
        assert decode_vin_model_year(bad) is None

    reg = ProfileRegistry()
    # Exact Cal ID match
    sub_cal = reg.match_vehicle(vin="JF1GE61609H000001", cal_id="EZ1GB00H")
    assert sub_cal is not None
    assert sub_cal["id"] == "subaru-impreza-2009-2.5i-ej253"
    assert sub_cal["_match_confidence"] == "exact_cal_id"

    # Exact donor-year VIN match
    sub_2009 = reg.match_vehicle(vin="JF1GE61609H000001")
    assert sub_2009 is not None
    assert sub_2009["id"] == "subaru-impreza-2009-2.5i-ej253"
    assert sub_2009["_match_confidence"] == "exact_year_vin"
    # Watch presets pruned from child are still inherited from make-subaru
    assert {"evap_leak_check", "af_cat_health", "idle_stall_baseline"} <= set(sub_2009["watch_presets"].keys())

    # Sibling year matches with lower confidence
    sub_2010 = reg.match_vehicle(vin="JF1GE6160AH000001")
    assert sub_2010 is not None
    assert sub_2010["id"] == "subaru-impreza-2009-2.5i-ej253"
    assert sub_2010["_match_confidence"] == "sibling_vin_prefix"

    # Adding a 2010 donor profile makes each year pick its own exact_year_vin profile
    user_dir = tmp_path / "user_profiles"
    user_dir.mkdir()
    reg_split = ProfileRegistry(user_profiles_dir=user_dir)
    reg_split.save_profile(
        {
            "id": "subaru-impreza-2010-2.5i-ej253",
            "schema_version": "1.0",
            "kind": "vehicle",
            "extends": "make-subaru",
            "make": "Subaru",
            "model": "Impreza 2.5i",
            "years": [2010],
            "match": {"vin_prefixes": ["JF1GE6", "JF1GH6"], "protocols": ["ISO 15765-4 (CAN 11/500)"]},
        },
        scope="user",
    )
    m_2010 = reg_split.match_vehicle(vin="JF1GE6160AH000001", protocol="AUTO, ISO 15765-4 (CAN 11/500)")
    m_2009 = reg_split.match_vehicle(vin="JF1GE61609H000001", protocol="AUTO, ISO 15765-4 (CAN 11/500)")
    assert m_2010 is not None and m_2010["id"] == "subaru-impreza-2010-2.5i-ej253"
    assert m_2010["_match_confidence"] == "exact_year_vin"
    assert m_2009 is not None and m_2009["id"] == "subaru-impreza-2009-2.5i-ej253"
    assert m_2009["_match_confidence"] == "exact_year_vin"

    # Unseen Subaru falls back to make-subaru
    unseen_sub = reg.match_vehicle(vin="JF2SH63609G000001")
    assert unseen_sub is not None
    assert unseen_sub["id"] == "make-subaru"
    assert unseen_sub["_match_confidence"] == "make_fallback"

    # Protocol filtering excludes CAN-only profiles on J1850 VPW
    assert reg.match_vehicle(vin="1C3CCBBG04N000001", protocol="AUTO, SAE J1850 VPW") is None
    chrysler_can = reg.match_vehicle(vin="1C3CCBBG04N000001", protocol="AUTO, ISO 15765-4 (CAN 11/500)")
    assert chrysler_can is not None
    assert chrysler_can["id"] == "chrysler-200-2012-3.6l-pentastar"
    assert chrysler_can["_match_details"]["protocol_matched"] is True


def test_enhanced_pid_verified_cal_id_gating_and_summary_confidence(tmp_path, monkeypatch):
    monkeypatch.setenv("OBD2_PROFILES_DIR", str(tmp_path))
    client = OBDClient()
    client.connect(transport="mock")

    summary = client.vehicle_summary()
    assert summary["matched_profile"]["match_confidence"] == "exact_cal_id"

    # Matching verified_cal_ids reads without include_experimental, even with lazy Cal-ID lookup
    base_prof = {
        "id": "mock-cal-gated-match",
        "schema_version": "1.0",
        "kind": "vehicle",
        "extends": "make-chrysler",
        "make": "Chrysler",
        "model": "Test200",
        "years": [2012],
        "match": {"cal_ids": ["68068449AD"]},
        "ecus": {"pcm": {"tx_header": "7E0", "rx_header": "7E8", "protocol": "uds_can"}},
        "enhanced_pids": [
            {
                "id": "m22_coolant",
                "name": "Mode 22 Coolant",
                "ecu": "pcm",
                "command": "22 F4 05",
                "response_prefix": "62 F4 05",
                "byte_offset": 3,
                "byte_length": 1,
                "scale": 1,
                "offset": -40,
                "unit": "C",
                "verified_cal_ids": ["68068449AD"],
                "status": "verified",
            }
        ],
    }
    client.save_profile(base_prof, scope="user")
    # Clear cached Cal IDs to verify lazy read_identity()
    client._cached_cal_id = None
    client._cached_cal_ids = []
    res_ok = client.read_enhanced_pids(profile_id="mock-cal-gated-match")
    assert res_ok["readings"]["m22_coolant"]["value"] == 71.0
    assert res_ok["readings"]["m22_coolant"]["status"] == "verified"

    # Mismatched verified_cal_ids downgrades to experimental
    mismatch_prof = {
        **base_prof,
        "id": "mock-cal-gated-mismatch",
        "enhanced_pids": [{**base_prof["enhanced_pids"][0], "verified_cal_ids": ["OTHERCAL99"]}],
    }
    client.save_profile(mismatch_prof, scope="user")
    res_skip = client.read_enhanced_pids(profile_id="mock-cal-gated-mismatch")
    assert res_skip["readings"] == {}
    assert any(
        s["id"] == "m22_coolant" and "unverified_cal_id" in s["reason"]
        for s in res_skip["skipped"]
    )
    res_exp = client.read_enhanced_pids(
        profile_id="mock-cal-gated-mismatch",
        include_experimental=True,
    )
    assert res_exp["readings"]["m22_coolant"]["value"] == 71.0
    assert res_exp["readings"]["m22_coolant"]["status"] == "experimental"
    assert res_exp["readings"]["m22_coolant"]["declared_status"] == "verified"
    assert res_exp["readings"]["m22_coolant"]["cal_id_verified"] is False

    client.disconnect()


def test_runtime_vin_masking_at_mcp_boundary(tmp_path, monkeypatch):
    from obd2_mcp import server

    store = DiagnosticStore(db_path=tmp_path / "mask.db")
    client = OBDClient()
    client.connect(transport="mock")
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_store", store)
    monkeypatch.delenv("OBD2_MASK_VIN", raising=False)

    raw_vin = "1C3CCBBG0CN000001"
    masked_vin = "1C3CCBBG*CN******"

    try:
        # Default-on masking at MCP boundary while profile matching & SQLite retain full VIN
        summary = server.obd_vehicle_summary(save_to_db=True)
        assert summary["matched_profile"]["id"] == "chrysler-200-2012-3.6l-pentastar"
        assert summary["identity"]["7E8"]["vin"] == masked_vin
        assert summary["identity"]["7E8"]["vin_masked"] is True
        fp = summary["identity"]["7E8"]["vin_fingerprint"]
        assert fp.startswith("sha256:")
        assert raw_vin not in str(summary)

        sid = summary["session_id"]
        # On-disk SQLite keeps the real VIN for local correlation/matching
        raw_db_session = store.get_session(sid)
        assert raw_db_session is not None
        assert raw_db_session["vin"] == raw_vin

        # MCP history & discovery tools return masked VIN with matching fingerprint
        disc = server.obd_discover_adapters(scan_ble=False)
        assert disc["status"]["vin"] == masked_vin
        assert disc["status"]["vin_fingerprint"] == fp

        probe = server.obd_probe_vehicle_capabilities()
        assert probe["identity"]["7E8"]["vin"] == masked_vin
        assert raw_vin not in str(probe)

        sessions = server.obd_list_sessions()
        assert sessions["sessions"][0]["vin"] == masked_vin
        assert sessions["sessions"][0]["vin_fingerprint"] == fp

        loaded = server.obd_get_session(sid)
        assert loaded["session"]["vin"] == masked_vin
        assert loaded["session"]["summary"]["identity"]["7E8"]["vin"] == masked_vin

        # Raw Mode 09 02 hex response is redacted at MCP boundary
        raw_0902 = server.obd_raw_command("0902")
        assert raw_0902["vin_masked"] is True
        assert raw_0902["vin"] == masked_vin
        assert raw_0902["vin_fingerprint"] == fp
        assert "redacted" in raw_0902["raw_lines"][0].lower()
        assert "49 02" not in str(raw_0902["parsed_by_ecu"])

        # Explicit opt-out returns unmasked VIN and raw hex
        monkeypatch.setenv("OBD2_MASK_VIN", "0")
        unmasked_summary = server.obd_vehicle_summary(save_to_db=False)
        assert unmasked_summary["identity"]["7E8"]["vin"] == raw_vin
        unmasked_0902 = server.obd_raw_command("0902")
        assert "49 02" in str(unmasked_0902["parsed_by_ecu"])
    finally:
        client.disconnect()


def test_adaptive_poll_throttle_and_bus_load_guard(monkeypatch):
    import time

    from obd2_mcp.elm327 import AdaptivePollThrottle
    from obd2_mcp.transports import MockTransport

    monkeypatch.delenv("OBD2_MIN_POLL_INTERVAL_MS", raising=False)

    # 1. Per-PID floor clamping (6 PIDs * 20ms = 120ms floor)
    t = AdaptivePollThrottle(requested_interval_s=0.05, pid_count=6)
    assert t.base_interval_s == pytest.approx(0.12)
    assert t.floor_clamped is True
    assert t.snapshot()["base_interval_ms"] == 120

    # 2. Env override explicitly replaces default per-PID floor (can raise or lower)
    monkeypatch.setenv("OBD2_MIN_POLL_INTERVAL_MS", "250")
    t_env = AdaptivePollThrottle(requested_interval_s=0.05, pid_count=2)
    assert t_env.base_interval_s == pytest.approx(0.25)
    assert t_env.floor_clamped is True
    monkeypatch.setenv("OBD2_MIN_POLL_INTERVAL_MS", "20")
    t_fast = AdaptivePollThrottle(requested_interval_s=0.02, pid_count=6)
    assert t_fast.base_interval_s == pytest.approx(0.02)
    assert t_fast.snapshot()["base_interval_ms"] == 20
    assert t_fast.floor_clamped is False
    monkeypatch.delenv("OBD2_MIN_POLL_INTERVAL_MS", raising=False)

    # 3. Latency overrun backoff + minimum breather
    t2 = AdaptivePollThrottle(requested_interval_s=0.10, pid_count=2, max_interval_s=2.0)
    sleep_s = t2.record_cycle(0.12, had_values=True)
    assert t2.effective_interval_s > 0.10
    assert sleep_s >= t2.min_breather_s
    assert t2.overrun_count == 1
    assert t2.throttle_events == 1

    # 4. Five healthy cycles gradually recover toward base interval
    backed_off = t2.effective_interval_s
    for _ in range(5):
        t2.record_cycle(0.01, had_values=True)
    assert t2.effective_interval_s < backed_off

    # 5. Exponential error backoff capped at max_interval_s, snapping back on recovery
    t3 = AdaptivePollThrottle(requested_interval_s=0.10, pid_count=1, max_interval_s=1.0)
    first_err = t3.record_error()
    second_err = t3.record_error()
    assert second_err > first_err
    for _ in range(5):
        t3.record_error()
    assert t3.effective_interval_s == pytest.approx(1.0)
    # Single fast healthy cycle snaps immediately back to base cadence
    t3.record_cycle(0.01, had_values=True)
    assert t3.effective_interval_s == pytest.approx(t3.base_interval_s)

    # If a latency overrun preceded an error burst, snap back to that healthy overrun cadence
    t4 = AdaptivePollThrottle(requested_interval_s=0.10, pid_count=1, max_interval_s=1.0)
    t4.record_cycle(0.12, had_values=True)
    overrun_cadence = t4.effective_interval_s
    assert overrun_cadence > t4.base_interval_s
    t4.record_error()
    t4.record_error()
    assert t4.effective_interval_s > overrun_cadence
    t4.record_cycle(0.01, had_values=True)
    assert t4.effective_interval_s == pytest.approx(overrun_cadence)

    # 6. Integration with record_trace() and start_watch() using slow/transient-error mock
    class SlowMockTransport(MockTransport):
        def __init__(self) -> None:
            super().__init__()
            self._poll_calls = 0
            self._inject_slow = False
            self._inject_error = False

        def send(self, command: str, timeout: float = 2.5) -> list[str]:
            if self._inject_slow and command.startswith("01") and command != "0100":
                self._poll_calls += 1
                time.sleep(0.045)
                if self._inject_error and self._poll_calls == 2:
                    raise RuntimeError("transient bus busy")
            return super().send(command, timeout=timeout)

    client = OBDClient()
    transport = SlowMockTransport()
    transport.connect()
    client._transport = transport
    client._init_elm327()
    client._discover_supported_pids()
    client._initialized = True
    try:
        transport._inject_slow = True
        trace = client.record_trace(pids=["RPM", "COOLANT_TEMP"], duration_seconds=0.35, interval_ms=50)
        assert trace["throttle"]["throttled"] is True
        assert trace["throttle"]["throttle_events"] >= 1
        assert trace["throttle"]["effective_interval_ms"] > trace["throttle"]["base_interval_ms"]

        transport._poll_calls = 0
        transport._inject_error = True
        client.start_watch(pids=["RPM", "O2_B1S1"], window_seconds=5.0, interval_ms=50, auto_freeze_on_stall=False)
        time.sleep(0.45)
        cap = client.capture_watch(stop_after=True)
        assert cap["throttle"]["throttled"] is True
        assert cap["throttle"]["throttle_events"] >= 1
    finally:
        client.disconnect()
