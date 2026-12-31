"""Pure-Python telemetry analytics, correlation metrics, downsampling, and session diffs."""

from __future__ import annotations

import math
import statistics
from typing import Any

from .pids import PID_SPECS, resolve_pid

_EXTREMA_PRIORITY_PIDS = (
    "RPM",
    "EVAP_VAPOR_PRESSURE",
    "O2_B1S1",
    "O2_B1S2",
    "O2_B2S1",
    "O2_B2S2",
    "STFT_B1",
    "STFT_B2",
)

_NARROWBAND_O2_THRESHOLD_V = 0.45
_PURGE_ACTIVE_THRESHOLD_PCT = 5.0


def extract_numeric(value: Any) -> float | None:
    """Extract a finite float from raw OBD-II sensor/sample values or compound dicts."""
    if isinstance(value, dict) and "value" in value and len(value) <= 4:
        # Unwrap {"value": ..., "unit": ..., "description": ...}
        if "unit" in value or "description" in value:
            value = value["value"]
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return None if math.isnan(num) or math.isinf(num) else num
    if isinstance(value, dict):
        for key in ("lambda", "voltage_v", "current_ma", "c", "kmh", "km"):
            if key in value:
                v = value[key]
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    num = float(v)
                    return None if math.isnan(num) or math.isinf(num) else num
    return None


def _pid_unit(pid_name: str, stats: dict[str, Any] | None = None) -> str:
    if isinstance(stats, dict):
        entry = stats.get(pid_name)
        if isinstance(entry, dict) and entry.get("unit"):
            return str(entry["unit"])
    spec = resolve_pid(pid_name)
    if spec is not None:
        return spec.unit
    for pspec in PID_SPECS.values():
        if pspec.name == pid_name:
            return pspec.unit
    return ""


def _choose_extrema_pid(samples: list[dict[str, Any]]) -> str | None:
    present: set[str] = set()
    for sample in samples[: min(20, len(samples))]:
        vals = sample.get("values") or {}
        for k, v in vals.items():
            if extract_numeric(v) is not None:
                present.add(k)
    for pid in _EXTREMA_PRIORITY_PIDS:
        if pid in present:
            return pid
    if present:
        return sorted(present)[0]
    return None


