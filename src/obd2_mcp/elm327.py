"""High-level ELM327 / OBD-II diagnostic client."""

from __future__ import annotations

from collections import deque
import logging
import math
import statistics
import threading
import time
from typing import Any

from .isotp import parse_isotp, parse_isotp_all, parse_supported_bitmap
from .pids import (
    PID_SPECS,
    PIDSpec,
    decode_dtc_pair,
    decode_dtcs,
    decode_mode06_records,
    decode_mode09_text,
    decode_monitor_status,
    decode_pid_payload,
    describe_dtc,
    resolve_pid,
)
from .profiles import ProfileRegistry, describe_dtc_with_profile
from .transports import BaseTransport, TransportError, create_transport

log = logging.getLogger(__name__)

# Services that write, clear, reset, or modify ECU state (blocked unless allow_write=True)
_WRITE_SERVICE_PREFIXES = (
    "04",  # Clear DTCs
    "11",  # ECU Reset
    "14",  # Clear Diagnostic Information (UDS)
    "27",  # Security Access
    "28",  # Communication Control
    "2E",  # Write Data By Identifier
    "2F",  # Input Output Control By Identifier
    "31",  # Routine Control
    "34",  # Request Download
    "36",  # Transfer Data
    "37",  # Request Transfer Exit
)


def _extract_numeric_value(pid_name: str, decoded: Any) -> float | None:
    if isinstance(decoded, (int, float)) and not isinstance(decoded, bool):
        return float(decoded)
    if isinstance(decoded, dict):
        if "voltage_v" in decoded:
            return float(decoded["voltage_v"])
        if "c" in decoded:
            return float(decoded["c"])
        if "kmh" in decoded:
            return float(decoded["kmh"])
        if "km" in decoded:
            return float(decoded["km"])
    return None


def _compute_stats(values: list[float], is_o2_voltage: bool = False) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    stats: dict[str, Any] = {
        "count": len(values),
        "min": round(min(values), 4),
        "max": round(max(values), 4),
        "mean": round(statistics.fmean(values), 4),
        "std": round(statistics.pstdev(values), 4) if len(values) > 1 else 0.0,
    }
    if is_o2_voltage:
        amplitude = max(values) - min(values)
        threshold = 0.45
        crossings = 0
        prev_high = values[0] >= threshold
        for v in values[1:]:
            high = v >= threshold
            if high != prev_high:
                crossings += 1
                prev_high = high
        stats["amplitude_v"] = round(amplitude, 4)
        stats["switches_across_0_45v"] = crossings
    return stats


DEFAULT_WATCH_PIDS = [
    "RPM",
    "O2_B1S1",
    "STFT_B1",
    "EVAP_PURGE",
    "MODULE_VOLTAGE",
    "RELATIVE_THROTTLE",
]


