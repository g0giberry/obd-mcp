"""High-level ELM327 / OBD-II diagnostic client."""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import logging
import math
import os
import statistics
import threading
import time
from typing import Any, Callable, Iterator

from .isotp import parse_isotp, parse_isotp_all, parse_supported_bitmap
from .pids import (
    PID_SPECS,
    PIDSpec,
    decode_dtc_pair,
    decode_dtcs,
    decode_enhanced_dtcs,
    decode_enhanced_pid_value,
    decode_mode06_records,
    decode_mode09_text,
    decode_monitor_status,
    decode_pid_payload,
    describe_dtc,
    resolve_pid,
)
from .pii_guard import env_flag_enabled
from .profiles import ProfileRegistry, describe_dtc_with_profile
from .transports import BaseTransport, TransportError, create_transport, save_adapter_config

log = logging.getLogger(__name__)

# Services that write, clear, reset, or modify ECU state (blocked unless allow_write=True)
_WRITE_SERVICE_PREFIXES = (
    "04",  # Clear DTCs
    "10",  # Diagnostic Session Control (UDS/KWP2000)
    "11",  # ECU Reset
    "14",  # Clear Diagnostic Information (UDS)
    "27",  # Security Access
    "28",  # Communication Control
    "2E",  # Write Data By Identifier
    "2F",  # Input Output Control By Identifier
    "30",  # KWP2000 Input Output Control By Local Identifier
    "31",  # Routine Control
    "34",  # Request Download
    "36",  # Transfer Data
    "37",  # Request Transfer Exit
    "3B",  # KWP2000 Write Data By Local Identifier
    "3D",  # Write Memory By Address
    "85",  # Control DTC Setting
    "B8",  # Subaru SSM-over-CAN Write Single Address
)


def _extract_numeric_value(pid_name: str, decoded: Any) -> float | None:
    if isinstance(decoded, (int, float)) and not isinstance(decoded, bool):
        return float(decoded)
    if isinstance(decoded, dict):
        if "lambda" in decoded:
            return float(decoded["lambda"])
        if "voltage_v" in decoded:
            return float(decoded["voltage_v"])
        if "current_ma" in decoded:
            return float(decoded["current_ma"])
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


def _default_tx_for_rx(rx_header: str) -> str | None:
    """Derive standard OBD-II TX header from an ECU RX header (11-bit or 29-bit)."""
    rx = rx_header.strip().upper()
    if len(rx) == 3:
        try:
            val = int(rx, 16)
        except ValueError:
            return None
        if 0x7E8 <= val <= 0x7EF:
            return f"{val - 8:03X}"
    elif len(rx) == 8 and rx.startswith("18DAF1"):
        return f"18DA{rx[6:8]}F1"
    return None


def _is_write_command(command: str) -> str | None:
    """Return the matched write-service prefix if command is state-changing, else None."""
    compact = command.strip().upper().replace(" ", "")
    if not compact or compact.startswith("AT"):
        return None
    for prefix in _WRITE_SERVICE_PREFIXES:
        if compact.startswith(prefix):
            return prefix
    return None


def _is_disallowed_profile_command(command: str) -> str | None:
    """Return reason token if a profile/imported command is a write or adapter-control command."""
    compact = command.strip().upper().replace(" ", "")
    if not compact:
        return None
    if compact.startswith("AT") or compact.startswith("ST"):
        return compact[:2]
    return _is_write_command(compact)


_O2_TO_WIDEBAND_FALLBACK: dict[int, tuple[tuple[int, str], ...]] = {
    0x14: ((0x24, "AF_B1S1"), (0x34, "AF_B1S1_CURRENT")),
    0x18: ((0x28, "AF_B2S1"), (0x38, "AF_B2S1_CURRENT")),
}

DEFAULT_ENHANCED_PROBE_COMMANDS = [
    "19 02 FF",
    "18 00 FF 00",
    "22 F1 90",
    "21 00",
]


