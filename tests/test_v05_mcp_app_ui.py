"""Tests for v0.5 Interactive MCP App UI, correlation analytics, and repair diffs."""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path

import pytest

from obd2_mcp import analytics, server, storage, ui_app
from obd2_mcp.elm327 import OBDClient

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> storage.DiagnosticStore:
    db_path = tmp_path / "test_history.db"
    safety_path = tmp_path / "safety.json"
    monkeypatch.setenv("OBD2_DB_PATH", str(db_path))
    monkeypatch.setenv("OBD2_SAFETY_CONFIG_PATH", str(safety_path))
    test_store = storage.DiagnosticStore(db_path=db_path)
    test_client = OBDClient()
    monkeypatch.setattr(server, "_store", test_store)
    monkeypatch.setattr(server, "_client", test_client)
    return test_store


def test_mcp_app_resource_and_tool_metadata():
    async def _run() -> None:
        resources = await server.mcp.list_resources()
        by_uri = {str(r.uri): r for r in resources}
        assert ui_app.DASHBOARD_APP_URI in by_uri
        res = by_uri[ui_app.DASHBOARD_APP_URI]
        assert res.mime_type == "text/html;profile=mcp-app"
        assert res.meta == {"ui": {"prefersBorder": False}}

        contents = await server.mcp.read_resource(ui_app.DASHBOARD_APP_URI)
        assert len(contents) == 1
        html = contents[0].content
        assert isinstance(html, str)
        assert len(html.encode("utf-8")) > 1000
        assert len(html.encode("utf-8")) < 10 * 1024 * 1024
        # Default CSP blocks external scripts/stylesheets.
        lower = html.lower()
        assert '<script src="http' not in lower
        assert '<link href="http' not in lower
        assert "/*__inline_css__*/" not in lower
        assert "/*__inline_js__*/" not in lower

        tools = await server.mcp.list_tools()
        tool_map = {t.name: t for t in tools}

        dash = tool_map["obd_open_dashboard"]
        assert dash.meta is not None
        assert dash.meta["ui"]["resourceUri"] == ui_app.DASHBOARD_APP_URI
        entrypoints = dash.meta["com.google.antigravity/ui"]["entrypoints"]
        ep_types = {ep["type"] for ep in entrypoints}
        assert ep_types == {"aux_pane", "global"}

        app_only_expected = {
            "obd_ui_poll_live",
            "obd_ui_get_correlation",
            "obd_ui_list_sessions",
            "obd_ui_get_session",
        }
        for name in app_only_expected:
            assert name in tool_map, f"Missing app-only tool {name}"
            assert tool_map[name].meta == {"ui": {"visibility": ["app"]}}
            assert tool_map[name].output_schema is not None

        # Safety boundary: NO write, clear, raw-write, or bidirectional actuator tool may be app-visible.
        forbidden_prefixes = (
            "obd_clear_dtcs",
            "obd_raw_command",
            "obd_test_",
            "obd_routine_",
            "obd_probe_bidirectional_",
            "obd_verify_actuator_",
        )
        for name, tool in tool_map.items():
            vis = (tool.meta or {}).get("ui", {}).get("visibility") or []
            if name.startswith(forbidden_prefixes):
                assert "app" not in vis, f"Dangerous tool {name} must not have app visibility!"

    asyncio.run(_run())


def test_dashboard_html_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    custom = tmp_path / "custom.html"
    custom.write_text("<html><body>override</body></html>", encoding="utf-8")
    monkeypatch.setenv("OBD2_APP_HTML", str(custom))
    assert ui_app.load_dashboard_html() == "<html><body>override</body></html>"


def test_frontend_source_safety_boundaries():
    ui_src = REPO_ROOT / "ui" / "src"
    forbidden = (
        "obd_clear_dtcs",
        "obd_raw_command",
        "obd_test_",
        "obd_routine_",
        "obd_verify_actuator_",
        "obd_probe_bidirectional_",
        "localStorage",
        "sessionStorage",
        "indexedDB",
        "document.cookie",
    )
    for path in ui_src.rglob("*.ts"):
        text = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in text, f"Forbidden token {token!r} found in {path}"