class OBDClient:
    """Manages adapter connection, initialization, PID caching, and diagnostic queries."""

    def __init__(
        self,
        transport: BaseTransport | None = None,
        profile_registry: ProfileRegistry | None = None,
    ) -> None:
        self._transport: BaseTransport | None = transport
        self._profiles = profile_registry or ProfileRegistry()
        self._adapter_info: dict[str, Any] = {}
        self._supported_pids: dict[str, set[int]] = {}
        self._cached_vin: str | None = None
        self._cached_cal_id: str | None = None
        self._cached_ecu_name: str | None = None
        self._matched_profile: dict[str, Any] | None = None
        self._initialized = False
        self._io_lock = threading.RLock()

        # Rolling watch ring buffer state
        self._watch_lock = threading.Lock()
        self._watch_stop = threading.Event()
        self._watch_thread: threading.Thread | None = None
        self._watch_buffer: deque[dict[str, Any]] = deque()
        self._watch_specs: list[PIDSpec] = []
        self._watch_window_s: float = 30.0
        self._watch_interval_s: float = 0.2
        self._watch_auto_freeze: bool = True
        self._watch_post_stall_s: float = 3.0
        self._watch_total_samples: int = 0
        self._watch_last_error: str | None = None
        self._watch_events: list[dict[str, Any]] = []

    @property
    def is_connected(self) -> bool:
        return self._transport is not None and self._transport.is_connected() and self._initialized

    @property
    def transport_name(self) -> str | None:
        return self._transport.name if self._transport is not None else None

    @property
    def profiles(self) -> ProfileRegistry:
        return self._profiles

    def get_matched_profile(self) -> dict[str, Any] | None:
        if self._matched_profile is not None:
            return self._matched_profile
        if self._cached_vin or self._cached_cal_id or self._cached_ecu_name:
            self._matched_profile = self._profiles.match_vehicle(
                vin=self._cached_vin,
                cal_id=self._cached_cal_id,
                ecu_name=self._cached_ecu_name,
            )
        return self._matched_profile

    def status(self) -> dict[str, Any]:
        prof = self.get_matched_profile()
        return {
            "connected": self.is_connected,
            "transport": self.transport_name,
            "target": self._transport.target if self._transport else None,
            "adapter": self._adapter_info,
            "vin": self._cached_vin,
            "matched_profile": prof["id"] if prof else None,
            "watch": self.watch_status(),
        }

    def connect(self, transport: str = "auto", target: str | None = None) -> dict[str, Any]:
        self.disconnect()
        with self._io_lock:
            t = create_transport(transport=transport, target=target)
            meta = t.connect()
            self._transport = t
            try:
                self._init_elm327()
                self._discover_supported_pids()
            except Exception:
                self.disconnect()
                raise
            self._initialized = True
            return {
                "connected": True,
                **meta,
                **self._adapter_info,
                "ecus": sorted(self._supported_pids.keys()),
                "supported_pid_count": len(self._all_supported_pids()),
            }

    def disconnect(self) -> None:
        self.stop_watch()
        with self._io_lock:
            if self._transport is not None:
                try:
                    self._transport.disconnect()
                except Exception:
                    pass
            self._initialized = False
            self._adapter_info = {}
            self._supported_pids = {}
            self._cached_vin = None
            self._cached_cal_id = None
            self._cached_ecu_name = None
            self._matched_profile = None

    def ensure_connected(self) -> None:
        if not self.is_connected:
            self.connect(transport="auto")

    def _send(self, command: str, timeout: float = 2.5) -> list[str]:
        with self._io_lock:
            if self._transport is None:
                raise TransportError("No transport configured")
            return self._transport.send(command, timeout=timeout)

    def _init_elm327(self) -> None:
        atz = self._send("ATZ", timeout=4.0)
        if not atz:
            raise TransportError("No response from ELM327 adapter on ATZ")
        self._send("ATE0", timeout=1.5)
        self._send("ATL0", timeout=1.5)
        self._send("ATS1", timeout=1.5)
        self._send("ATH1", timeout=1.5)
        self._send("ATSP0", timeout=1.5)
        voltage_lines = self._send("ATRV", timeout=1.5)
        # Trigger protocol negotiation
        self._send("0100", timeout=6.0)
        proto_lines = self._send("ATDP", timeout=1.5)
        self._adapter_info = {
            "adapter_id": " ".join(atz).strip(),
            "voltage": " ".join(voltage_lines).strip() if voltage_lines else None,
            "protocol": " ".join(proto_lines).strip() if proto_lines else None,
        }

    def _discover_supported_pids(self) -> None:
        self._supported_pids = {}
        for base in (0x00, 0x20, 0x40, 0x60, 0x80, 0xA0):
            resp = parse_isotp(self._send(f"01{base:02X}", timeout=2.5))
            any_more = False
            for ecu, payload in resp.items():
                pids = parse_supported_bitmap(payload, 0x41, base)
                if pids:
                    self._supported_pids.setdefault(ecu, set()).update(pids)
                    if (base + 0x20) in pids:
                        any_more = True
            if not any_more:
                break

    def _all_supported_pids(self) -> set[int]:
        if not self._supported_pids:
            return set()
        return set().union(*self._supported_pids.values())

    def read_identity(self) -> dict[str, Any]:
        self.ensure_connected()
        identity: dict[str, dict[str, str]] = {}
        for key, cmd, is_bin in (
            ("vin", "0902", False),
            ("cal_id", "0904", False),
            ("cvn", "0906", True),
            ("ecu_name", "090A", False),
        ):
            resp = parse_isotp(self._send(cmd, timeout=2.5))
            for ecu, payload in resp.items():
                val = decode_mode09_text(payload, is_binary=is_bin)
                if val:
                    identity.setdefault(ecu, {})[key] = val
                    if key == "vin" and not self._cached_vin:
                        self._cached_vin = val
                    elif key == "cal_id" and not self._cached_cal_id:
                        self._cached_cal_id = val
                    elif key == "ecu_name" and not self._cached_ecu_name:
                        self._cached_ecu_name = val
        self._matched_profile = self._profiles.match_vehicle(
            vin=self._cached_vin,
            cal_id=self._cached_cal_id,
            ecu_name=self._cached_ecu_name,
        )
        return identity

    def read_monitor_status(self) -> dict[str, Any]:
        self.ensure_connected()
        out: dict[str, Any] = {}
        for ecu, payload in parse_isotp(self._send("0101", timeout=2.0)).items():
            decoded = decode_monitor_status(payload)
            if decoded:
                out[ecu] = decoded
        return out

    def read_dtcs(self, include_freeze_frame: bool = True) -> dict[str, Any]:
        self.ensure_connected()
        result: dict[str, Any] = {"stored": [], "pending": [], "permanent": []}
        for bucket, cmd, resp_mode in (
            ("stored", "03", 0x43),
            ("pending", "07", 0x47),
            ("permanent", "0A", 0x4A),
        ):
            for ecu, payload in parse_isotp(self._send(cmd, timeout=2.5)).items():
                for dtc in decode_dtcs(payload, resp_mode):
                    result[bucket].append({"ecu": ecu, **dtc})

        if include_freeze_frame:
            result["freeze_frame"] = self.read_freeze_frame()
        return result

    def read_freeze_frame(self) -> dict[str, Any]:
        self.ensure_connected()
        ff_dtc_resp = parse_isotp(self._send("020200", timeout=2.0))
        ff_dtc: dict[str, str] = {}
        for ecu, payload in ff_dtc_resp.items():
            # Mode 02 response: 42 02 00 <b1> <b2>
            if len(payload) >= 5 and payload[0] == 0x42 and payload[1] == 0x02:
                code = decode_dtc_pair(payload[3], payload[4])
                if code:
                    ff_dtc[ecu] = code
        if not ff_dtc:
            return {"dtc": None, "readings": {}}

        supported_ff: set[int] = set()
        for base in (0x00, 0x20, 0x40):
            resp = parse_isotp(self._send(f"02{base:02X}00", timeout=2.0))
            for payload in resp.values():
                if len(payload) >= 7 and payload[0] == 0x42 and payload[1] == base:
                    mask = int.from_bytes(payload[3:7], "big")
                    for bit in range(32):
                        if mask & (1 << (31 - bit)):
                            supported_ff.add(base + bit + 1)
            if (base + 0x20) not in supported_ff:
                break

        candidate_pids = sorted(
            (supported_ff & set(PID_SPECS.keys()))
            or {0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0B, 0x0C, 0x0D, 0x0F, 0x10, 0x11}
        )
        readings: dict[str, dict[str, Any]] = {}
        for pid in candidate_pids:
            resp = parse_isotp(self._send(f"02{pid:02X}00", timeout=1.5))
            spec = PID_SPECS.get(pid)
            if spec is None:
                continue
            for ecu, payload in resp.items():
                decoded = decode_pid_payload(payload, mode=0x02)
                if decoded is not None:
                    readings.setdefault(ecu, {})[spec.name] = {
                        "value": decoded[1],
                        "unit": spec.unit,
                        "description": spec.description,
                    }
        return {
            "dtc": {
                ecu: {"code": code, "description": describe_dtc(code)}
                for ecu, code in ff_dtc.items()
            },
            "readings": readings,
        }

    def read_sensors(self, pids: list[str] | None = None) -> dict[str, Any]:
        self.ensure_connected()
        supported = self._all_supported_pids()
        if pids:
            specs = []
            unknown = []
            for p in pids:
                spec = resolve_pid(p)
                if spec is None:
                    unknown.append(p)
                else:
                    specs.append(spec)
        else:
            specs = [PID_SPECS[p] for p in sorted(supported) if p in PID_SPECS]
            unknown = []

        readings: dict[str, dict[str, Any]] = {}
        for spec in specs:
            resp = parse_isotp(self._send(f"01{spec.pid:02X}", timeout=1.5))
            for ecu, payload in resp.items():
                decoded = decode_pid_payload(payload, mode=0x01)
                if decoded is not None:
                    readings.setdefault(ecu, {})[spec.name] = {
                        "value": decoded[1],
                        "unit": spec.unit,
                        "description": spec.description,
                    }
        out: dict[str, Any] = {"readings": readings}
        if unknown:
            out["unknown_pids"] = unknown
        return out

    def vehicle_summary(self) -> dict[str, Any]:
        self.ensure_connected()
        voltage_lines = self._send("ATRV", timeout=1.5)
        if voltage_lines:
            self._adapter_info["voltage"] = " ".join(voltage_lines).strip()
        identity = self.read_identity()
        readiness = self.read_monitor_status()
        dtcs = self.read_dtcs(include_freeze_frame=False)
        prof = self.get_matched_profile()
        if prof:
            for bucket in ("stored", "pending", "permanent"):
                enriched = []
                for entry in dtcs.get(bucket, []):
                    extra = describe_dtc_with_profile(
                        entry["code"],
                        entry["description"],
                        profile=prof,
                    )
                    enriched.append({"ecu": entry["ecu"], **extra})
                dtcs[bucket] = enriched
        sensors = self.read_sensors(pids=None)
        summary: dict[str, Any] = {
            "adapter": {
                "transport": self.transport_name,
                **self._adapter_info,
            },
            "identity": identity,
            "supported_pids": {
                ecu: [f"{p:02X}" for p in sorted(pids)]
                for ecu, pids in sorted(self._supported_pids.items())
            },
            "readiness": readiness,
            "dtcs": dtcs,
            "sensors": sensors["readings"],
        }
        if prof:
            summary["matched_profile"] = self._profiles.summarize_profile(prof)
        return summary

    def record_trace(
        self,
        pids: list[str],
        duration_seconds: float = 15.0,
        interval_ms: int = 250,
    ) -> dict[str, Any]:
        self.ensure_connected()
        duration = max(1.0, min(600.0, float(duration_seconds)))
        interval_s = max(0.05, float(interval_ms) / 1000.0)

        specs = []
        unknown = []
        for p in pids:
            spec = resolve_pid(p)
            if spec is None:
                unknown.append(p)
            else:
                specs.append(spec)
        if not specs:
            raise ValueError(f"No valid PIDs resolved from {pids!r}")

        samples: list[dict[str, Any]] = []
        numeric_series: dict[str, list[float]] = {s.name: [] for s in specs}

        start = time.monotonic()
        end = start + duration
        while True:
            loop_start = time.monotonic()
            t_offset = round(loop_start - start, 3)
            values: dict[str, Any] = {}
            with self._io_lock:
                for spec in specs:
                    resp = parse_isotp(self._send(f"01{spec.pid:02X}", timeout=1.0))
                    for _ecu, payload in resp.items():
                        decoded = decode_pid_payload(payload, mode=0x01)
                        if decoded is not None:
                            val = decoded[1]
                            values[spec.name] = val
                            num = _extract_numeric_value(spec.name, val)
                            if num is not None and not math.isnan(num):
                                numeric_series[spec.name].append(num)
                            break
            if values:
                samples.append({"t": t_offset, "values": values})

            now = time.monotonic()
            if now >= end:
                break
            sleep_s = interval_s - (now - loop_start)
            if sleep_s > 0:
                time.sleep(min(sleep_s, end - now))

        stats = {
            spec.name: {
                "unit": spec.unit,
                **_compute_stats(numeric_series[spec.name], is_o2_voltage=spec.is_o2_voltage),
            }
            for spec in specs
        }
        return {
            "duration_seconds": round(time.monotonic() - start, 2),
            "interval_ms": int(interval_s * 1000),
            "sample_count": len(samples),
            "stats": stats,
            "unknown_pids": unknown,
            "samples": samples,
        }

    def _snapshot_buffer(
        self,
        raw_samples: list[dict[str, Any]],
        specs: list[PIDSpec],
        interval_s: float,
    ) -> dict[str, Any]:
        if not raw_samples:
            return {
                "duration_seconds": 0.0,
                "interval_ms": int(interval_s * 1000),
                "sample_count": 0,
                "stats": {s.name: {"unit": s.unit, "count": 0} for s in specs},
                "samples": [],
            }
        t0 = raw_samples[0]["_mono"]
        t_end = raw_samples[-1]["_mono"]
        numeric_series: dict[str, list[float]] = {s.name: [] for s in specs}
        clean_samples: list[dict[str, Any]] = []
        for s in raw_samples:
            vals = s["values"]
            clean_samples.append({
                "t": round(s["_mono"] - t0, 3),
                "values": dict(vals),
            })
            for spec in specs:
                if spec.name in vals:
                    num = _extract_numeric_value(spec.name, vals[spec.name])
                    if num is not None and not math.isnan(num):
                        numeric_series[spec.name].append(num)
        stats = {
            spec.name: {
                "unit": spec.unit,
                **_compute_stats(numeric_series[spec.name], is_o2_voltage=spec.is_o2_voltage),
            }
            for spec in specs
        }
        return {
            "duration_seconds": round(t_end - t0, 2),
            "interval_ms": int(interval_s * 1000),
            "sample_count": len(clean_samples),
            "stats": stats,
            "samples": clean_samples,
        }

    def start_watch(
        self,
        pids: list[str] | None = None,
        window_seconds: float = 30.0,
        interval_ms: int = 200,
        auto_freeze_on_stall: bool = True,
        post_stall_seconds: float = 3.0,
        preset: str | None = None,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        self.stop_watch()
        self.ensure_connected()

        requested = list(pids) if pids else None
        if preset:
            prof = (
                self._profiles.get_profile(profile_id)
                if profile_id
                else self.get_matched_profile()
            )
            if prof is None:
                raise ValueError(
                    f"No vehicle profile found to resolve preset {preset!r} "
                    f"(profile_id={profile_id!r})."
                )
            preset_cfg = (prof.get("watch_presets") or {}).get(preset)
            if preset_cfg is None:
                available = sorted((prof.get("watch_presets") or {}).keys())
                raise ValueError(
                    f"Preset {preset!r} not found in profile {prof['id']!r}. "
                    f"Available: {available}"
                )
            if requested is None:
                requested = list(preset_cfg["pids"])
            window_seconds = preset_cfg.get("window_seconds", window_seconds)
            interval_ms = preset_cfg.get("interval_ms", interval_ms)
            auto_freeze_on_stall = preset_cfg.get("auto_freeze_on_stall", auto_freeze_on_stall)

        if requested is None:
            requested = list(DEFAULT_WATCH_PIDS)
        specs: list[PIDSpec] = []
        unknown: list[str] = []
        for p in requested:
            spec = resolve_pid(p)
            if spec is None:
                unknown.append(p)
            else:
                specs.append(spec)
        if not specs:
            raise ValueError(f"No valid PIDs resolved from {requested!r}")

        window_s = max(5.0, min(300.0, float(window_seconds)))
        interval_s = max(0.05, min(2.0, float(interval_ms) / 1000.0))
        post_stall_s = max(0.1, min(30.0, float(post_stall_seconds)))

        with self._watch_lock:
            self._watch_specs = specs
            self._watch_window_s = window_s
            self._watch_interval_s = interval_s
            self._watch_auto_freeze = bool(auto_freeze_on_stall)
            self._watch_post_stall_s = post_stall_s
            self._watch_buffer.clear()
            self._watch_events = []
            self._watch_total_samples = 0
            self._watch_last_error = None
            self._watch_stop.clear()

        thread = threading.Thread(
            target=self._watch_loop,
            name="obd2-watch-loop",
            daemon=True,
        )
        self._watch_thread = thread
        thread.start()

        status = self.watch_status()
        if unknown:
            status["unknown_pids"] = unknown
        return status

    def _watch_loop(self) -> None:
        saw_running = False
        stall_deadline: float | None = None
        stall_detected_at: float | None = None

        while not self._watch_stop.is_set():
            loop_start = time.monotonic()
            with self._watch_lock:
                specs = list(self._watch_specs)
                window_s = self._watch_window_s
                interval_s = self._watch_interval_s
                auto_freeze = self._watch_auto_freeze
                post_stall_s = self._watch_post_stall_s

            values: dict[str, Any] = {}
            try:
                with self._io_lock:
                    if not self.is_connected:
                        self._watch_last_error = "Adapter disconnected"
                        break
                    for spec in specs:
                        if self._watch_stop.is_set():
                            break
                        resp = parse_isotp(self._send(f"01{spec.pid:02X}", timeout=1.0))
                        for _ecu, payload in resp.items():
                            decoded = decode_pid_payload(payload, mode=0x01)
                            if decoded is not None:
                                values[spec.name] = decoded[1]
                                break
            except Exception as exc:
                with self._watch_lock:
                    self._watch_last_error = str(exc)
                log.warning("Watch loop error: %s", exc)
                self._watch_stop.wait(0.25)
                continue

            now = time.monotonic()
            if values:
                sample = {"_mono": now, "values": values}
                with self._watch_lock:
                    self._watch_buffer.append(sample)
                    self._watch_total_samples += 1
                    cutoff = now - window_s
                    while self._watch_buffer and self._watch_buffer[0]["_mono"] < cutoff:
                        self._watch_buffer.popleft()
                    while len(self._watch_buffer) > 5000:
                        self._watch_buffer.popleft()

                    if auto_freeze and "RPM" in values:
                        rpm = _extract_numeric_value("RPM", values["RPM"])
                        if rpm is not None:
                            if rpm >= 300.0:
                                saw_running = True
                                stall_deadline = None
                                stall_detected_at = None
                            elif saw_running and rpm < 150.0 and stall_deadline is None:
                                stall_detected_at = now
                                stall_deadline = now + post_stall_s

                    if stall_deadline is not None and now >= stall_deadline:
                        snap_samples = list(self._watch_buffer)
                        capture = self._snapshot_buffer(snap_samples, specs, interval_s)
                        capture["trigger"] = "auto_stall"
                        capture["stall_detected_wall_time"] = time.time() - (
                            now - (stall_detected_at or now)
                        )
                        capture["saved"] = False
                        self._watch_events.append(capture)
                        if len(self._watch_events) > 10:
                            self._watch_events = self._watch_events[-10:]
                        saw_running = False
                        stall_deadline = None
                        stall_detected_at = None

            elapsed = time.monotonic() - loop_start
            sleep_s = interval_s - elapsed
            if sleep_s > 0:
                self._watch_stop.wait(sleep_s)

    def watch_status(self) -> dict[str, Any]:
        with self._watch_lock:
            watching = self._watch_thread is not None and self._watch_thread.is_alive()
            buffered = len(self._watch_buffer)
            span = (
                round(self._watch_buffer[-1]["_mono"] - self._watch_buffer[0]["_mono"], 2)
                if buffered >= 2
                else 0.0
            )
            return {
                "watching": watching,
                "pids": [s.name for s in self._watch_specs],
                "window_seconds": self._watch_window_s,
                "interval_ms": int(self._watch_interval_s * 1000),
                "auto_freeze_on_stall": self._watch_auto_freeze,
                "buffered_samples": buffered,
                "buffered_span_seconds": span,
                "total_samples": self._watch_total_samples,
                "auto_captured_event_count": len(self._watch_events),
                "last_error": self._watch_last_error,
            }

    def capture_watch(self, stop_after: bool = False) -> dict[str, Any]:
        with self._watch_lock:
            raw_samples = list(self._watch_buffer)
            specs = list(self._watch_specs)
            interval_s = self._watch_interval_s
            events = list(self._watch_events)
        result = self._snapshot_buffer(raw_samples, specs, interval_s)
        result["auto_captured_events"] = events
        result["watching"] = self._watch_thread is not None and self._watch_thread.is_alive()
        if stop_after:
            self.stop_watch()
            result["watching"] = False
        return result

    def stop_watch(self) -> dict[str, Any]:
        thread = self._watch_thread
        if thread is not None:
            self._watch_stop.set()
            if thread is not threading.current_thread():
                thread.join(timeout=3.0)
            self._watch_thread = None
        status = self.watch_status()
        with self._watch_lock:
            status["auto_captured_events"] = list(self._watch_events)
        return status

    def read_mode06(self) -> dict[str, Any]:
        self.ensure_connected()
        supported_mids: dict[str, set[int]] = {}
        for base in (0x00, 0x20, 0x40, 0x60, 0x80, 0xA0):
            resp = parse_isotp(self._send(f"06{base:02X}", timeout=2.5))
            any_more = False
            for ecu, payload in resp.items():
                mids = parse_supported_bitmap(payload, 0x46, base)
                if mids:
                    supported_mids.setdefault(ecu, set()).update(mids)
                    if (base + 0x20) in mids:
                        any_more = True
            if not any_more:
                break

        bitmap_mids = {0x00, 0x20, 0x40, 0x60, 0x80, 0xA0}
        all_mids = sorted(set().union(*supported_mids.values()) - bitmap_mids) if supported_mids else []
        results: dict[str, list[dict[str, Any]]] = {}
        for mid in all_mids:
            for ecu, msgs in parse_isotp_all(self._send(f"06{mid:02X}", timeout=2.0)).items():
                for payload in msgs:
                    recs = decode_mode06_records(payload)
                    if recs:
                        results.setdefault(ecu, []).extend(recs)
        return {
            "supported_mids": {
                ecu: [f"0x{m:02X}" for m in sorted(mids)]
                for ecu, mids in sorted(supported_mids.items())
            },
            "results": results,
        }

    def raw_command(self, command: str, allow_write: bool = False) -> dict[str, Any]:
        self.ensure_connected()
        cmd = command.strip().upper()
        if not cmd:
            raise ValueError("Command must not be empty")
        compact = cmd.replace(" ", "")
        if not allow_write and not compact.startswith("AT"):
            for prefix in _WRITE_SERVICE_PREFIXES:
                if compact.startswith(prefix):
                    raise PermissionError(
                        f"Blocked potentially state-changing OBD/UDS service '{prefix}' "
                        f"in command '{cmd}'. Pass allow_write=True only with explicit confirmation."
                    )
        lines = self._send(cmd, timeout=4.0)
        parsed = parse_isotp_all(lines)
        return {
            "command": cmd,
            "raw_lines": lines,
            "parsed_by_ecu": {
                ecu: [m.hex(" ").upper() for m in msgs]
                for ecu, msgs in parsed.items()
            },
        }

    def clear_dtcs(self, confirm: bool = False) -> dict[str, Any]:
        if confirm is not True:
            return {
                "cleared": False,
                "reason": "Safety check: confirm=True is required to clear DTCs (Mode 04).",
            }
        self.ensure_connected()
        with self._io_lock:
            speed_resp = parse_isotp(self._send("010D", timeout=2.0))
            for ecu, payload in speed_resp.items():
                decoded = decode_pid_payload(payload, mode=0x01)
                if decoded is not None and isinstance(decoded[1], dict):
                    kmh = decoded[1].get("kmh", 0.0)
                    if kmh > 0.0:
                        return {
                            "cleared": False,
                            "reason": f"Safety check: vehicle is moving ({kmh} km/h per ECU {ecu}). Stop the vehicle before clearing DTCs.",
                        }
            lines = self._send("04", timeout=3.0)
        parsed = parse_isotp(lines)
        ok = any(p and p[0] == 0x44 for p in parsed.values()) or any("OK" in ln.upper() for ln in lines)
        return {
            "cleared": ok,
            "raw_lines": lines,
        }
