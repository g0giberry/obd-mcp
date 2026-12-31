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


def test_safety_guards():
    client = OBDClient()
    client.connect(transport="mock")

    # Raw write/reset/clear blocked by default
    for blocked in ("04", "11 01", "14 FF FF FF", "2E F1 90 00", "31 01 02 03"):
        with pytest.raises(PermissionError):
            client.raw_command(blocked, allow_write=False)

    # Read-only Mode 22 allowed
    res = client.raw_command("22 F4 05", allow_write=False)
    assert res["command"] == "22 F4 05"

    # clear_dtcs requires confirm=True
    denied = client.clear_dtcs(confirm=False)
    assert denied["cleared"] is False

    # clear_dtcs with confirm=True succeeds on mock (speed == 0)
    cleared = client.clear_dtcs(confirm=True)
    assert cleared["cleared"] is True
    assert client.read_dtcs(include_freeze_frame=False)["stored"] == []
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
    from pathlib import Path

    from obd2_mcp.profiles import DEFAULT_PROFILES_DIR, ProfileRegistry

    reg = ProfileRegistry()
    # Validate _template.json directly against schema.json
    template_path = DEFAULT_PROFILES_DIR / "_template.json"
    with template_path.open("r", encoding="utf-8") as fh:
        reg.validate_dict(json.load(fh))

    profiles = reg.list_profiles()
    assert any(p["id"] == "chrysler-200-2012-3.6l-pentastar" for p in profiles)

    by_vin = reg.match_vehicle(vin="1C3CCBBG0CN000001")
    assert by_vin is not None
    assert by_vin["id"] == "chrysler-200-2012-3.6l-pentastar"

    by_cal = reg.match_vehicle(cal_id="68068449AD")
    assert by_cal is not None
    assert by_cal["id"] == "chrysler-200-2012-3.6l-pentastar"

    assert reg.match_vehicle(vin="1UNKNOWN000000000") is None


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