def test_open_dashboard_disconnected_and_connected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _make_isolated_env(tmp_path, monkeypatch)

    # Disconnected empty-argument entrypoint launch {} must succeed.
    res_off = server.obd_open_dashboard()
    assert res_off.structured_content is not None
    assert res_off.structured_content["initial_view"] == "live"
    assert res_off.structured_content["live"]["connected"] is False
    assert len(res_off.content) == 1
    assert "No adapter connected" in res_off.content[0].text
    assert len(json.dumps(res_off.structured_content).encode("utf-8")) < 1024 * 1024

    # Connected to mock simulator.
    server._client.connect(transport="mock")
    try:
        res_on = server.obd_open_dashboard()
        sc = res_on.structured_content
        assert sc is not None
        assert sc["live"]["connected"] is True
        assert "RPM" in sc["live"]["gauges"]
        assert len(json.dumps(sc).encode("utf-8")) < 1024 * 1024
    finally:
        server._client.disconnect()


def test_vin_masking_on_all_ui_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = _make_isolated_env(tmp_path, monkeypatch)
    real_vin = "1C3CCBBG0CN000001"
    monkeypatch.setenv("OBD2_MASK_VIN", "1")

    s1 = store.save_snapshot(
        {"dtcs": {"stored": [{"code": "P0420", "description": "Cat"}]}, "sensors": {"7E8": {"RPM": {"value": 750, "unit": "rpm"}}}},
        vin=real_vin,
        transport="mock",
        label="Before",
    )
    s2 = store.save_snapshot(
        {"dtcs": {"stored": []}, "sensors": {"7E8": {"RPM": {"value": 720, "unit": "rpm"}}}},
        vin=real_vin,
        transport="mock",
        label="After",
    )

    server._client.connect(transport="mock")
    server._client._cached_vin = real_vin
    try:
        dash = server.obd_open_dashboard(session_id=s1, compare_session_id=s2)
        assert real_vin not in dash.content[0].text
        assert real_vin not in json.dumps(dash.structured_content)

        diff = server.obd_compare_sessions(s1, s2)
        assert real_vin not in json.dumps(diff)

        live = server.obd_ui_poll_live(poll_sensors=True)
        assert real_vin not in json.dumps(live)

        sessions = server.obd_ui_list_sessions()
        assert real_vin not in json.dumps(sessions)

        one = server.obd_ui_get_session(s1)
        assert real_vin not in json.dumps(one)
    finally:
        server._client.disconnect()