class AdaptivePollThrottle:
    """Bus-load guard that clamps minimum poll intervals and backs off on latency/errors."""

    def __init__(
        self,
        requested_interval_s: float,
        pid_count: int,
        max_interval_s: float | None = None,
        min_breather_s: float = 0.02,
    ) -> None:
        pid_floor_s = min(1.0, max(0.05, 0.02 * max(1, int(pid_count))))
        floor_s = pid_floor_s
        raw_env = os.environ.get("OBD2_MIN_POLL_INTERVAL_MS")
        if raw_env:
            try:
                parsed_ms = float(raw_env.strip())
                if parsed_ms > 0:
                    floor_s = max(0.01, min(2.0, parsed_ms / 1000.0))
            except ValueError:
                pass
        self.requested_interval_s = float(requested_interval_s)
        self.base_interval_s = max(floor_s, min(2.0, self.requested_interval_s))
        self.effective_interval_s = self.base_interval_s
        self._last_healthy_interval_s = self.base_interval_s
        self._in_error_backoff = False
        self.max_interval_s = (
            float(max_interval_s)
            if max_interval_s is not None
            else min(5.0, max(self.base_interval_s * 4.0, 2.0))
        )
        self.min_breather_s = max(0.005, float(min_breather_s))
        self.floor_clamped = self.base_interval_s > self.requested_interval_s + 1e-6
        self.throttle_events = 0
        self.overrun_count = 0
        self.consecutive_errors = 0
        self.clean_streak = 0
        self.max_cycle_s = 0.0

    def record_cycle(self, cycle_elapsed_s: float, had_values: bool) -> float:
        """Update backoff state after a polling cycle and return recommended sleep seconds."""
        self.max_cycle_s = max(self.max_cycle_s, cycle_elapsed_s)
        if not had_values:
            return self.record_error()
        if cycle_elapsed_s > self.effective_interval_s * 0.85:
            self._in_error_backoff = False
            self.overrun_count += 1
            self.throttle_events += 1
            self.consecutive_errors = 0
            self.clean_streak = 0
            self.effective_interval_s = min(
                self.max_interval_s,
                max(self.effective_interval_s * 1.5, cycle_elapsed_s * 1.35),
            )
            self._last_healthy_interval_s = self.effective_interval_s
            return max(self.min_breather_s, self.effective_interval_s - cycle_elapsed_s)
        if self._in_error_backoff:
            self.effective_interval_s = min(
                self.max_interval_s,
                max(self._last_healthy_interval_s, cycle_elapsed_s * 1.35),
            )
            self._in_error_backoff = False
            self.consecutive_errors = 0
            self.clean_streak = 0
            return max(0.0, self.effective_interval_s - cycle_elapsed_s)
        self.consecutive_errors = 0
        if cycle_elapsed_s <= self.effective_interval_s * 0.65:
            self.clean_streak += 1
            if self.clean_streak >= 5 and self.effective_interval_s > self.base_interval_s:
                self.effective_interval_s = max(
                    self.base_interval_s,
                    self.effective_interval_s * 0.85,
                )
                self._last_healthy_interval_s = self.effective_interval_s
                self.clean_streak = 0
        else:
            self.clean_streak = 0
        return max(0.0, self.effective_interval_s - cycle_elapsed_s)

    def record_error(self) -> float:
        """Apply exponential backoff after an adapter error or empty polling cycle."""
        self._in_error_backoff = True
        self.consecutive_errors += 1
        self.throttle_events += 1
        self.clean_streak = 0
        backoff_s = 0.25 * (2 ** min(self.consecutive_errors - 1, 4))
        self.effective_interval_s = min(
            self.max_interval_s,
            max(self.effective_interval_s * 2.0, backoff_s),
        )
        return self.effective_interval_s

    def snapshot(self) -> dict[str, Any]:
        return {
            "requested_interval_ms": int(round(self.requested_interval_s * 1000)),
            "base_interval_ms": int(round(self.base_interval_s * 1000)),
            "effective_interval_ms": int(round(self.effective_interval_s * 1000)),
            "floor_clamped": self.floor_clamped,
            "throttled": (
                self.effective_interval_s > self.base_interval_s + 1e-6
                or self.throttle_events > 0
            ),
            "throttle_events": self.throttle_events,
            "overrun_count": self.overrun_count,
            "consecutive_errors": self.consecutive_errors,
            "max_cycle_ms": int(round(self.max_cycle_s * 1000)),
        }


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
        self._adapter_capabilities: dict[str, Any] = {}
        self._supported_pids: dict[str, set[int]] = {}
        self._cached_vin: str | None = None
        self._cached_cal_id: str | None = None
        self._cached_cal_ids: list[str] = []
        self._cached_cal_ids_by_rx: dict[str, str] = {}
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
        self._watch_throttle: AdaptivePollThrottle | None = None

    @property
    def cached_vin(self) -> str | None:
        return self._cached_vin

    @property
    def cached_cal_ids(self) -> list[str]:
        return list(self._cached_cal_ids)

    @property
    def cached_cal_ids_by_rx(self) -> dict[str, str]:
        return dict(self._cached_cal_ids_by_rx)

    @property
    def cached_cal_ids_by_ecu(self) -> dict[str, str]:
        return dict(self._cached_cal_ids_by_rx)

    @property
    def is_connected(self) -> bool:
        return self._transport is not None and self._transport.is_connected() and self._initialized

    @property
    def transport_name(self) -> str | None:
        return self._transport.name if self._transport is not None else None

    @property
    def profiles(self) -> ProfileRegistry:
        return self._profiles

    def _match_cached_profile(self) -> dict[str, Any] | None:
        proto = self._adapter_info.get("protocol")
        cal_candidates = list(self._cached_cal_ids) or (
            [self._cached_cal_id] if self._cached_cal_id else []
        )
        if not cal_candidates:
            return self._profiles.match_vehicle(
                vin=self._cached_vin,
                cal_id=None,
                ecu_name=self._cached_ecu_name,
                protocol=proto,
            )
        best_prof: dict[str, Any] | None = None
        best_rank = -1
        for cid in cal_candidates:
            prof = self._profiles.match_vehicle(
                vin=self._cached_vin,
                cal_id=cid,
                ecu_name=self._cached_ecu_name,
                protocol=proto,
            )
            if prof is None:
                continue
            rank = int((prof.get("_match_details") or {}).get("score", 0))
            if rank > best_rank:
                best_rank = rank
                best_prof = prof
        return best_prof

    def get_matched_profile(self) -> dict[str, Any] | None:
        if self._matched_profile is not None:
            return self._matched_profile
        if self._cached_vin or self._cached_cal_id or self._cached_cal_ids or self._cached_ecu_name:
            self._matched_profile = self._match_cached_profile()
        return self._matched_profile

    def save_profile(
        self,
        profile: dict[str, Any],
        scope: str = "user",
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Validate, save, hot-reload, and invalidate cached matched profile."""
        res = self._profiles.save_profile(profile=profile, scope=scope, filename=filename)
        self._matched_profile = None
        return res

    def status(self) -> dict[str, Any]:
        prof = self.get_matched_profile()
        return {
            "connected": self.is_connected,
            "transport": self.transport_name,
            "target": self._transport.target if self._transport else None,
            "adapter": self._adapter_info,
            "vin": self._cached_vin,
            "matched_profile": prof["id"] if prof else None,
            "match_confidence": prof.get("_match_confidence") if prof else None,
            "watch": self.watch_status(),
        }

    def connect(
        self,
        transport: str = "auto",
        target: str | None = None,
        baudrate: int | None = None,
        save_default: bool = False,
    ) -> dict[str, Any]:
        self.disconnect()
        with self._io_lock:
            t = create_transport(transport=transport, target=target, baudrate=baudrate)
            meta = t.connect()
            self._transport = t
            try:
                self._init_elm327()
                self._discover_supported_pids()
            except Exception:
                self.disconnect()
                raise
            self._initialized = True
            result: dict[str, Any] = {
                "connected": True,
                **meta,
                **self._adapter_info,
                "ecus": sorted(self._supported_pids.keys()),
                "supported_pid_count": len(self._all_supported_pids()),
            }
            if save_default:
                saved_path = save_adapter_config(
                    transport=t.name,
                    target=t.target,
                    baudrate=getattr(t, "baudrate", baudrate),
                )
                result["saved_default_path"] = saved_path
            return result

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
            self._adapter_capabilities = {}
            self._supported_pids = {}
            self._cached_vin = None
            self._cached_cal_id = None
            self._cached_cal_ids = []
            self._cached_cal_ids_by_rx = {}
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

    def _safe_probe_line(self, command: str, timeout: float = 1.5) -> str:
        try:
            lines = self._send(command, timeout=timeout)
        except Exception:
            return ""
        return " ".join(ln.strip() for ln in lines if ln.strip()).strip()

    def _detect_adapter_capabilities(self) -> dict[str, Any]:
        ati = self._safe_probe_line("ATI")
        sti = self._safe_probe_line("STI")
        desc = self._safe_probe_line("AT@1")
        atal = self._safe_probe_line("ATAL")

        elm_version = ati if ati and "?" not in ati and "NO DATA" not in ati.upper() else ""
        stn_version = sti if "STN" in sti.upper() else ""
        device_desc = desc if desc and "?" not in desc and "NO DATA" not in desc.upper() else ""
        atal_ok = bool(atal) and "?" not in atal and "ERROR" not in atal.upper()

        supports_stn = bool(stn_version)
        if supports_stn:
            family = "stn"
        elif "2.1" in elm_version and not atal_ok:
            family = "elm327_clone"
        elif self._transport is not None and self._transport.name == "mock":
            family = "mock"
        else:
            family = "elm327"

        caps = {
            "family": family,
            "elm_version": elm_version or None,
            "stn_version": stn_version or None,
            "device_description": device_desc or None,
            "supports_stn": supports_stn,
            "supports_ms_can": supports_stn,
            "supports_sw_can": supports_stn,
            "supports_long_frames": atal_ok,
            "bus_modes": ["hs_can", "ms_can", "sw_can"] if supports_stn else ["hs_can"],
        }
        self._adapter_capabilities = caps
        return caps

    def _init_elm327(self) -> None:
        atz = self._send("ATZ", timeout=4.0)
        if not atz:
            raise TransportError("No response from ELM327 adapter on ATZ")
        self._send("ATE0", timeout=1.5)
        self._send("ATL0", timeout=1.5)
        self._send("ATS1", timeout=1.5)
        self._send("ATH1", timeout=1.5)
        self._send("ATSP0", timeout=1.5)
        caps = self._detect_adapter_capabilities()
        voltage_lines = self._send("ATRV", timeout=1.5)
        # Trigger protocol negotiation
        self._send("0100", timeout=6.0)
        proto_lines = self._send("ATDP", timeout=1.5)
        self._adapter_info = {
            "adapter_id": " ".join(atz).strip(),
            "voltage": " ".join(voltage_lines).strip() if voltage_lines else None,
            "protocol": " ".join(proto_lines).strip() if proto_lines else None,
            "capabilities": caps,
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
            # Order primary ECM responses (7E8 / 18DAF110) before TCM/other ECUs
            ordered_items = sorted(
                resp.items(),
                key=lambda kv: (0 if kv[0] in ("7E8", "18DAF110") else 1, kv[0]),
            )
            for ecu, payload in ordered_items:
                val = decode_mode09_text(payload, is_binary=is_bin)
                if val:
                    identity.setdefault(ecu, {})[key] = val
                    if key == "vin" and not self._cached_vin:
                        self._cached_vin = val
                    elif key == "cal_id":
                        self._cached_cal_ids_by_rx[ecu.strip().upper()] = val
                        if val not in self._cached_cal_ids:
                            self._cached_cal_ids.append(val)
                        if not self._cached_cal_id:
                            self._cached_cal_id = val
                    elif key == "ecu_name" and not self._cached_ecu_name:
                        self._cached_ecu_name = val
        self._matched_profile = self._match_cached_profile()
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

        throttle = AdaptivePollThrottle(
            requested_interval_s=float(interval_ms) / 1000.0,
            pid_count=len(specs),
        )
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
            cycle_elapsed = now - loop_start
            sleep_s = throttle.record_cycle(cycle_elapsed, had_values=bool(values))
            if now >= end:
                break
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
            "interval_ms": int(round(throttle.base_interval_s * 1000)),
            "sample_count": len(samples),
            "stats": stats,
            "unknown_pids": unknown,
            "throttle": throttle.snapshot(),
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
        supported = self._all_supported_pids()
        substituted: dict[str, str] = {}
        skipped_unsupported: list[str] = []
        specs: list[PIDSpec] = []
        unknown: list[str] = []
        for p in requested:
            spec = resolve_pid(p)
            if spec is None:
                unknown.append(p)
                continue
            if supported and spec.pid not in supported:
                fallbacks = _O2_TO_WIDEBAND_FALLBACK.get(spec.pid) or ()
                matched_fb = None
                for fb_pid, _fb_name in fallbacks:
                    if fb_pid in supported and fb_pid in PID_SPECS:
                        matched_fb = PID_SPECS[fb_pid]
                        break
                if matched_fb is not None:
                    substituted[spec.name] = matched_fb.name
                    if all(s.pid != matched_fb.pid for s in specs):
                        specs.append(matched_fb)
                    continue
                skipped_unsupported.append(spec.name)
                continue
            if all(s.pid != spec.pid for s in specs):
                specs.append(spec)
        if not specs:
            # If all requested PIDs were filtered out by capability check, fall back cleanly
            if skipped_unsupported:
                raise ValueError(
                    f"None of the requested PIDs are supported by this vehicle: {skipped_unsupported}"
                )
            raise ValueError(f"No valid PIDs resolved from {requested!r}")

        window_s = max(5.0, min(300.0, float(window_seconds)))
        throttle = AdaptivePollThrottle(
            requested_interval_s=float(interval_ms) / 1000.0,
            pid_count=len(specs),
        )
        interval_s = throttle.base_interval_s
        post_stall_s = max(0.1, min(30.0, float(post_stall_seconds)))

        with self._watch_lock:
            self._watch_specs = specs
            self._watch_window_s = window_s
            self._watch_interval_s = interval_s
            self._watch_throttle = throttle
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
        if substituted:
            status["substituted_pids"] = substituted
        if skipped_unsupported:
            status["skipped_unsupported_pids"] = skipped_unsupported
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
                    sleep_s = (
                        self._watch_throttle.record_error()
                        if self._watch_throttle is not None
                        else 0.25
                    )
                log.warning("Watch loop error: %s", exc)
                self._watch_stop.wait(sleep_s)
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
            with self._watch_lock:
                sleep_s = (
                    self._watch_throttle.record_cycle(elapsed, had_values=bool(values))
                    if self._watch_throttle is not None
                    else max(0.0, interval_s - elapsed)
                )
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
            status: dict[str, Any] = {
                "watching": watching,
                "pids": [s.name for s in self._watch_specs],
                "window_seconds": self._watch_window_s,
                "interval_ms": int(round(self._watch_interval_s * 1000)),
                "auto_freeze_on_stall": self._watch_auto_freeze,
                "buffered_samples": buffered,
                "buffered_span_seconds": span,
                "total_samples": self._watch_total_samples,
                "auto_captured_event_count": len(self._watch_events),
                "last_error": self._watch_last_error,
            }
            if self._watch_throttle is not None:
                status["throttle"] = self._watch_throttle.snapshot()
            return status

    def capture_watch(self, stop_after: bool = False) -> dict[str, Any]:
        with self._watch_lock:
            raw_samples = list(self._watch_buffer)
            specs = list(self._watch_specs)
            interval_s = self._watch_interval_s
            events = list(self._watch_events)
            throttle_snap = (
                self._watch_throttle.snapshot() if self._watch_throttle is not None else None
            )
        result = self._snapshot_buffer(raw_samples, specs, interval_s)
        result["auto_captured_events"] = events
        result["watching"] = self._watch_thread is not None and self._watch_thread.is_alive()
        if throttle_snap is not None:
            result["throttle"] = throttle_snap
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

    @contextmanager
    def _target_ecu(
        self,
        tx_header: str,
        rx_header: str | None = None,
        broadcast_header: str | None = None,
        requires_rx_filter: bool = False,
        bus: str | None = None,
    ) -> Iterator[None]:
        """Temporarily switch ELM327/STN bus & TX/RX headers (11-bit or 29-bit) under _io_lock.

        Never sleeps inside _io_lock. Always restores broadcast addressing & HS-CAN in finally.
        """
        bus_mode = bus.strip().lower() if bus else None
        if bus_mode in ("ms_can", "sw_can"):
            if not self._adapter_capabilities.get(f"supports_{bus_mode}"):
                raise TransportError(
                    f"ECU requires {bus_mode.upper()}, but connected adapter "
                    f"({self._adapter_info.get('adapter_id')}) only supports HS-CAN. "
                    "Use an STN-based adapter (e.g. OBDLink EX/MX+ or vLinker)."
                )
        stp_cmd = {"ms_can": "STP 53", "sw_can": "STP 61"}.get(bus_mode or "")

        tx = tx_header.strip().upper()
        is_29bit = len(tx) == 8
        rx = rx_header.strip().upper() if rx_header else None
        bcast = (
            broadcast_header.strip().upper()
            if broadcast_header
            else ("18DB33F1" if is_29bit else "7DF")
        )
        rx_filter_set = False
        bus_switched = False
        with self._io_lock:
            try:
                if stp_cmd:
                    stp_resp = self._send(stp_cmd, timeout=1.5)
                    bus_switched = True
                    joined = " ".join(stp_resp).upper()
                    if "OK" not in joined:
                        raise TransportError(
                            f"Adapter failed to switch to {bus_mode.upper()} via '{stp_cmd}': {stp_resp}"
                        )
                if is_29bit:
                    self._send(f"ATCP {tx[:2]}", timeout=1.5)
                    self._send(f"ATSH {tx[2:]}", timeout=1.5)
                else:
                    self._send(f"ATSH {tx}", timeout=1.5)
                if requires_rx_filter and rx:
                    self._send(f"ATCRA {rx}", timeout=1.5)
                    rx_filter_set = True
                yield
            finally:
                if rx_filter_set:
                    try:
                        self._send("ATCRA", timeout=1.5)
                    except Exception:
                        pass
                if bus_switched:
                    try:
                        self._send("ATSP0", timeout=1.5)
                    except Exception:
                        pass
                try:
                    if len(bcast) == 8:
                        self._send(f"ATCP {bcast[:2]}", timeout=1.5)
                        self._send(f"ATSH {bcast[2:]}", timeout=1.5)
                    else:
                        self._send(f"ATSH {bcast}", timeout=1.5)
                except Exception:
                    pass

    def _resolve_profile(self, profile_id: str | None = None) -> dict[str, Any] | None:
        if profile_id:
            return self._profiles.get_profile(profile_id)
        return self.get_matched_profile()

    def read_enhanced_dtcs(
        self,
        ecu: str | None = None,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        """Query enhanced DTC commands defined on the matched (or specified) profile."""
        self.ensure_connected()
        prof = self._resolve_profile(profile_id)
        if prof is None:
            return {
                "profile_id": None,
                "results": {},
                "reason": "No matched vehicle profile available.",
            }
        broadcast = (prof.get("quirks") or {}).get("broadcast_header")
        ecus = prof.get("ecus") or {}
        results: dict[str, Any] = {}
        for ecu_key, cfg in ecus.items():
            if ecu and ecu_key.lower() != ecu.strip().lower():
                continue
            cmd = str(cfg.get("enhanced_dtc_cmd") or "").strip()
            tx = cfg.get("tx_header")
            if not cmd or not tx:
                continue
            blocked = _is_disallowed_profile_command(cmd)
            if blocked:
                results[ecu_key] = {
                    "command": cmd,
                    "error": f"Blocked disallowed command '{blocked}' in profile enhanced_dtc_cmd",
                }
                continue
            try:
                with self._target_ecu(
                    tx_header=tx,
                    rx_header=cfg.get("rx_header"),
                    broadcast_header=broadcast,
                    requires_rx_filter=bool(cfg.get("requires_rx_filter")),
                    bus=cfg.get("protocol") if cfg.get("protocol") in ("ms_can", "sw_can") else None,
                ):
                    raw_lines = self._send(cmd, timeout=3.0)
            except TransportError as exc:
                results[ecu_key] = {
                    "command": cmd,
                    "tx_header": tx,
                    "error": str(exc),
                }
                continue
            parsed_map = parse_isotp_all(raw_lines)
            if not parsed_map:
                results[ecu_key] = {
                    "command": cmd,
                    "tx_header": tx,
                    "dtcs": [],
                    "raw_lines": raw_lines,
                }
                continue
            ecu_out: list[dict[str, Any]] = []
            for rx_id, msgs in parsed_map.items():
                for payload in msgs:
                    decoded = decode_enhanced_dtcs(payload)
                    if decoded.get("dtcs"):
                        enriched_dtcs = []
                        for dtc in decoded["dtcs"]:
                            extra = describe_dtc_with_profile(
                                dtc["code"],
                                dtc["description"],
                                profile=prof,
                            )
                            enriched_dtcs.append({**dtc, **extra})
                        decoded["dtcs"] = enriched_dtcs
                    ecu_out.append({"rx_header": rx_id, **decoded})
            results[ecu_key] = {
                "command": cmd,
                "tx_header": tx,
                "responses": ecu_out,
            }
        return {
            "profile_id": prof["id"],
            "results": results,
        }

    def read_enhanced_pids(
        self,
        pid_ids: list[str] | None = None,
        ecu: str | None = None,
        include_experimental: bool = False,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        """Read declarative enhanced PIDs (Mode 21/22/SSM-over-CAN) from a profile."""
        self.ensure_connected()
        prof = self._resolve_profile(profile_id)
        if prof is None:
            return {
                "profile_id": None,
                "readings": {},
                "errors": {},
                "skipped": [],
                "reason": "No matched vehicle profile available.",
            }
        allowed_statuses = {"verified", "experimental"} if include_experimental else {"verified"}
        broadcast = (prof.get("quirks") or {}).get("broadcast_header")
        ecus = prof.get("ecus") or {}
        wanted = {p.strip().lower() for p in pid_ids} if pid_ids else None
        specs = [
            spec
            for spec in (prof.get("enhanced_pids") or [])
            if (wanted is None or str(spec.get("id", "")).lower() in wanted)
            and (not ecu or str(spec.get("ecu", "")).lower() == ecu.strip().lower())
        ]

        live_cal_ids = {
            c.strip().upper()
            for c in ([*self._cached_cal_ids, self._cached_cal_id])
            if c and c.strip()
        }
        needs_cal_lookup = (not live_cal_ids) and any(
            str(s.get("status", "planned")) == "verified"
            and bool([c for c in (s.get("verified_cal_ids") or []) if str(c).strip()])
            for s in specs
        )
        if needs_cal_lookup:
            try:
                self.read_identity()
            except TransportError:
                pass
            live_cal_ids = {
                c.strip().upper()
                for c in ([*self._cached_cal_ids, self._cached_cal_id])
                if c and c.strip()
            }

        readings: dict[str, Any] = {}
        errors: dict[str, Any] = {}
        skipped: list[dict[str, str]] = []

        for spec in specs:
            sid = str(spec.get("id", ""))
            ecu_key = str(spec.get("ecu", ""))
            declared_status = str(spec.get("status", "planned"))
            verified_cals = [
                str(c).strip().upper()
                for c in (spec.get("verified_cal_ids") or [])
                if str(c).strip()
            ]
            if declared_status == "verified" and verified_cals:
                cal_verified = bool(live_cal_ids & set(verified_cals))
                effective_status = "verified" if cal_verified else "experimental"
            else:
                cal_verified = declared_status == "verified"
                effective_status = declared_status

            cmd = str(spec.get("command") or "").strip()
            if effective_status not in allowed_statuses:
                if declared_status == "verified" and not cal_verified:
                    skipped.append({
                        "id": sid,
                        "reason": (
                            f"unverified_cal_id (verified on {verified_cals}; "
                            f"connected {sorted(live_cal_ids)}); pass include_experimental=True to test"
                        ),
                    })
                else:
                    skipped.append({"id": sid, "reason": f"status={declared_status!r}"})
                continue
            if not cmd or cmd.upper() == "TBD":
                skipped.append({"id": sid, "reason": "command is TBD"})
                continue
            blocked = _is_disallowed_profile_command(cmd)
            if blocked:
                errors[sid] = {"error": f"Blocked disallowed command '{blocked}'", "command": cmd}
                continue
            ecu_cfg = ecus.get(ecu_key)
            if not ecu_cfg or not ecu_cfg.get("tx_header"):
                errors[sid] = {"error": f"ECU {ecu_key!r} missing tx_header", "command": cmd}
                continue
            try:
                with self._target_ecu(
                    tx_header=ecu_cfg["tx_header"],
                    rx_header=ecu_cfg.get("rx_header"),
                    broadcast_header=broadcast,
                    requires_rx_filter=bool(ecu_cfg.get("requires_rx_filter")),
                    bus=ecu_cfg.get("protocol") if ecu_cfg.get("protocol") in ("ms_can", "sw_can") else None,
                ):
                    raw_lines = self._send(cmd, timeout=2.5)
            except TransportError as exc:
                errors[sid] = {"error": str(exc), "command": cmd}
                continue
            parsed = parse_isotp(raw_lines)
            if not parsed:
                errors[sid] = {"error": "NO DATA", "command": cmd, "raw_lines": raw_lines}
                continue
            pref_rx = str(ecu_cfg.get("rx_header") or "").strip().upper()
            if pref_rx and pref_rx in parsed:
                rx_id, payload = pref_rx, parsed[pref_rx]
            else:
                rx_id, payload = next(iter(parsed.items()))
            decoded = decode_enhanced_pid_value(payload, spec)
            if decoded.get("ok"):
                entry: dict[str, Any] = {
                    "name": spec.get("name"),
                    "ecu": ecu_key,
                    "rx_header": rx_id,
                    "status": effective_status,
                    **decoded,
                }
                if declared_status != effective_status:
                    entry["declared_status"] = declared_status
                    entry["cal_id_verified"] = False
                readings[sid] = entry
            else:
                errors[sid] = {
                    "name": spec.get("name"),
                    "ecu": ecu_key,
                    "rx_header": rx_id,
                    "command": cmd,
                    **decoded,
                }

        return {
            "profile_id": prof["id"],
            "match_confidence": prof.get("_match_confidence"),
            "readings": readings,
            "errors": errors,
            "skipped": skipped,
        }

    def probe_vehicle_capabilities(self) -> dict[str, Any]:
        """Run a strictly read-only capability & dialect probe for standardized vehicle onboarding."""
        self.ensure_connected()
        identity = self.read_identity()
        supported = self._all_supported_pids()
        prof = self.get_matched_profile()

        # Mode 06 bitmap discovery only (fast, read-only)
        mode06_mids: dict[str, list[str]] = {}
        for base in (0x00, 0x20, 0x40, 0x60, 0x80, 0xA0):
            resp = parse_isotp(self._send(f"06{base:02X}", timeout=2.0))
            any_more = False
            for ecu_id, payload in resp.items():
                mids = parse_supported_bitmap(payload, 0x46, base)
                if mids:
                    existing = set(mode06_mids.get(ecu_id, []))
                    existing.update(f"0x{m:02X}" for m in mids)
                    mode06_mids[ecu_id] = sorted(existing)
                    if (base + 0x20) in mids:
                        any_more = True
            if not any_more:
                break

        has_narrow_b1 = 0x14 in supported
        has_wide_b1 = (0x24 in supported) or (0x34 in supported)
        if has_wide_b1 and has_narrow_b1:
            o2_type = "mixed"
        elif has_wide_b1:
            o2_type = "wideband"
        else:
            o2_type = "narrowband"

        bank_count = (
            2
            if any(p in supported for p in (0x08, 0x09, 0x18, 0x19, 0x28, 0x38))
            else 1
        )
        proto_str = str(self._adapter_info.get("protocol") or "")
        can_id_bits = 29 if "29/" in proto_str else 11
        has_ecu_name = any(
            isinstance(d, dict) and bool(d.get("ecu_name"))
            for d in identity.values()
        )
        broadcast = (prof.get("quirks") or {}).get("broadcast_header") if prof else (
            "18DB33F1" if can_id_bits == 29 else "7DF"
        )

        # Build ECU list to probe
        ecu_targets: dict[str, dict[str, Any]] = {}
        if prof:
            for ecu_key, cfg in (prof.get("ecus") or {}).items():
                if cfg.get("tx_header"):
                    ecu_targets[ecu_key] = {
                        "tx_header": cfg["tx_header"],
                        "rx_header": cfg.get("rx_header"),
                        "requires_rx_filter": bool(cfg.get("requires_rx_filter")),
                        "probe_commands": list(cfg.get("probe_commands") or []),
                        "bus": cfg.get("protocol") if cfg.get("protocol") in ("ms_can", "sw_can") else None,
                    }
        known_rx = {t["rx_header"] for t in ecu_targets.values() if t.get("rx_header")}
        discovered_rx = sorted(set(identity.keys()) | set(self._supported_pids.keys()))
        for rx_id in discovered_rx:
            if rx_id in known_rx:
                continue
            tx = _default_tx_for_rx(rx_id)
            if tx:
                ecu_targets[rx_id.lower()] = {
                    "tx_header": tx,
                    "rx_header": rx_id,
                    "requires_rx_filter": False,
                    "probe_commands": [],
                    "bus": None,
                }

        dialect_probes: dict[str, list[dict[str, Any]]] = {}
        for ecu_key, target in ecu_targets.items():
            cmds: list[str] = []
            for c in (*DEFAULT_ENHANCED_PROBE_COMMANDS, *target["probe_commands"]):
                cu = c.strip().upper()
                if cu and cu not in cmds and not _is_disallowed_profile_command(cu):
                    cmds.append(cu)
            ecu_results: list[dict[str, Any]] = []
            pref_rx = str(target.get("rx_header") or "").strip().upper()
            for cmd in cmds:
                try:
                    with self._target_ecu(
                        tx_header=target["tx_header"],
                        rx_header=target.get("rx_header"),
                        broadcast_header=broadcast,
                        requires_rx_filter=target["requires_rx_filter"],
                        bus=target.get("bus"),
                    ):
                        raw_lines = self._send(cmd, timeout=2.0)
                except TransportError as exc:
                    ecu_results.append({
                        "command": cmd,
                        "status": "unsupported_bus",
                        "error": str(exc),
                    })
                    continue
                parsed = parse_isotp(raw_lines)
                if not parsed:
                    ecu_results.append({
                        "command": cmd,
                        "status": "no_data",
                    })
                else:
                    if pref_rx and pref_rx in parsed:
                        rx_id, payload = pref_rx, parsed[pref_rx]
                    else:
                        rx_id, payload = next(iter(parsed.items()))
                    if payload and payload[0] == 0x7F and len(payload) >= 3:
                        ecu_results.append({
                            "command": cmd,
                            "status": "nrc",
                            "rx_header": rx_id,
                            "nrc": f"0x{payload[2]:02X}",
                            "raw_hex": payload.hex(" ").upper(),
                        })
                    else:
                        ecu_results.append({
                            "command": cmd,
                            "status": "positive",
                            "rx_header": rx_id,
                            "raw_hex": payload.hex(" ").upper(),
                        })
            dialect_probes[ecu_key] = ecu_results

        # Capability-aware recommended watch presets
        recommended: dict[str, dict[str, Any]] = {}
        primary_o2 = (
            "AF_B1S1"
            if 0x24 in supported
            else (
                "AF_B1S1_CURRENT"
                if 0x34 in supported
                else ("O2_B1S1" if has_narrow_b1 else None)
            )
        )
        idle_pids = [
            p
            for p in (
                "RPM",
                primary_o2,
                "STFT_B1",
                "LTFT_B1",
                "MAF" if 0x10 in supported else ("INTAKE_MAP" if 0x0B in supported else None),
                "MODULE_VOLTAGE" if 0x42 in supported else None,
                "RELATIVE_THROTTLE" if 0x45 in supported else None,
            )
            if p and (resolve_pid(p) is not None) and (resolve_pid(p).pid in supported)
        ]
        if idle_pids:
            recommended["idle_stall_baseline"] = {
                "description": "Capability-matched rolling watch preset for idle and stall diagnostics.",
                "pids": idle_pids,
                "window_seconds": 30,
                "interval_ms": 200,
                "auto_freeze_on_stall": True,
            }
        evap_pids = [
            p
            for p in ("RPM", "EVAP_PURGE", "EVAP_VAPOR_PRESSURE", "STFT_B1", "LTFT_B1", "FUEL_LEVEL")
            if resolve_pid(p) is not None and resolve_pid(p).pid in supported
        ]
        if "EVAP_PURGE" in evap_pids or "EVAP_VAPOR_PRESSURE" in evap_pids:
            recommended["evap_leak_check"] = {
                "description": "Capability-matched EVAP purge and vapor pressure watch preset.",
                "pids": evap_pids,
                "window_seconds": 45,
                "interval_ms": 250,
                "auto_freeze_on_stall": False,
            }

        # Stage 1A: strictly read-only bidirectional eligibility summary
        readiness = self.read_monitor_status()
        readiness_summary: dict[str, dict[str, str]] = {
            ecu_id: dict(info.get("monitors") or {})
            for ecu_id, info in readiness.items()
        }
        profile_acts = list((prof.get("actuators") or [])) if prof else []
        verified_acts = [a["id"] for a in profile_acts if a.get("status") == "verified"]
        planned_acts = [a["id"] for a in profile_acts if a.get("status") != "verified"]

        def _elig(required_any_groups: list[tuple[int, ...]]) -> dict[str, Any]:
            avail: list[str] = []
            missing: list[str] = []
            for group in required_any_groups:
                matched = [PID_SPECS[p].name for p in group if p in supported and p in PID_SPECS]
                if matched:
                    avail.append(matched[0])
                else:
                    missing.append("/".join(PID_SPECS[p].name for p in group if p in PID_SPECS))
            return {
                "eligible": len(missing) == 0,
                "available_sensors": avail,
                "missing_sensors": missing,
            }

        sensor_eligibility = {
            "evap_purge": _elig([(0x0C,), (0x32,), (0x06,)]),
            "evap_vent": _elig([(0x32,), (0x42,)]),
            "evap_seal": _elig([(0x0C,), (0x32,), (0x2E,)]),
            "cooling_fan": _elig([(0x05,), (0x42,)]),
            "idle_rpm": _elig([(0x0C,), (0x45, 0x11), (0x0B, 0x10)]),
            "throttle_sweep": _elig([(0x11,), (0x45,)]),
            "injector_cut": _elig([(0x0C,), (0x05,), (0x14, 0x24, 0x34)]),
            "cylinder_balance": _elig([(0x0C,), (0x05,), (0x14, 0x24, 0x34)]),
            "fuel_pump": _elig([(0x42,)]),
            "lambda_step": _elig([(0x0C,), (0x05,), (0x14, 0x24, 0x34), (0x15,)]),
            "egr": _elig([(0x0C,), (0x05,), (0x2C, 0x2D), (0x0B, 0x10)]),
            "secondary_air": _elig([(0x0C,), (0x12,), (0x14, 0x24, 0x34)]),
            "alternator_control": _elig([(0x0C,), (0x42,), (0x04,)]),
            "injector_pulse": _elig([(0x23, 0x22, 0x0A)]),
        }

        uds_probe_eligible = False
        if prof:
            prof_ecus = prof.get("ecus") or {}
            for act in profile_acts:
                if act.get("status") != "planned":
                    continue
                e_cfg = prof_ecus.get(str(act.get("ecu") or "")) or {}
                tmpl = str(act.get("control_cmd_template") or "").strip().upper().replace(" ", "")
                if (
                    e_cfg.get("protocol") in ("uds_can", "uds_29bit")
                    and e_cfg.get("extended_session_cmd")
                    and e_cfg.get("default_session_cmd")
                    and tmpl.startswith("2F")
                ):
                    uds_probe_eligible = True
                    break

        bidirectional_eligibility = {
            "profile_actuators": {
                "verified_count": len(verified_acts),
                "planned_count": len(planned_acts),
                "verified": verified_acts,
                "planned": planned_acts,
            },
            "readiness_monitors": readiness_summary,
            "has_fuel_rail_pressure": (0x23 in supported) or (0x22 in supported) or (0x0A in supported),
            "has_secondary_air_status": 0x12 in supported,
            "has_egr_pids": (0x2C in supported) or (0x2D in supported),
            "uds_readiness_probe_eligible": uds_probe_eligible,
            "sensor_eligibility": sensor_eligibility,
        }

        return {
            "adapter": {
                "transport": self.transport_name,
                **self._adapter_info,
            },
            "identity": identity,
            "supported_pids": {
                ecu_id: [f"{p:02X}" for p in sorted(pids)]
                for ecu_id, pids in sorted(self._supported_pids.items())
            },
            "mode06_mids": mode06_mids,
            "capabilities": {
                "o2_upstream_type": o2_type,
                "bank_count": bank_count,
                "can_id_bits": can_id_bits,
                "broadcast_header": broadcast,
                "has_evap_vapor_pressure": 0x32 in supported,
                "has_maf": 0x10 in supported,
                "has_map": 0x0B in supported,
                "has_mode09_ecu_name": has_ecu_name,
            },
            "matched_profile": self._profiles.summarize_profile(prof) if prof else None,
            "dialect_probes": dialect_probes,
            "recommended_watch_presets": recommended,
            "bidirectional_eligibility": bidirectional_eligibility,
        }

    def _check_stationary_locked(self) -> tuple[bool, str | None]:
        """Fail-closed stationary check (SPEED == 0 km/h); caller must hold self._io_lock."""
        speed_resp = parse_isotp(self._send("010D", timeout=2.0))
        valid_readings = 0
        for ecu, payload in speed_resp.items():
            decoded = decode_pid_payload(payload, mode=0x01)
            if decoded is not None and isinstance(decoded[1], dict) and "kmh" in decoded[1]:
                valid_readings += 1
                kmh = decoded[1]["kmh"]
                if kmh > 0.0:
                    return (
                        False,
                        f"Safety check: vehicle is moving ({kmh} km/h per ECU {ecu}). Stop the vehicle before clearing DTCs.",
                    )
        if valid_readings == 0:
            return (
                False,
                "Safety check: could not verify vehicle speed (010D returned no valid reading). Ensure the vehicle is stationary with ignition on before clearing DTCs.",
            )
        return (True, None)

    def raw_command(self, command: str, allow_write: bool = False) -> dict[str, Any]:
        self.ensure_connected()
        cmd = command.strip().upper()
        if not cmd:
            raise ValueError("Command must not be empty")
        blocked = _is_write_command(cmd)
        if blocked is not None:
            if not allow_write:
                raise PermissionError(
                    f"Blocked potentially state-changing OBD/UDS service '{blocked}' "
                    f"in command '{cmd}'. Pass allow_write=True only with explicit confirmation "
                    "and set OBD2_ALLOW_RAW_WRITES=1 in the server environment."
                )
            if not env_flag_enabled("OBD2_ALLOW_RAW_WRITES", default=False):
                raise PermissionError(
                    f"Server-side safety gate: raw write service '{blocked}' in command '{cmd}' "
                    "is disabled by default. Set OBD2_ALLOW_RAW_WRITES=1 in the MCP server "
                    "environment to enable raw write commands."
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

    def clear_dtcs(
        self,
        confirm: bool = False,
        pre_clear_backup: Callable[[dict[str, Any]], int | None] | None = None,
    ) -> dict[str, Any]:
        if not env_flag_enabled("OBD2_ALLOW_CLEAR_DTCS", default=False):
            return {
                "cleared": False,
                "reason": (
                    "Server-side safety gate: clearing DTCs (Mode 04) is disabled by default. "
                    "Set OBD2_ALLOW_CLEAR_DTCS=1 in the MCP server environment to enable obd_clear_dtcs."
                ),
            }
        if confirm is not True:
            return {
                "cleared": False,
                "reason": "Safety check: confirm=True is required to clear DTCs (Mode 04).",
            }
        self.ensure_connected()
        with self._io_lock:
            ok_stat, reason = self._check_stationary_locked()
            if not ok_stat:
                return {"cleared": False, "reason": reason}

        backup_session_id: int | None = None
        try:
            dtcs = self.read_dtcs(include_freeze_frame=True)
            readiness = self.read_monitor_status()
            backup_summary: dict[str, Any] = {
                "kind": "pre_clear_backup",
                "adapter": {"transport": self.transport_name, **self._adapter_info},
                "readiness": readiness,
                "dtcs": dtcs,
            }
            if self._cached_vin:
                backup_summary["identity"] = {"cached_vin": self._cached_vin}
            if pre_clear_backup is not None:
                backup_session_id = pre_clear_backup(backup_summary)
        except Exception as exc:
            return {
                "cleared": False,
                "reason": (
                    f"Safety check: pre-clear DTC backup failed ({exc}); "
                    "aborting Mode 04 clear to preserve fault evidence."
                ),
            }

        with self._io_lock:
            ok_stat, reason = self._check_stationary_locked()
            if not ok_stat:
                return {
                    "cleared": False,
                    "reason": reason,
                    "backup_session_id": backup_session_id,
                }
            lines = self._send("04", timeout=3.0)
        parsed = parse_isotp(lines)
        ok = any(p and p[0] == 0x44 for p in parsed.values()) or any("OK" in ln.upper() for ln in lines)
        return {
            "cleared": ok,
            "raw_lines": lines,
            "backup_session_id": backup_session_id,
            "backup_summary": {
                "stored_count": len(dtcs.get("stored", [])),
                "pending_count": len(dtcs.get("pending", [])),
                "permanent_count": len(dtcs.get("permanent", [])),
                "has_freeze_frame": bool((dtcs.get("freeze_frame") or {}).get("dtc")),
            },
        }