def downsample_samples(
    samples: list[dict[str, Any]],
    max_points: int = 1200,
) -> list[dict[str, Any]]:
    """Downsample time-series samples while preserving first, last, and bucket min/max extrema."""
    n = len(samples)
    if n <= max_points or max_points < 4:
        return list(samples)

    primary_pid = _choose_extrema_pid(samples)
    interior_count = n - 2
    # Each bucket contributes up to 2 points (min & max).
    bucket_count = max(1, (max_points - 2) // 2)
    bucket_size = interior_count / bucket_count

    keep_indices: set[int] = {0, n - 1}
    for b in range(bucket_count):
        start = 1 + int(math.floor(b * bucket_size))
        end = 1 + int(math.floor((b + 1) * bucket_size))
        if end <= start:
            end = min(n - 1, start + 1)
        if start >= n - 1:
            break

        if primary_pid is None:
            keep_indices.add(start)
            continue

        min_idx: int | None = None
        max_idx: int | None = None
        min_val = math.inf
        max_val = -math.inf
        for idx in range(start, min(end, n - 1)):
            vals = samples[idx].get("values") or {}
            num = extract_numeric(vals.get(primary_pid))
            if num is None:
                continue
            if num < min_val:
                min_val = num
                min_idx = idx
            if num > max_val:
                max_val = num
                max_idx = idx
        if min_idx is not None:
            keep_indices.add(min_idx)
        if max_idx is not None:
            keep_indices.add(max_idx)
        if min_idx is None and max_idx is None:
            keep_indices.add(start)

    ordered = sorted(keep_indices)
    if len(ordered) > max_points:
        # Preserve first/last and evenly trim interior indices if rounded buckets exceeded cap.
        step = (len(ordered) - 2) / max(1, max_points - 2)
        trimmed = [ordered[0]]
        for i in range(max_points - 2):
            pos = 1 + int(math.floor(i * step))
            if pos < len(ordered) - 1:
                trimmed.append(ordered[pos])
        trimmed.append(ordered[-1])
        ordered = sorted(set(trimmed))

    return [samples[i] for i in ordered]


def detect_stall_markers(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Detect RPM >= 300 -> < 150 stall drop events and compute pre/post-stall windows."""
    markers: list[dict[str, Any]] = []
    saw_running = False

    times: list[float] = []
    rpms: list[float | None] = []
    volts: list[float | None] = []
    for sample in samples:
        vals = sample.get("values") or {}
        times.append(float(sample.get("t", 0.0)))
        rpms.append(extract_numeric(vals.get("RPM")))
        volts.append(extract_numeric(vals.get("MODULE_VOLTAGE")))

    for idx, rpm in enumerate(rpms):
        if rpm is None:
            continue
        if rpm >= 300.0:
            saw_running = True
        elif saw_running and rpm < 150.0:
            drop_t = times[idx]
            pre_start = max(times[0], drop_t - 5.0)
            post_end = min(times[-1], drop_t + 3.0)

            pre_rpms = [
                r
                for t, r in zip(times[:idx], rpms[:idx])
                if r is not None and t >= pre_start
            ]
            win_rpms = [
                r
                for t, r in zip(times, rpms)
                if r is not None and pre_start <= t <= post_end
            ]
            win_volts = [
                v
                for t, v in zip(times, volts)
                if v is not None and pre_start <= t <= post_end
            ]

            markers.append({
                "stall_drop_t": round(drop_t, 3),
                "pre_stall_start_t": round(pre_start, 3),
                "post_stall_end_t": round(post_end, 3),
                "pre_stall_mean_rpm": round(statistics.fmean(pre_rpms), 1) if pre_rpms else None,
                "min_rpm": round(min(win_rpms), 1) if win_rpms else round(rpm, 1),
                "min_voltage_v": round(min(win_volts), 2) if win_volts else None,
            })
            saw_running = False

    return markers


def _series_basic_stats(values: list[float], is_narrowband_o2: bool = False) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    out: dict[str, Any] = {
        "count": len(values),
        "min": round(min(values), 4),
        "max": round(max(values), 4),
        "mean": round(statistics.fmean(values), 4),
        "std": round(statistics.pstdev(values), 4) if len(values) > 1 else 0.0,
        "amplitude": round(max(values) - min(values), 4),
    }
    if is_narrowband_o2:
        switches = 0
        prev_high = values[0] >= _NARROWBAND_O2_THRESHOLD_V
        for v in values[1:]:
            high = v >= _NARROWBAND_O2_THRESHOLD_V
            if high != prev_high:
                switches += 1
                prev_high = high
        pct_above = (sum(1 for v in values if v >= _NARROWBAND_O2_THRESHOLD_V) / len(values)) * 100.0
        out["switches_across_0_45v"] = switches
        out["pct_above_0_45v"] = round(pct_above, 1)
    return out


def _linear_slope(points: list[tuple[float, float]]) -> float | None:
    if len(points) < 2:
        return None
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    x_mean = statistics.fmean(xs)
    y_mean = statistics.fmean(ys)
    denom = sum((x - x_mean) ** 2 for x in xs)
    if denom <= 1e-12:
        return None
    num = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys))
    return round(num / denom, 5)


def _pearson_r(pairs: list[tuple[float, float]]) -> float | None:
    if len(pairs) < 3:
        return None
    xs = [p[0] for p in pairs]
    ys = [p[1] for p in pairs]
    x_mean = statistics.fmean(xs)
    y_mean = statistics.fmean(ys)
    dx = [x - x_mean for x in xs]
    dy = [y - y_mean for y in ys]
    denom_x = sum(a * a for a in dx)
    denom_y = sum(b * b for b in dy)
    denom = math.sqrt(denom_x * denom_y)
    if denom <= 1e-12:
        return None
    return round(sum(a * b for a, b in zip(dx, dy)) / denom, 4)


def _compute_o2_catalyst(
    full_values: dict[str, list[float]],
) -> dict[str, Any]:
    banks: dict[str, dict[str, Any]] = {}
    bank_specs = (
        ("bank1", ("O2_B1S1", "AF_B1S1", "AF_B1S1_CURRENT"), "O2_B1S2"),
        ("bank2", ("O2_B2S1", "AF_B2S1", "AF_B2S1_CURRENT"), "O2_B2S2"),
    )
    for bank_key, upstream_candidates, downstream_pid in bank_specs:
        upstream_pid = next(
            (pid for pid in upstream_candidates if full_values.get(pid)),
            None,
        )
        downstream_present = bool(full_values.get(downstream_pid))
        if not upstream_pid and not downstream_present:
            continue

        wideband = bool(upstream_pid and upstream_pid.startswith("AF_"))
        upstream_stats = (
            _series_basic_stats(
                full_values[upstream_pid],
                is_narrowband_o2=(not wideband),
            )
            if upstream_pid
            else None
        )
        downstream_stats = (
            _series_basic_stats(
                full_values[downstream_pid],
                is_narrowband_o2=True,
            )
            if downstream_present
            else None
        )

        amp_ratio: float | None = None
        switch_ratio: float | None = None
        downstream_amp: float | None = (
            downstream_stats.get("amplitude") if downstream_stats else None
        )

        if upstream_stats and downstream_stats and not wideband:
            up_amp = upstream_stats.get("amplitude", 0.0)
            if up_amp > 1e-6:
                amp_ratio = round(downstream_stats["amplitude"] / up_amp, 3)
            up_sw = upstream_stats.get("switches_across_0_45v", 0)
            if up_sw > 0:
                switch_ratio = round(downstream_stats["switches_across_0_45v"] / up_sw, 3)

        if downstream_stats is None:
            assessment = "insufficient_channels"
        elif downstream_stats.get("count", 0) < 3:
            assessment = "insufficient_channels"
        elif (
            (amp_ratio is not None and amp_ratio >= 0.70)
            or (switch_ratio is not None and switch_ratio >= 0.65)
            or (downstream_amp is not None and downstream_amp >= 0.50 and downstream_stats.get("switches_across_0_45v", 0) >= 3)
        ):
            assessment = "high_downstream_mirroring"
        elif (
            (amp_ratio is not None and amp_ratio >= 0.35)
            or (downstream_amp is not None and downstream_amp >= 0.25)
        ):
            assessment = "moderate_downstream_activity"
        else:
            assessment = "healthy_steady_downstream"

        banks[bank_key] = {
            "upstream_pid": upstream_pid,
            "downstream_pid": downstream_pid if downstream_present else None,
            "wideband": wideband,
            "upstream": upstream_stats,
            "downstream": downstream_stats,
            "downstream_amplitude_v": downstream_amp,
            "amplitude_ratio_s2_to_s1": amp_ratio,
            "switch_ratio_s2_to_s1": switch_ratio,
            "assessment": assessment,
        }

    bank_delta_amp: float | None = None
    b1_amp = banks.get("bank1", {}).get("downstream_amplitude_v")
    b2_amp = banks.get("bank2", {}).get("downstream_amplitude_v")
    if isinstance(b1_amp, (int, float)) and isinstance(b2_amp, (int, float)):
        bank_delta_amp = round(float(b1_amp) - float(b2_amp), 4)

    return {
        "available": bool(banks),
        "threshold_v": _NARROWBAND_O2_THRESHOLD_V,
        "banks": banks,
        "bank_delta_amplitude_v": bank_delta_amp,
    }


def _compute_evap_fuel_trim(samples: list[dict[str, Any]]) -> dict[str, Any]:
    evap_channels = [
        "EVAP_PURGE",
        "EVAP_VAPOR_PRESSURE",
        "STFT_B1",
        "STFT_B2",
        "LTFT_B1",
        "LTFT_B2",
        "RPM",
        "SPEED",
    ]
    present = [
        pid
        for pid in evap_channels
        if any(extract_numeric((s.get("values") or {}).get(pid)) is not None for s in samples)
    ]

    if not any(pid in present for pid in ("EVAP_PURGE", "EVAP_VAPOR_PRESSURE")):
        return {
            "available": False,
            "channels": present,
        }

    purge_active_b1: list[float] = []
    purge_closed_b1: list[float] = []
    purge_active_b2: list[float] = []
    purge_closed_b2: list[float] = []
    vp_points: list[tuple[float, float]] = []
    purge_stft_b1_pairs: list[tuple[float, float]] = []
    purge_vp_pairs: list[tuple[float, float]] = []

    closed_segments: list[list[tuple[float, float]]] = []
    current_closed: list[tuple[float, float]] = []

    for s in samples:
        t = float(s.get("t", 0.0))
        vals = s.get("values") or {}
        purge = extract_numeric(vals.get("EVAP_PURGE"))
        vp = extract_numeric(vals.get("EVAP_VAPOR_PRESSURE"))
        stft_b1 = extract_numeric(vals.get("STFT_B1"))
        stft_b2 = extract_numeric(vals.get("STFT_B2"))

        if vp is not None:
            vp_points.append((t, vp))
        if purge is not None and stft_b1 is not None:
            purge_stft_b1_pairs.append((purge, stft_b1))
        if purge is not None and vp is not None:
            purge_vp_pairs.append((purge, vp))

        if purge is not None:
            if purge >= _PURGE_ACTIVE_THRESHOLD_PCT:
                if stft_b1 is not None:
                    purge_active_b1.append(stft_b1)
                if stft_b2 is not None:
                    purge_active_b2.append(stft_b2)
                if current_closed:
                    closed_segments.append(current_closed)
                    current_closed = []
            else:
                if stft_b1 is not None:
                    purge_closed_b1.append(stft_b1)
                if stft_b2 is not None:
                    purge_closed_b2.append(stft_b2)
                if vp is not None:
                    current_closed.append((t, vp))

    if current_closed:
        closed_segments.append(current_closed)

    longest_closed = max(closed_segments, key=len, default=[])
    closed_slope = _linear_slope(longest_closed) if len(longest_closed) >= 3 else None

    b1_active_mean = round(statistics.fmean(purge_active_b1), 3) if purge_active_b1 else None
    b1_closed_mean = round(statistics.fmean(purge_closed_b1), 3) if purge_closed_b1 else None
    b2_active_mean = round(statistics.fmean(purge_active_b2), 3) if purge_active_b2 else None
    b2_closed_mean = round(statistics.fmean(purge_closed_b2), 3) if purge_closed_b2 else None

    vp_vals = [p[1] for p in vp_points]
    return {
        "available": True,
        "channels": present,
        "purge_active_threshold_pct": _PURGE_ACTIVE_THRESHOLD_PCT,
        "stft_b1_purge_active_mean_pct": b1_active_mean,
        "stft_b1_purge_closed_mean_pct": b1_closed_mean,
        "stft_b1_purge_delta_pct": (
            round(b1_active_mean - b1_closed_mean, 3)
            if b1_active_mean is not None and b1_closed_mean is not None
            else None
        ),
        "stft_b2_purge_active_mean_pct": b2_active_mean,
        "stft_b2_purge_closed_mean_pct": b2_closed_mean,
        "stft_b2_purge_delta_pct": (
            round(b2_active_mean - b2_closed_mean, 3)
            if b2_active_mean is not None and b2_closed_mean is not None
            else None
        ),
        "evap_vp_min": round(min(vp_vals), 4) if vp_vals else None,
        "evap_vp_max": round(max(vp_vals), 4) if vp_vals else None,
        "evap_vp_delta": round(vp_vals[-1] - vp_vals[0], 4) if len(vp_vals) >= 2 else None,
        "evap_vp_slope_per_s": _linear_slope(vp_points),
        "evap_vp_closed_purge_slope_per_s": closed_slope,
        "evap_vp_closed_purge_samples": len(longest_closed),
        "purge_stft_b1_r": _pearson_r(purge_stft_b1_pairs),
        "purge_evap_vp_r": _pearson_r(purge_vp_pairs),
    }


def build_correlation_payload(
    samples: list[dict[str, Any]],
    stats: dict[str, Any] | None = None,
    auto_captured_events: list[dict[str, Any]] | None = None,
    source_meta: dict[str, Any] | None = None,
    max_points: int = 1200,
) -> dict[str, Any]:
    """Build correlation metrics, stall markers, and downsampled series for the UI."""
    full_values: dict[str, list[float]] = {}
    for s in samples:
        for pid, val in (s.get("values") or {}).items():
            num = extract_numeric(val)
            if num is not None:
                full_values.setdefault(pid, []).append(num)

    o2_catalyst = _compute_o2_catalyst(full_values)
    evap_fuel_trim = _compute_evap_fuel_trim(samples)
    stall_markers = detect_stall_markers(samples)

    downsampled = downsample_samples(samples, max_points=max_points)
    series: dict[str, dict[str, Any]] = {}
    for pid in sorted(full_values.keys()):
        pts: list[dict[str, float]] = []
        for s in downsampled:
            num = extract_numeric((s.get("values") or {}).get(pid))
            if num is not None:
                pts.append({"t": float(s.get("t", 0.0)), "v": round(num, 4)})
        stat_entry = (stats or {}).get(pid) if isinstance(stats, dict) else None
        is_o2_v = pid in ("O2_B1S1", "O2_B1S2", "O2_B2S1", "O2_B2S2")
        computed_stats = _series_basic_stats(full_values[pid], is_narrowband_o2=is_o2_v)
        if isinstance(stat_entry, dict):
            merged_stats = {**computed_stats, **stat_entry}
        else:
            merged_stats = computed_stats
        series[pid] = {
            "unit": _pid_unit(pid, stats),
            "points": pts,
            "stats": merged_stats,
        }

    if evap_fuel_trim["available"]:
        recommended_plot = "evap_fuel_trim"
    elif o2_catalyst["available"]:
        recommended_plot = "o2_catalyst"
    else:
        recommended_plot = "generic"

    compact_events = [
        {
            "index": idx,
            "trigger": ev.get("trigger", "auto_stall"),
            "duration_seconds": ev.get("duration_seconds"),
            "sample_count": ev.get("sample_count", len(ev.get("samples") or [])),
            "stall_detected_wall_time": ev.get("stall_detected_wall_time"),
            "session_id": ev.get("session_id"),
        }
        for idx, ev in enumerate(auto_captured_events or [])
        if isinstance(ev, dict)
    ]

    return {
        "source": source_meta or {},
        "sample_count": len(samples),
        "returned_sample_count": len(downsampled),
        "downsampled": len(downsampled) < len(samples),
        "recommended_plot": recommended_plot,
        "series": series,
        "o2_catalyst": o2_catalyst,
        "evap_fuel_trim": evap_fuel_trim,
        "stall_markers": stall_markers,
        "auto_captured_events": compact_events,
    }


def _session_meta(session: dict[str, Any]) -> dict[str, Any]:
    summary = session.get("summary") or {}
    matched = summary.get("matched_profile")
    return {
        "id": session.get("id"),
        "kind": session.get("kind"),
        "label": session.get("label"),
        "vin": session.get("vin"),
        "transport": session.get("transport"),
        "created_at": session.get("created_at"),
        "vehicle": matched.get("name") if isinstance(matched, dict) else None,
    }


def _extract_dtcs(summary: dict[str, Any]) -> dict[str, dict[str, str]]:
    dtcs = summary.get("dtcs")
    out: dict[str, dict[str, str]] = {"stored": {}, "pending": {}, "permanent": {}}
    if not isinstance(dtcs, dict):
        return out
    for bucket in ("stored", "pending", "permanent"):
        for entry in dtcs.get(bucket) or []:
            if isinstance(entry, dict) and entry.get("code"):
                code = str(entry["code"]).upper()
                desc = str(entry.get("description") or "")
                if code not in out[bucket] or (desc and not out[bucket][code]):
                    out[bucket][code] = desc
            elif isinstance(entry, str):
                out[bucket][entry.upper()] = ""
    return out


def _extract_mode06_records(session: dict[str, Any]) -> dict[tuple[str, str, str, str], dict[str, Any]]:
    summary = session.get("summary") or {}
    raw_results = None
    if session.get("kind") == "mode06":
        raw_results = summary.get("results")
    elif isinstance(summary.get("mode06"), dict):
        raw_results = summary["mode06"].get("results")
    records: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    if not isinstance(raw_results, dict):
        return records
    for ecu, items in raw_results.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            key = (
                str(ecu),
                str(item.get("mid") or ""),
                str(item.get("tid") or ""),
                str(item.get("uasid") or ""),
            )
            records[key] = item
    return records


def _compute_mode06_margin(rec: dict[str, Any] | None) -> float | None:
    if not isinstance(rec, dict):
        return None
    val = extract_numeric(rec.get("value"))
    if val is None:
        return None
    lo = extract_numeric(rec.get("min"))
    hi = extract_numeric(rec.get("max"))
    margins: list[float] = []
    if lo is not None:
        margins.append(val - lo)
    if hi is not None:
        margins.append(hi - val)
    if not margins:
        return None
    return round(min(margins), 5)


def _extract_sensor_stats(session: dict[str, Any]) -> dict[str, dict[str, Any]]:
    summary = session.get("summary") or {}
    kind = session.get("kind")
    out: dict[str, dict[str, Any]] = {}

    if kind == "trace":
        stats = summary.get("stats") or {}
        if isinstance(stats, dict):
            for pid, entry in stats.items():
                if not isinstance(entry, dict):
                    continue
                if entry.get("count", 0) == 0 and entry.get("mean") is None:
                    continue
                out[str(pid)] = {
                    "unit": str(entry.get("unit") or _pid_unit(str(pid))),
                    "min": extract_numeric(entry.get("min")),
                    "mean": extract_numeric(entry.get("mean")),
                    "max": extract_numeric(entry.get("max")),
                    "std": extract_numeric(entry.get("std")),
                    "switches": entry.get("switches_across_0_45v"),
                    "amplitude_v": extract_numeric(entry.get("amplitude_v")),
                }
        return out

    sensors = summary.get("sensors") or {}
    if isinstance(sensors, dict) and sensors:
        ecu_order = sorted(sensors.keys(), key=lambda e: (0 if e == "7E8" else 1, e))
        for ecu in ecu_order:
            readings = sensors.get(ecu)
            if not isinstance(readings, dict):
                continue
            for pid, entry in readings.items():
                val = extract_numeric(entry)
                if val is None:
                    continue
                key = str(pid)
                if key in out:
                    key = f"{ecu}:{pid}"
                unit = str(entry.get("unit") or "") if isinstance(entry, dict) else ""
                out[key] = {
                    "unit": unit or _pid_unit(str(pid)),
                    "min": val,
                    "mean": val,
                    "max": val,
                    "std": 0.0,
                    "switches": None,
                    "amplitude_v": None,
                }
    return out


def _extract_readiness(summary: dict[str, Any]) -> tuple[bool | None, dict[str, str]]:
    readiness = summary.get("readiness")
    if not isinstance(readiness, dict) or not readiness:
        return None, {}
    primary = readiness.get("7E8") or next(
        (v for v in readiness.values() if isinstance(v, dict)),
        None,
    )
    if not isinstance(primary, dict):
        return None, {}
    mil_on = primary.get("mil_on")
    if not isinstance(mil_on, bool):
        mil_on = None
    monitors: dict[str, str] = {}
    raw_monitors = primary.get("monitors")
    if isinstance(raw_monitors, dict):
        for name, state in raw_monitors.items():
            if isinstance(state, dict):
                if state.get("supported") is False:
                    continue
                monitors[str(name)] = "complete" if state.get("complete") else "incomplete"
            elif isinstance(state, str):
                monitors[str(name)] = state.lower()
    return mil_on, monitors


def compare_sessions(
    before: dict[str, Any],
    after: dict[str, Any],
) -> dict[str, Any]:
    """Compare two saved SQLite sessions (snapshot, mode06, or trace) for repair verification."""
    before_meta = _session_meta(before)
    after_meta = _session_meta(after)

    b_vin = before_meta["vin"]
    a_vin = after_meta["vin"]
    if b_vin and a_vin:
        same_vin: bool | None = str(b_vin).upper() == str(a_vin).upper()
    else:
        same_vin = None
    vin_mismatch_warning = same_vin is False

    # 1. DTC diff
    b_dtcs = _extract_dtcs(before.get("summary") or {})
    a_dtcs = _extract_dtcs(after.get("summary") or {})
    dtcs_diff: dict[str, Any] = {}
    total_resolved = 0
    total_new = 0
    total_persisting = 0
    for bucket in ("stored", "pending", "permanent"):
        b_map = b_dtcs[bucket]
        a_map = a_dtcs[bucket]
        resolved = [
            {"code": c, "description": b_map[c]}
            for c in sorted(set(b_map) - set(a_map))
        ]
        new = [
            {"code": c, "description": a_map[c]}
            for c in sorted(set(a_map) - set(b_map))
        ]
        persisting = [
            {"code": c, "description": a_map[c] or b_map[c]}
            for c in sorted(set(b_map) & set(a_map))
        ]
        total_resolved += len(resolved)
        total_new += len(new)
        total_persisting += len(persisting)
        dtcs_diff[bucket] = {
            "resolved": resolved,
            "new": new,
            "persisting": persisting,
        }
    dtcs_diff["totals"] = {
        "resolved": total_resolved,
        "new": total_new,
        "persisting": total_persisting,
    }
    dtcs_diff["available"] = any(
        b_dtcs[b] or a_dtcs[b] for b in ("stored", "pending", "permanent")
    ) or (
        isinstance((before.get("summary") or {}).get("dtcs"), dict)
        and isinstance((after.get("summary") or {}).get("dtcs"), dict)
    )

    # 2. Mode 06 diff
    b_m06 = _extract_mode06_records(before)
    a_m06 = _extract_mode06_records(after)
    all_m06_keys = sorted(set(b_m06) | set(a_m06))
    m06_rows: list[dict[str, Any]] = []
    status_order = {
        "regressed": 0,
        "fixed": 1,
        "unchanged_fail": 2,
        "added": 3,
        "removed": 4,
        "unchanged_pass": 5,
    }
    fixed_count = 0
    regressed_count = 0
    for key in all_m06_keys:
        ecu, mid, tid, uasid = key
        br = b_m06.get(key)
        ar = a_m06.get(key)
        b_val = extract_numeric(br.get("value")) if br else None
        a_val = extract_numeric(ar.get("value")) if ar else None
        b_pass = br.get("passed") if br else None
        a_pass = ar.get("passed") if ar else None
        if br and not ar:
            status = "removed"
        elif ar and not br:
            status = "added"
        elif b_pass is False and a_pass is True:
            status = "fixed"
            fixed_count += 1
        elif b_pass is True and a_pass is False:
            status = "regressed"
            regressed_count += 1
        elif a_pass is False:
            status = "unchanged_fail"
        else:
            status = "unchanged_pass"

        b_margin = _compute_mode06_margin(br)
        a_margin = _compute_mode06_margin(ar)
        ref = ar or br or {}
        m06_rows.append({
            "ecu": ecu,
            "mid": mid,
            "mid_name": str(ref.get("mid_name") or ""),
            "tid": tid,
            "uasid": uasid,
            "unit": str(ref.get("unit") or ""),
            "min": extract_numeric(ref.get("min")),
            "max": extract_numeric(ref.get("max")),
            "before_value": b_val,
            "after_value": a_val,
            "delta_value": (
                round(a_val - b_val, 5)
                if b_val is not None and a_val is not None
                else None
            ),
            "before_passed": b_pass,
            "after_passed": a_pass,
            "status_change": status,
            "before_margin": b_margin,
            "after_margin": a_margin,
            "margin_delta": (
                round(a_margin - b_margin, 5)
                if b_margin is not None and a_margin is not None
                else None
            ),
        })
    m06_rows.sort(key=lambda r: (status_order.get(r["status_change"], 9), r["ecu"], r["mid"], r["tid"]))

    # 3. Sensor / Trace stats diff
    b_sensors = _extract_sensor_stats(before)
    a_sensors = _extract_sensor_stats(after)
    sensor_rows: list[dict[str, Any]] = []
    for pid in sorted(set(b_sensors) | set(a_sensors)):
        bs = b_sensors.get(pid)
        as_ = a_sensors.get(pid)
        if not bs or not as_:
            continue
        b_mean = bs["mean"]
        a_mean = as_["mean"]
        delta_mean = (
            round(a_mean - b_mean, 4)
            if b_mean is not None and a_mean is not None
            else None
        )
        pct_change = (
            round(((a_mean - b_mean) / abs(b_mean)) * 100.0, 2)
            if b_mean is not None and a_mean is not None and abs(b_mean) > 1e-6
            else None
        )
        b_min, a_min = bs["min"], as_["min"]
        b_max, a_max = bs["max"], as_["max"]
        b_std, a_std = bs["std"], as_["std"]
        b_sw, a_sw = bs["switches"], as_["switches"]
        b_amp, a_amp = bs["amplitude_v"], as_["amplitude_v"]
        sensor_rows.append({
            "pid": pid,
            "unit": as_["unit"] or bs["unit"],
            "before_mean": b_mean,
            "after_mean": a_mean,
            "delta_mean": delta_mean,
            "pct_change_mean": pct_change,
            "before_min": b_min,
            "after_min": a_min,
            "delta_min": round(a_min - b_min, 4) if b_min is not None and a_min is not None else None,
            "before_max": b_max,
            "after_max": a_max,
            "delta_max": round(a_max - b_max, 4) if b_max is not None and a_max is not None else None,
            "before_std": b_std,
            "after_std": a_std,
            "delta_std": round(a_std - b_std, 4) if b_std is not None and a_std is not None else None,
            "before_switches": b_sw,
            "after_switches": a_sw,
            "delta_switches": (a_sw - b_sw) if b_sw is not None and a_sw is not None else None,
            "before_amplitude_v": b_amp,
            "after_amplitude_v": a_amp,
            "delta_amplitude_v": (
                round(a_amp - b_amp, 4) if b_amp is not None and a_amp is not None else None
            ),
        })
    sensor_rows.sort(
        key=lambda r: (
            abs(r["pct_change_mean"]) if r["pct_change_mean"] is not None else 0.0,
            abs(r["delta_mean"]) if r["delta_mean"] is not None else 0.0,
        ),
        reverse=True,
    )

    # 4. Readiness diff
    mil_b, mon_b = _extract_readiness(before.get("summary") or {})
    mil_a, mon_a = _extract_readiness(after.get("summary") or {})
    became_complete = sorted(
        m for m in (set(mon_b) & set(mon_a))
        if mon_b[m] != "complete" and mon_a[m] == "complete"
    )
    became_incomplete = sorted(
        m for m in (set(mon_b) & set(mon_a))
        if mon_b[m] == "complete" and mon_a[m] != "complete"
    )
    readiness_diff = {
        "available": bool(mon_b or mon_a or mil_b is not None or mil_a is not None),
        "mil_before": mil_b,
        "mil_after": mil_a,
        "became_complete": became_complete,
        "became_incomplete": became_incomplete,
    }

    # 5. Highlights (max 8 concise strings)
    highlights: list[str] = []
    if vin_mismatch_warning:
        highlights.append(f"Warning: Comparing different VINs ({b_vin} vs {a_vin}).")
    if dtcs_diff["stored"]["resolved"]:
        codes = ", ".join(d["code"] for d in dtcs_diff["stored"]["resolved"])
        highlights.append(f"Resolved stored DTCs: {codes}")
    if dtcs_diff["stored"]["new"]:
        codes = ", ".join(d["code"] for d in dtcs_diff["stored"]["new"])
        highlights.append(f"New stored DTCs: {codes}")
    if fixed_count:
        highlights.append(f"{fixed_count} Mode 06 test(s) moved from FAIL to PASS.")
    if regressed_count:
        highlights.append(f"{regressed_count} Mode 06 test(s) regressed from PASS to FAIL.")
    if became_complete:
        highlights.append(f"Readiness completed: {', '.join(became_complete)}")
    if became_incomplete:
        highlights.append(f"Readiness reset/incomplete: {', '.join(became_incomplete)}")
    for row in sensor_rows[:3]:
        if row["delta_mean"] is not None and abs(row["delta_mean"]) > 1e-6:
            sign = "+" if row["delta_mean"] > 0 else ""
            unit = f" {row['unit']}" if row["unit"] else ""
            highlights.append(
                f"{row['pid']}: {row['before_mean']} → {row['after_mean']}{unit} ({sign}{row['delta_mean']})"
            )
    highlights = highlights[:8]

    return {
        "before_meta": before_meta,
        "after_meta": after_meta,
        "same_vin": same_vin,
        "vin_mismatch_warning": vin_mismatch_warning,
        "dtcs": dtcs_diff,
        "mode06": {
            "available": bool(m06_rows),
            "fixed_count": fixed_count,
            "regressed_count": regressed_count,
            "rows": m06_rows,
        },
        "sensors": sensor_rows,
        "readiness": readiness_diff,
        "highlights": highlights,
    }