def test_analytics_o2_narrowband_and_wideband_correlation():
    # Bank 1 healthy (steady downstream ~0.70V), Bank 2 mirroring upstream.
    samples = []
    for i in range(40):
        t = round(i * 0.25, 2)
        up = 0.80 if (i // 2) % 2 == 0 else 0.15
        b1s2 = 0.70 + 0.02 * math.sin(i * 0.4)
        b2s2 = 0.78 if (i // 2) % 2 == 0 else 0.18
        samples.append({
            "t": t,
            "values": {
                "O2_B1S1": up,
                "O2_B1S2": round(b1s2, 3),
                "O2_B2S1": up,
                "O2_B2S2": b2s2,
            },
        })

    payload = analytics.build_correlation_payload(samples)
    assert payload["recommended_plot"] == "o2_catalyst"
    o2 = payload["o2_catalyst"]
    assert o2["available"] is True
    assert o2["banks"]["bank1"]["assessment"] == "healthy_steady_downstream"
    assert o2["banks"]["bank2"]["assessment"] == "high_downstream_mirroring"
    assert o2["banks"]["bank1"]["upstream"]["switches_across_0_45v"] > 5
    assert o2["banks"]["bank2"]["switch_ratio_s2_to_s1"] == 1.0

    # Wideband A/F support (Subaru style AF_B1S1 + O2_B1S2).
    wb_samples = [
        {"t": i * 0.5, "values": {"AF_B1S1": {"lambda": 1.0 + 0.01 * (i % 2)}, "O2_B1S2": 0.68}}
        for i in range(10)
    ]
    wb_payload = analytics.build_correlation_payload(wb_samples)
    assert wb_payload["o2_catalyst"]["banks"]["bank1"]["wideband"] is True
    assert wb_payload["o2_catalyst"]["banks"]["bank1"]["upstream_pid"] == "AF_B1S1"


def test_analytics_evap_correlation_and_leak_decay():
    samples = []
    for i in range(30):
        t = float(i)
        if i < 10:
            purge = 0.0
            vp = -2.0 + 0.1 * i  # decaying toward 0 while closed
            stft_b1 = 2.0
        elif i < 20:
            purge = 40.0
            vp = -1.0 - 0.1 * (i - 10)
            stft_b1 = -8.0  # rich pull when purge opens
        else:
            purge = 0.0
            vp = -2.0 + 0.15 * (i - 20)
            stft_b1 = 2.5
        samples.append({
            "t": t,
            "values": {
                "EVAP_PURGE": purge,
                "EVAP_VAPOR_PRESSURE": round(vp, 3),
                "STFT_B1": stft_b1,
                "RPM": 750.0,
            },
        })

    payload = analytics.build_correlation_payload(samples)
    assert payload["recommended_plot"] == "evap_fuel_trim"
    ev = payload["evap_fuel_trim"]
    assert ev["available"] is True
    assert ev["stft_b1_purge_delta_pct"] is not None
    assert ev["stft_b1_purge_delta_pct"] < -9.0
    assert ev["evap_vp_closed_purge_slope_per_s"] is not None
    assert ev["evap_vp_closed_purge_slope_per_s"] > 0.0
    assert ev["purge_stft_b1_r"] is not None
    assert ev["purge_stft_b1_r"] < -0.9


def test_stall_marker_detection_and_extrema_preserving_downsample():
    samples = []
    for i in range(2000):
        rpm = 800.0
        volt = 14.1
        if i == 1000:
            rpm = 50.0  # abrupt single-sample stall dip!
            volt = 11.4
        elif 1001 <= i <= 1010:
            rpm = 0.0
            volt = 11.8
        samples.append({"t": round(i * 0.05, 3), "values": {"RPM": rpm, "MODULE_VOLTAGE": volt}})

    markers = analytics.detect_stall_markers(samples)
    assert len(markers) == 1
    assert markers[0]["stall_drop_t"] == pytest.approx(50.0, abs=0.1)
    assert markers[0]["min_rpm"] == 0.0
    assert markers[0]["min_voltage_v"] == pytest.approx(11.4, abs=0.05)

    down = analytics.downsample_samples(samples, max_points=400)
    assert len(down) <= 400
    assert down[0]["t"] == samples[0]["t"]
    assert down[-1]["t"] == samples[-1]["t"]
    min_rpm_after = min(s["values"]["RPM"] for s in down)
    assert min_rpm_after == 0.0


def test_compare_sessions_snapshot_mode06_trace_and_cross_vin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    store = _make_isolated_env(tmp_path, monkeypatch)
    vin_a = "1C3CCBBG0CN000001"
    vin_b = "JF1GH61609H000001"

    # Snapshot before vs after (DTC resolved, readiness completed, embedded Mode 06 fixed)
    snap_before = store.save_snapshot(
        {
            "dtcs": {
                "stored": [{"code": "P0420", "description": "Catalyst Efficiency Low"}],
                "pending": [{"code": "P0456", "description": "EVAP Very Small Leak"}],
                "permanent": [],
            },
            "readiness": {"7E8": {"mil_on": True, "monitors": {"catalyst": {"supported": True, "complete": False}}}},
            "sensors": {"7E8": {"STFT_B1": {"value": 8.0, "unit": "%"}, "LTFT_B1": {"value": 12.0, "unit": "%"}}},
            "mode06": {
                "results": {
                    "7E8": [
                        {"mid": "0x22", "mid_name": "Catalyst Monitor Bank 2", "tid": "0x80", "uasid": "0x05", "value": 0.065, "min": 0.0, "max": 0.031, "unit": "ratio", "passed": False}
                    ]
                }
            },
        },
        vin=vin_a,
        transport="mock",
        label="Pre-repair snapshot",
    )
    snap_after = store.save_snapshot(
        {
            "dtcs": {
                "stored": [],
                "pending": [{"code": "P0456", "description": "EVAP Very Small Leak"}],
                "permanent": [],
            },
            "readiness": {"7E8": {"mil_on": False, "monitors": {"catalyst": {"supported": True, "complete": True}}}},
            "sensors": {"7E8": {"STFT_B1": {"value": 1.0, "unit": "%"}, "LTFT_B1": {"value": 2.0, "unit": "%"}}},
            "mode06": {
                "results": {
                    "7E8": [
                        {"mid": "0x22", "mid_name": "Catalyst Monitor Bank 2", "tid": "0x80", "uasid": "0x05", "value": 0.018, "min": 0.0, "max": 0.031, "unit": "ratio", "passed": True}
                    ]
                }
            },
        },
        vin=vin_a,
        transport="mock",
        label="Post-repair snapshot",
    )
    diff = server.obd_compare_sessions(snap_before, snap_after)
    assert diff["found"] is True
    assert diff["same_vin"] is True
    assert diff["vin_mismatch_warning"] is False
    assert [d["code"] for d in diff["dtcs"]["stored"]["resolved"]] == ["P0420"]
    assert [d["code"] for d in diff["dtcs"]["pending"]["persisting"]] == ["P0456"]
    assert diff["mode06"]["fixed_count"] == 1
    assert diff["mode06"]["rows"][0]["status_change"] == "fixed"
    assert diff["mode06"]["rows"][0]["margin_delta"] is not None
    assert diff["mode06"]["rows"][0]["margin_delta"] > 0
    assert diff["readiness"]["became_complete"] == ["catalyst"]

    # Mode 06 persistence via obd_read_mode06(save_to_db=True)
    server._client.connect(transport="mock")
    try:
        m06_res = server.obd_read_mode06(save_to_db=True, label="Baseline Mode 06")
        assert "session_id" in m06_res
        listed = server.obd_ui_list_sessions(kind="mode06")
        assert len(listed["sessions"]) == 1
        assert listed["sessions"][0]["preview"]["failed_count"] >= 1
    finally:
        server._client.disconnect()

    # Trace vs Trace with O2 switching deltas
    tr1 = store.save_trace(
        {"sample_count": 10, "duration_seconds": 5.0, "stats": {"O2_B1S2": {"unit": "V", "count": 10, "min": 0.1, "max": 0.85, "mean": 0.45, "std": 0.25, "amplitude_v": 0.75, "switches_across_0_45v": 8}}},
        samples=[{"t": 0.0, "values": {"O2_B1S2": 0.2}}],
        vin=vin_a,
    )
    tr2 = store.save_trace(
        {"sample_count": 10, "duration_seconds": 5.0, "stats": {"O2_B1S2": {"unit": "V", "count": 10, "min": 0.65, "max": 0.75, "mean": 0.70, "std": 0.03, "amplitude_v": 0.10, "switches_across_0_45v": 0}}},
        samples=[{"t": 0.0, "values": {"O2_B1S2": 0.7}}],
        vin=vin_b,
    )
    tr_diff = server.obd_compare_sessions(tr1, tr2)
    assert tr_diff["same_vin"] is False
    assert tr_diff["vin_mismatch_warning"] is True
    o2_row = next(r for r in tr_diff["sensors"] if r["pid"] == "O2_B1S2")
    assert o2_row["delta_switches"] == -8
    assert o2_row["delta_amplitude_v"] == pytest.approx(-0.65, abs=1e-4)


def test_live_watch_poll_does_not_write_to_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = _make_isolated_env(tmp_path, monkeypatch)
    server._client.connect(transport="mock")
    try:
        server.obd_start_watch(pids=["RPM", "O2_B1S1", "MODULE_VOLTAGE"], window_seconds=10.0, interval_ms=50)
        import time

        time.sleep(0.25)
        poll = server.obd_ui_poll_live(include_watch=True)
        assert poll["connected"] is True
        assert poll["watch_status"]["watching"] is True
        assert poll["watch_buffer"] is not None
        assert poll["watch_buffer"]["sample_count"] >= 1
        assert store.list_sessions() == []
    finally:
        server.obd_stop_watch(save_final=False)
        server._client.disconnect()
