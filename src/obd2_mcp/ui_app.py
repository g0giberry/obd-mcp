"""MCP App resource loader and read-only payload builders for the v0.5 interactive UI."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from .analytics import (
    build_correlation_payload,
    compare_sessions,
    detect_stall_markers,
    downsample_samples,
    extract_numeric,
)
from .elm327 import OBDClient
from .pids import PID_SPECS, resolve_pid
from .storage import DiagnosticStore

DASHBOARD_APP_URI = "ui://obd2/dashboard.html"
DASHBOARD_MIME_TYPE = "text/html;profile=mcp-app"
DASHBOARD_RESOURCE_META: dict[str, Any] = {
    "ui": {
        "prefersBorder": False,
    }
}
DASHBOARD_TOOL_META: dict[str, Any] = {
    "ui": {
        "resourceUri": DASHBOARD_APP_URI,
    },
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "OBD-II Diagnostics"},
            {"type": "global", "title": "OBD-II Diagnostics"},
        ]
    },
}
APP_ONLY_META: dict[str, Any] = {
    "ui": {
        "visibility": ["app"],
    }
}

CORE_GAUGE_PIDS = [
    "RPM",
    "COOLANT_TEMP",
    "MODULE_VOLTAGE",
    "SPEED",
    "STFT_B1",
    "LTFT_B1",
    "STFT_B2",
    "LTFT_B2",
    "EVAP_VAPOR_PRESSURE",
    "EVAP_PURGE",
    "ENGINE_LOAD",
    "INTAKE_TEMP",
    "TIMING_ADVANCE",
]

_MAX_RESOURCE_BYTES = 10 * 1024 * 1024  # 10 MiB MCP App resource limit
_BOOTSTRAP_JSON_BUDGET_BYTES = 750 * 1024  # Keep CallToolResult safely below 1 MiB cap


def load_dashboard_html() -> str:
    """Load the self-contained MCP App HTML document (supports OBD2_APP_HTML override)."""
    override = os.environ.get("OBD2_APP_HTML")
    if override:
        path = Path(override).expanduser()
        if not path.is_file():
            raise RuntimeError(f"OBD2_APP_HTML points to missing file: {path}")
    else:
        path = Path(__file__).resolve().parent / "ui_assets" / "dashboard.html"
        if not path.is_file():
            raise RuntimeError(
                f"Dashboard UI bundle not found at {path}. Run ./scripts/build-ui.sh to build it."
            )

    html = path.read_text(encoding="utf-8")
    byte_len = len(html.encode("utf-8"))
    if byte_len == 0:
        raise RuntimeError(f"Dashboard UI bundle at {path} is empty.")
    if byte_len > _MAX_RESOURCE_BYTES:
        raise RuntimeError(
            f"Dashboard UI bundle at {path} exceeds 10 MiB limit ({byte_len} bytes)."
        )
    return html


def _pid_unit(name: str) -> str:
    spec = resolve_pid(name)
    if spec is not None:
        return spec.unit
    for pspec in PID_SPECS.values():
        if pspec.name == name:
            return pspec.unit
    return ""


def _flatten_sensor_gauges(sensor_readings: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    gauges: dict[str, dict[str, Any]] = {}
    if not sensor_readings:
        return gauges
    ecu_order = sorted(sensor_readings.keys(), key=lambda e: (0 if e == "7E8" else 1, e))
    primary = sensor_readings.get(ecu_order[0]) or {}
    for pid_name, info in primary.items():
        if not isinstance(info, dict):
            continue
        num = extract_numeric(info)
        if num is None:
            continue
        raw_val = info.get("value")
        display_unit = str(info.get("unit") or _pid_unit(pid_name))
        if isinstance(raw_val, dict):
            if "c" in raw_val:
                display_unit = "°C"
            elif "kmh" in raw_val:
                display_unit = "km/h"
            elif "lambda" in raw_val:
                display_unit = "λ"
            elif "voltage_v" in raw_val:
                display_unit = "V"
        gauges[pid_name] = {
            "value": round(num, 3),
            "unit": display_unit,
            "description": str(info.get("description") or pid_name),
        }
    return gauges


def _gauges_from_sample(sample: dict[str, Any]) -> dict[str, dict[str, Any]]:
    gauges: dict[str, dict[str, Any]] = {}
    for pid_name, raw_val in (sample.get("values") or {}).items():
        num = extract_numeric(raw_val)
        if num is None:
            continue
        unit = _pid_unit(pid_name)
        if isinstance(raw_val, dict):
            if "c" in raw_val:
                unit = "°C"
            elif "kmh" in raw_val:
                unit = "km/h"
            elif "lambda" in raw_val:
                unit = "λ"
            elif "voltage_v" in raw_val:
                unit = "V"
        spec = resolve_pid(pid_name)
        gauges[pid_name] = {
            "value": round(num, 3),
            "unit": unit,
            "description": spec.description if spec else pid_name,
        }
    return gauges


def build_live_poll_payload(
    client: OBDClient,
    pids: list[str] | None = None,
    poll_sensors: bool = False,
    include_watch: bool = True,
    max_points: int = 600,
) -> dict[str, Any]:
    """Build a strictly read-only live status, gauges, and rolling watch buffer snapshot."""
    status = client.status()
    connected = bool(status.get("connected"))
    watch_status = client.watch_status()
    profile_summary: dict[str, Any] | None = None
    if connected:
        try:
            prof = client.get_matched_profile()
            if prof is not None:
                profile_summary = client.profiles.summarize_profile(prof)
        except Exception:
            profile_summary = None

    gauges: dict[str, dict[str, Any]] = {}
    watch_buffer: dict[str, Any] | None = None
    stall_markers: list[dict[str, Any]] = []
    compact_events: list[dict[str, Any]] = []
    poll_error: str | None = None

    if include_watch and (watch_status.get("watching") or watch_status.get("buffered_samples", 0) > 0):
        capture = client.capture_watch(stop_after=False)
        raw_samples = capture.get("samples") or []
        downsampled = downsample_samples(raw_samples, max_points=max_points)
        stall_markers = detect_stall_markers(raw_samples)
        if raw_samples:
            gauges = _gauges_from_sample(raw_samples[-1])

        raw_events = capture.get("auto_captured_events") or []
        for idx, ev in enumerate(raw_events):
            if not isinstance(ev, dict):
                continue
            ev_samples = ev.get("samples") or []
            ev_down = downsample_samples(ev_samples, max_points=min(300, max_points))
            compact_events.append({
                "index": idx,
                "trigger": ev.get("trigger", "auto_stall"),
                "duration_seconds": ev.get("duration_seconds"),
                "sample_count": ev.get("sample_count", len(ev_samples)),
                "stall_detected_wall_time": ev.get("stall_detected_wall_time"),
                "session_id": ev.get("session_id"),
                "stall_markers": detect_stall_markers(ev_samples),
                "samples": ev_down,
                "stats": ev.get("stats") or {},
            })

        watch_buffer = {
            "duration_seconds": capture.get("duration_seconds", 0.0),
            "interval_ms": capture.get("interval_ms", watch_status.get("interval_ms", 200)),
            "sample_count": capture.get("sample_count", len(raw_samples)),
            "returned_sample_count": len(downsampled),
            "downsampled": len(downsampled) < len(raw_samples),
            "stats": capture.get("stats") or {},
            "samples": downsampled,
            "watching": bool(capture.get("watching")),
        }
    elif connected and poll_sensors:
        try:
            requested = list(pids) if pids else list(CORE_GAUGE_PIDS)
            supported = client._all_supported_pids()  # noqa: SLF001
            if supported:
                filtered = []
                for p in requested:
                    spec = resolve_pid(p)
                    if spec is not None and spec.pid in supported:
                        filtered.append(spec.name)
                if filtered:
                    requested = filtered
            if requested:
                readings = client.read_sensors(pids=requested)
                gauges = _flatten_sensor_gauges(readings.get("readings") or {})
        except Exception as exc:
            poll_error = str(exc)

    return {
        "connected": connected,
        "timestamp": time.time(),
        "status": status,
        "profile": profile_summary,
        "watch_status": watch_status,
        "gauges": gauges,
        "watch_buffer": watch_buffer,
        "stall_markers": stall_markers,
        "auto_captured_events": compact_events,
        "error": poll_error,
    }


def build_correlation_for_source(
    client: OBDClient,
    store: DiagnosticStore,
    session_id: int | None = None,
    preset: str = "auto",
    max_points: int = 1200,
) -> dict[str, Any]:
    """Compute correlation payload from a saved SQLite trace or the live watch buffer."""
    if session_id is not None:
        session = store.get_session(int(session_id))
        if session is None:
            return {"found": False, "error": f"Session #{session_id} not found."}
        if session.get("kind") != "trace":
            return {
                "found": False,
                "error": f"Session #{session_id} is kind '{session.get('kind')}', expected 'trace'.",
            }
        summary = session.get("summary") or {}
        payload = build_correlation_payload(
            samples=session.get("samples") or [],
            stats=summary.get("stats"),
            source_meta={
                "type": "session",
                "session_id": session["id"],
                "label": session.get("label"),
                "vin": session.get("vin"),
                "created_at": session.get("created_at"),
                "duration_seconds": summary.get("duration_seconds"),
            },
            max_points=max_points,
        )
        payload["found"] = True
        payload["requested_preset"] = preset
        return payload

    # Fall back to active/recent in-memory watch buffer
    capture = client.capture_watch(stop_after=False)
    samples = capture.get("samples") or []
    payload = build_correlation_payload(
        samples=samples,
        stats=capture.get("stats"),
        auto_captured_events=capture.get("auto_captured_events"),
        source_meta={
            "type": "live_watch",
            "watching": bool(capture.get("watching")),
            "duration_seconds": capture.get("duration_seconds", 0.0),
        },
        max_points=max_points,
    )
    payload["found"] = bool(samples)
    payload["requested_preset"] = preset
    return payload


def build_dashboard_bootstrap(
    client: OBDClient,
    store: DiagnosticStore,
    view: str = "live",
    session_id: int | None = None,
    compare_session_id: int | None = None,
    trace_session_id: int | None = None,
) -> dict[str, Any]:
    """Assemble the compact initial bootstrap payload for obd_open_dashboard (< 750 KiB)."""
    norm_view = (view or "live").strip().lower()
    if norm_view not in ("live", "correlation", "diff"):
        norm_view = "live"
    if compare_session_id is not None and view == "live":
        norm_view = "diff"
    elif trace_session_id is not None and view == "live":
        norm_view = "correlation"

    watch_status = client.watch_status()
    live = build_live_poll_payload(
        client=client,
        poll_sensors=bool(client.is_connected and not watch_status.get("watching")),
        include_watch=True,
        max_points=400,
    )
    recent_sessions = store.list_sessions(limit=50)

    initial_correlation: dict[str, Any] | None = None
    if trace_session_id is not None:
        initial_correlation = build_correlation_for_source(
            client, store, session_id=trace_session_id, max_points=600
        )
    elif norm_view == "correlation":
        if (live.get("watch_buffer") or {}).get("sample_count", 0) > 0:
            initial_correlation = build_correlation_for_source(
                client, store, session_id=None, max_points=600
            )
        else:
            latest_trace = next(
                (s for s in recent_sessions if s.get("kind") == "trace"),
                None,
            )
            if latest_trace is not None:
                initial_correlation = build_correlation_for_source(
                    client, store, session_id=int(latest_trace["id"]), max_points=600
                )

    initial_diff: dict[str, Any] | None = None
    if session_id is not None and compare_session_id is not None:
        before = store.get_session(int(session_id))
        after = store.get_session(int(compare_session_id))
        if before is not None and after is not None:
            initial_diff = compare_sessions(before, after)

    payload: dict[str, Any] = {
        "initial_view": norm_view,
        "live": live,
        "recent_sessions": recent_sessions,
        "initial_correlation": initial_correlation,
        "initial_diff": initial_diff,
        "selected_trace_session_id": trace_session_id,
        "selected_before_session_id": session_id,
        "selected_after_session_id": compare_session_id,
    }

    # Enforce strict trajectory payload size budget (< 750 KiB).
    raw_len = len(json.dumps(payload).encode("utf-8"))
    if raw_len > _BOOTSTRAP_JSON_BUDGET_BYTES:
        if payload["live"].get("watch_buffer"):
            wb = payload["live"]["watch_buffer"]
            wb["samples"] = downsample_samples(wb.get("samples") or [], max_points=120)
            wb["returned_sample_count"] = len(wb["samples"])
            wb["downsampled"] = True
        for ev in payload["live"].get("auto_captured_events") or []:
            ev["samples"] = downsample_samples(ev.get("samples") or [], max_points=80)
        if payload.get("initial_correlation") and isinstance(payload["initial_correlation"], dict):
            corr_series = payload["initial_correlation"].get("series") or {}
            for sdata in corr_series.values():
                pts = sdata.get("points") or []
                if len(pts) > 150:
                    step = max(1, len(pts) // 150)
                    sdata["points"] = pts[::step]
    return payload


def summarize_bootstrap_text(payload: dict[str, Any]) -> str:
    """Create a concise model-facing text summary from an already-finalized (masked) payload."""
    live = payload.get("live") or {}
    connected = bool(live.get("connected"))
    status = live.get("status") or {}
    watch = live.get("watch_status") or {}
    sessions = payload.get("recent_sessions") or []

    parts = [f"Opened OBD-II Diagnostics dashboard (view={payload.get('initial_view', 'live')})."]
    if connected:
        transport = status.get("transport") or "unknown"
        vin = status.get("vin")
        prof = (live.get("profile") or {}).get("name")
        desc = f"Connected via {transport}"
        if prof:
            desc += f" ({prof})"
        if vin:
            desc += f", VIN {vin}"
        parts.append(desc + ".")
    else:
        parts.append("No adapter connected; showing saved SQLite history.")

    if watch.get("watching"):
        parts.append(
            f"Rolling watch active ({watch.get('buffered_samples', 0)} buffered samples, "
            f"{watch.get('auto_captured_event_count', 0)} stall event(s))."
        )
    parts.append(f"{len(sessions)} recent session(s) available in history.")
    if payload.get("initial_diff"):
        highlights = (payload["initial_diff"].get("highlights") or [])[:3]
        if highlights:
            parts.append("Diff highlights: " + "; ".join(highlights))
    return " ".join(parts)
