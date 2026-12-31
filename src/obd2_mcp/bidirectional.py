"""Guarded v0.3 bidirectional diagnostics, ActuatorGuard, and active test catalog.

Implements:
- docs/specs/bidirectional-safety-spec.md
- docs/specs/bidirectional-diagnostics-spec.md

CRITICAL:
- Never hold OBDClient._io_lock across time.sleep() or Event.wait().
- Every live actuator command executes exclusively through ActuatorGuard.
- Fail closed on missing sensors, unreadable speed/RPM/voltage, missing host opt-in,
  or unverified/unpinned actuators.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import statistics
import time
from typing import Any

from .bidirectional_cli import is_bidirectional_enabled
from .elm327 import OBDClient, _compute_stats, _extract_numeric_value
from .isotp import parse_isotp
from .pids import decode_pid_payload, resolve_pid
from .profiles import EXCLUDED_ACTUATOR_SERVICES, validate_actuator_static
from .storage import DiagnosticStore
from .transports import TransportError

log = logging.getLogger(__name__)

_HEX_BYTE_RE = re.compile(r"^[0-9A-F]{2}$")
_GEAR_PID_IDS = frozenset({"gear_position", "prndl", "trans_gear", "shift_lever_position"})
_PARK_NEUTRAL_TOKENS = frozenset({"p", "n", "park", "neutral", "p/n", "park/neutral"})

_DEFAULT_MAX_COOLANT_C = 110.0
_DEFAULT_MIN_WARM_COOLANT_C = 70.0
_DEFAULT_MIN_VOLTAGE_V = 11.5
_DEFAULT_CRANK_MIN_VOLTAGE_V = 9.0
_DEFAULT_CRANK_MAX_RPM = 500.0
_DEFAULT_IDLE_MIN_RPM = 400.0
_DEFAULT_IDLE_MAX_RPM = 1200.0
_DEFAULT_RUNNING_WATCHDOG_MIN_RPM = 350.0
_DEFAULT_RUNNING_WATCHDOG_MAX_RPM = 2500.0
_HARD_MAX_DURATION_S = 30.0
_STAGE3_MAX_DURATION_S = 3.0
_ALT_MIN_V = 12.8
_ALT_MAX_V = 14.6
_ALT_ABORT_MAX_V = 15.2
_INJ_PULSE_MAX_MS = 100.0

_LOGICAL_SENSOR_ALIASES: dict[str, tuple[str, ...]] = {
    "FUEL_RAIL_PRESSURE": (
        "FUEL_RAIL_GAUGE_PRESSURE",
        "FUEL_RAIL_PRESSURE_VAC",
        "FUEL_PRESSURE",
    ),
    "O2_B1S1": ("O2_B1S1", "AF_B1S1", "AF_B1S1_CURRENT"),
    "O2_B2S1": ("O2_B2S1", "AF_B2S1", "AF_B2S1_CURRENT"),
}


def _compact(cmd: str | None) -> str:
    return (cmd or "").strip().upper().replace(" ", "")


def is_loopback_host(host: str | None) -> bool:
    """Return True strictly when normalized host is 'localhost' or a loopback IP literal."""
    h = (host or "").strip().strip("[]").lower()
    if not h:
        return False
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def is_loopback_tcp_target(target: str | None) -> bool:
    """Return True strictly when TCP target resolves to localhost or a loopback IP."""
    if not target:
        return False
    raw = target.strip()
    for prefix in ("tcp://", "socket://"):
        if raw.lower().startswith(prefix):
            raw = raw[len(prefix) :]
    host = raw
    if raw.startswith("["):
        end_idx = raw.find("]")
        if end_idx == -1:
            return False
        host = raw[1:end_idx]
    elif ":" in raw:
        host, _port = raw.rsplit(":", 1)
    return is_loopback_host(host)


def _encode_linear_value(value: float, encoding: dict[str, Any]) -> str:
    scale = float(encoding.get("scale", 1.0))
    offset = float(encoding.get("offset", 0.0))
    byte_length = max(1, min(4, int(encoding.get("byte_length", 1))))
    endianness = "little" if encoding.get("endianness") == "little" else "big"
    signed = bool(encoding.get("signed", False))
    raw_int = int(round(float(value) * scale + offset))
    min_int = -(1 << (byte_length * 8 - 1)) if signed else 0
    max_int = (1 << (byte_length * 8 - 1)) - 1 if signed else (1 << (byte_length * 8)) - 1
    raw_int = max(min_int, min(max_int, raw_int))
    raw_bytes = raw_int.to_bytes(byte_length, byteorder=endianness, signed=signed)
    return " ".join(f"{b:02X}" for b in raw_bytes)


def format_control_cmd(
    template: str,
    *,
    value: float | None = None,
    raw_key: str | None = None,
    cylinder: int | None = None,
    state: int | None = None,
    value_encoding: dict[str, Any] | None = None,
    value_map: dict[str, str] | None = None,
) -> str:
    """Format a profile control_cmd_template using value_map/value_encoding and validate strict hex."""
    tmpl = template.strip()
    if not tmpl or tmpl.upper() == "TBD":
        raise ValueError("control_cmd_template is missing or TBD")

    val_num = 0.0 if value is None else float(value)
    val_u8 = max(0, min(255, int(round(val_num))))
    val_pct_u8 = max(0, min(255, int(round(max(0.0, min(100.0, val_num)) * 255.0 / 100.0))))
    val_u16 = max(0, min(65535, int(round(val_num))))
    val_mv_u16 = max(0, min(65535, int(round(val_num * 1000.0))))
    val_rpm_u16 = max(0, min(65535, int(round(val_num * 4.0))))
    cyl_num = 1 if cylinder is None else max(1, min(12, int(cylinder)))
    cyl_mask_u8 = 1 << max(0, min(7, cyl_num - 1))
    state_u8 = 0 if state is None else max(0, min(255, int(state)))

    encoded_value: str | None = None
    if value_map:
        lookup_keys: list[str] = []
        if raw_key is not None:
            lookup_keys.extend([str(raw_key), str(raw_key).lower(), str(raw_key).upper()])
        if cylinder is not None:
            lookup_keys.append(str(int(cylinder)))
        if value is not None:
            if float(value).is_integer():
                lookup_keys.append(str(int(value)))
            lookup_keys.append(str(value))
        if state is not None:
            lookup_keys.append(str(int(state)))
        for k in lookup_keys:
            if k in value_map:
                encoded_value = str(value_map[k]).strip().upper()
                break
        if encoded_value is None and "{value}" in tmpl:
            raise ValueError(
                f"Input key(s) {lookup_keys[:3]} not found in actuator value_map keys {sorted(value_map.keys())}"
            )
    elif value_encoding and "{value}" in tmpl:
        encoded_value = _encode_linear_value(val_num, value_encoding)
    elif "{value}" in tmpl:
        encoded_value = f"{val_u8:02X}"

    substitutions = {
        "value": encoded_value or f"{val_u8:02X}",
        "value_hex": f"{val_u8:02X}",
        "value_u8": f"{val_u8:02X}",
        "value_pct_u8": f"{val_pct_u8:02X}",
        "duty_hex": f"{val_pct_u8:02X}",
        "value_u16": f"{(val_u16 >> 8) & 0xFF:02X} {val_u16 & 0xFF:02X}",
        "value_hex_2": f"{(val_u16 >> 8) & 0xFF:02X} {val_u16 & 0xFF:02X}",
        "value_u16_le": f"{val_u16 & 0xFF:02X} {(val_u16 >> 8) & 0xFF:02X}",
        "value_mv_u16": f"{(val_mv_u16 >> 8) & 0xFF:02X} {val_mv_u16 & 0xFF:02X}",
        "value_rpm_u16": f"{(val_rpm_u16 >> 8) & 0xFF:02X} {val_rpm_u16 & 0xFF:02X}",
        "cylinder_hex": f"{cyl_num:02X}",
        "cylinder_mask_u8": f"{cyl_mask_u8:02X}",
        "state_hex": f"{state_u8:02X}",
    }

    try:
        rendered = tmpl.format(**substitutions).strip().upper()
    except KeyError as exc:
        raise ValueError(f"Unknown placeholder {exc} in control_cmd_template {template!r}") from exc

    if "{" in rendered or "}" in rendered:
        raise ValueError(f"Unexpanded placeholder remained in formatted command: {rendered!r}")

    compact = _compact(rendered)
    if len(compact) < 4 or len(compact) % 2 != 0:
        raise ValueError(f"Formatted command must be even-length hex bytes: {rendered!r}")
    parts = [compact[i : i + 2] for i in range(0, len(compact), 2)]
    if not all(_HEX_BYTE_RE.match(p) for p in parts):
        raise ValueError(f"Formatted command contains non-hex tokens: {rendered!r}")
    if compact.startswith(("AT", "ST")):
        raise ValueError(f"Formatted command must not be AT/ST: {rendered!r}")
    for svc in EXCLUDED_ACTUATOR_SERVICES:
        if compact.startswith(svc):
            raise ValueError(f"Formatted command references excluded service '{svc}': {rendered!r}")
    if not compact.startswith(("2F", "30", "31")):
        raise ValueError(
            f"Formatted actuator command must start with service 2F, 30, or 31: {rendered!r}"
        )
    return " ".join(parts)


def _extract_uds_2f_did(actuator: dict[str, Any]) -> str | None:
    """Extract 'XX YY' DID from UDS 2F command in control_cmd_template or release_cmd."""
    for field in ("control_cmd_template", "release_cmd"):
        raw = actuator.get(field)
        if not raw:
            continue
        cleaned = re.sub(r"\{[a-zA-Z0-9_]+\}", "00", str(raw))
        compact = _compact(cleaned)
        if compact.startswith("2F") and len(compact) >= 6:
            did_hi = compact[2:4]
            did_lo = compact[4:6]
            if _HEX_BYTE_RE.match(did_hi) and _HEX_BYTE_RE.match(did_lo):
                return f"{did_hi} {did_lo}"
    return None


def _parse_atrv_voltage(lines: list[str]) -> float | None:
    joined = " ".join(lines).upper().replace("V", "").strip()
    m = re.search(r"(\d+(?:\.\d+)?)", joined)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _is_positive_response(lines: list[str], expected_sid: int) -> tuple[bool, str | None, str]:
    """Check ISO-TP parsed response for positive SID byte or NRC."""
    parsed = parse_isotp(lines)
    if not parsed:
        raw = " ".join(ln.strip() for ln in lines).strip()
        if "OK" in raw.upper():
            return True, None, raw
        return False, "NO DATA", raw
    _ecu, payload = next(iter(parsed.items()))
    raw_hex = payload.hex(" ").upper()
    if payload and payload[0] == expected_sid:
        return True, None, raw_hex
    if payload and payload[0] == 0x7F and len(payload) >= 3:
        return False, f"NRC 0x{payload[2]:02X} (svc 0x{payload[1]:02X})", raw_hex
    return False, f"Unexpected response {raw_hex}", raw_hex


class _AbortTest(Exception):
    """Internal exception raised by ActuatorGuard when a pre-flight or watchdog check aborts."""

    def __init__(self, reason: str, status: str = "aborted") -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


class ActuatorGuard:
    """Defense-in-depth safety guard and execution lifecycle manager for v0.3 active tests."""

    def __init__(
        self,
        client: OBDClient,
        store: DiagnosticStore,
        *,
        baseline_s: float = 1.0,
        recovery_s: float = 1.0,
        poll_interval_s: float = 0.25,
        tp_interval_s: float = 1.5,
    ) -> None:
        self.client = client
        self.store = store
        self.baseline_s = float(baseline_s)
        self.recovery_s = float(recovery_s)
        self.poll_interval_s = float(poll_interval_s)
        self.tp_interval_s = float(tp_interval_s)
        self._last_run_mono: dict[str, float] = {}
        self._pulse_counts: dict[tuple[str, str], int] = {}

    def _read_pid_numeric(self, pid_name: str, timeout: float = 1.5) -> tuple[Any, float | None]:
        spec = resolve_pid(pid_name)
        if spec is None:
            return None, None
        lines = self.client._send(f"01{spec.pid:02X}", timeout=timeout)
        parsed = parse_isotp(lines)
        for _ecu, payload in parsed.items():
            decoded = decode_pid_payload(payload, mode=0x01)
            if decoded is not None:
                val = decoded[1]
                return val, _extract_numeric_value(spec.name, val)
        return None, None

    def _read_voltage(self) -> float | None:
        _raw, v = self._read_pid_numeric("MODULE_VOLTAGE", timeout=1.5)
        if v is not None:
            return v
        try:
            lines = self.client._send("ATRV", timeout=1.5)
            return _parse_atrv_voltage(lines)
        except Exception:
            return None

    def _read_atrv_only(self) -> float | None:
        try:
            return _parse_atrv_voltage(self.client._send("ATRV", timeout=1.5))
        except Exception:
            return None

    def _ensure_identity_loaded(self) -> None:
        if not self.client.cached_vin and not self.client.cached_cal_ids:
            try:
                self.client.read_identity()
            except Exception as exc:
                log.warning("Could not read Mode 09 identity pre-flight: %s", exc)

    def _check_tcp_local(self) -> None:
        if self.client.transport_name == "tcp":
            transport = self.client._transport
            host = getattr(transport, "host", None)
            if host is not None:
                ok = is_loopback_host(host)
                display = host
            else:
                target = transport.target if transport else None
                ok = is_loopback_tcp_target(target)
                display = target
            if not ok:
                raise _AbortTest(
                    f"Safety block: bidirectional actuation is refused over non-loopback TCP target {display!r}."
                )

    def _check_cal_id_match(
        self,
        actuator: dict[str, Any],
        ecu_cfg: dict[str, Any],
        *,
        require_verified_cals: bool,
    ) -> str | None:
        """Validate mandatory per-ECU cal_id pinning via cached_cal_ids_by_rx."""
        rx_header = str(ecu_cfg.get("rx_header") or "").strip().upper()
        per_ecu_cal = self.client.cached_cal_ids_by_rx.get(rx_header) if rx_header else None
        all_cals = {c.strip().upper() for c in self.client.cached_cal_ids if c and c.strip()}
        active_cal = per_ecu_cal or (next(iter(self.client.cached_cal_ids), None))

        verified_cals = [
            str(c).strip().upper()
            for c in (actuator.get("verified_cal_ids") or [])
            if str(c).strip()
        ]
        if require_verified_cals:
            if not verified_cals:
                raise _AbortTest(
                    f"Safety block: verified actuator {actuator.get('id')!r} is missing mandatory verified_cal_ids."
                )
            if not per_ecu_cal:
                raise _AbortTest(
                    f"Safety block: could not verify target ECU {rx_header!r} cal_id (per-ECU cal_id match is mandatory)."
                )
            if per_ecu_cal.upper() not in verified_cals:
                raise _AbortTest(
                    f"Safety block: ECU {rx_header} cal_id {per_ecu_cal!r} is not in actuator verified_cal_ids {verified_cals}."
                )
            return per_ecu_cal

        if verified_cals:
            if per_ecu_cal and per_ecu_cal.upper() not in verified_cals:
                raise _AbortTest(
                    f"Safety block: ECU {rx_header} cal_id {per_ecu_cal!r} is not in actuator verified_cal_ids {verified_cals}."
                )
            if not per_ecu_cal and not (all_cals & set(verified_cals)):
                raise _AbortTest(
                    f"Safety block: connected cal_id(s) {sorted(all_cals)} do not match actuator verified_cal_ids {verified_cals}."
                )
        return active_cal

    def _check_prndl_park_or_neutral(self, prof: dict[str, Any]) -> str | None:
        for ep in prof.get("enhanced_pids") or []:
            ep_id = str(ep.get("id") or "").strip().lower()
            if ep_id in _GEAR_PID_IDS and ep.get("status") == "verified":
                res = self.client.read_enhanced_pids(
                    pid_ids=[ep["id"]],
                    include_experimental=False,
                    profile_id=prof["id"],
                )
                reading = (res.get("readings") or {}).get(ep["id"])
                if not reading or not reading.get("ok"):
                    raise _AbortTest(
                        f"Safety block: could not read verified gear-position PID {ep['id']!r}; cannot confirm Park/Neutral."
                    )
                val_str = str(reading.get("value", "")).strip().lower()
                if val_str not in _PARK_NEUTRAL_TOKENS:
                    raise _AbortTest(
                        f"Safety block: transmission must be in Park or Neutral (gear PID {ep['id']!r} reported {reading.get('value')!r})."
                    )
                return str(reading.get("value"))
        return None

    def _resolve_required_sensor(
        self,
        sensor_name: str,
        prof: dict[str, Any] | None = None,
    ) -> tuple[str, Any, float | None]:
        name_u = sensor_name.strip().upper()
        candidates = list(_LOGICAL_SENSOR_ALIASES.get(name_u, (name_u,)))
        for cand in candidates:
            if cand == "MODULE_VOLTAGE":
                v = self._read_voltage()
                if v is not None:
                    return cand, v, v
                continue
            raw, num = self._read_pid_numeric(cand)
            if num is not None:
                return cand, raw, num

        # Check verified enhanced_pids on matched profile for non-Mode-01 IDs
        if prof is not None:
            for ep in prof.get("enhanced_pids") or []:
                if str(ep.get("id") or "").strip().upper() == name_u and ep.get("status") == "verified":
                    res = self.client.read_enhanced_pids(
                        pid_ids=[ep["id"]],
                        include_experimental=False,
                        profile_id=prof["id"],
                    )
                    reading = (res.get("readings") or {}).get(ep["id"])
                    if reading and reading.get("ok"):
                        val = reading.get("value")
                        num = float(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None
                        if num is not None:
                            return ep["id"], val, num
        return name_u, None, None

    def _build_pre_flight(
        self,
        actuator: dict[str, Any],
        prof: dict[str, Any],
        *,
        enforce_prndl: bool = True,
    ) -> dict[str, Any]:
        engine_state = str(actuator["engine_state"])
        min_coolant_c = float(
            actuator.get("min_coolant_c")
            if actuator.get("min_coolant_c") is not None
            else (_DEFAULT_MIN_WARM_COOLANT_C if engine_state == "running_warm_idle" else -40.0)
        )
        max_coolant_c = float(
            actuator.get("max_coolant_c")
            if actuator.get("max_coolant_c") is not None
            else _DEFAULT_MAX_COOLANT_C
        )
        min_voltage_v = float(
            actuator.get("min_voltage_v")
            if actuator.get("min_voltage_v") is not None
            else _DEFAULT_MIN_VOLTAGE_V
        )
        max_voltage_v = (
            float(actuator["max_voltage_v"])
            if actuator.get("max_voltage_v") is not None
            else None
        )

        # Stationary check (fail-closed)
        _spd_raw, speed_kmh = self._read_pid_numeric("SPEED", timeout=2.0)
        if speed_kmh is None:
            raise _AbortTest("Safety block: could not read SPEED (010D); aborting fail-closed.")
        if speed_kmh > 0.0:
            raise _AbortTest(f"Safety block: vehicle is moving ({speed_kmh} km/h). Must be 0 km/h.")

        _rpm_raw, rpm = self._read_pid_numeric("RPM", timeout=2.0)
        _ect_raw, coolant_c = self._read_pid_numeric("COOLANT_TEMP", timeout=2.0)
        voltage_v = self._read_voltage()

        if rpm is None:
            raise _AbortTest("Safety block: could not read RPM (010C); aborting fail-closed.")
        if voltage_v is None:
            raise _AbortTest("Safety block: could not read MODULE_VOLTAGE (0142/ATRV); aborting fail-closed.")

        # Engine-state gate
        if engine_state in ("koeo_only", "koeo_crank"):
            if rpm > 0.0:
                raise _AbortTest(
                    f"Safety block: actuator requires {engine_state} (pre-flight RPM == 0), live RPM is {rpm}."
                )
        elif engine_state == "running_idle":
            if not (_DEFAULT_IDLE_MIN_RPM <= rpm <= _DEFAULT_IDLE_MAX_RPM):
                raise _AbortTest(
                    f"Safety block: actuator requires running_idle ({_DEFAULT_IDLE_MIN_RPM:.0f}-{_DEFAULT_IDLE_MAX_RPM:.0f} RPM), live RPM is {rpm}."
                )
        elif engine_state == "running_warm_idle":
            if not (_DEFAULT_IDLE_MIN_RPM <= rpm <= _DEFAULT_IDLE_MAX_RPM):
                raise _AbortTest(
                    f"Safety block: actuator requires running_warm_idle ({_DEFAULT_IDLE_MIN_RPM:.0f}-{_DEFAULT_IDLE_MAX_RPM:.0f} RPM), live RPM is {rpm}."
                )
            if coolant_c is None:
                raise _AbortTest(
                    "Safety block: could not read COOLANT_TEMP (0105) for running_warm_idle gate."
                )
            if coolant_c < min_coolant_c:
                raise _AbortTest(
                    f"Safety block: coolant temp {coolant_c}°C is below min_coolant_c ({min_coolant_c}°C)."
                )

        # Thermal & pre-flight electrical bounds
        if coolant_c is not None:
            if coolant_c > max_coolant_c:
                raise _AbortTest(
                    f"Safety block: coolant temp {coolant_c}°C exceeds max_coolant_c ({max_coolant_c}°C)."
                )
            if actuator.get("min_coolant_c") is not None and coolant_c < min_coolant_c:
                raise _AbortTest(
                    f"Safety block: coolant temp {coolant_c}°C is below min_coolant_c ({min_coolant_c}°C)."
                )
        if voltage_v < min_voltage_v:
            raise _AbortTest(
                f"Safety block: battery/module voltage {voltage_v:.2f}V is below min_voltage_v ({min_voltage_v:.2f}V)."
            )
        if max_voltage_v is not None and voltage_v > max_voltage_v:
            raise _AbortTest(
                f"Safety block: battery/module voltage {voltage_v:.2f}V exceeds max_voltage_v ({max_voltage_v:.2f}V)."
            )

        pre_flight: dict[str, Any] = {
            "speed_kmh": speed_kmh,
            "rpm": rpm,
            "coolant_c": coolant_c,
            "module_voltage_v": round(voltage_v, 3),
        }

        if enforce_prndl and engine_state in ("running_idle", "running_warm_idle"):
            gear = self._check_prndl_park_or_neutral(prof)
            if gear is not None:
                pre_flight["gear_position"] = gear

        req_readings: dict[str, Any] = {}
        for sensor in actuator.get("required_sensors") or []:
            resolved_name, raw_val, num_val = self._resolve_required_sensor(str(sensor), prof=prof)
            if num_val is None:
                raise _AbortTest(
                    f"Safety block: required sensor {sensor!r} returned no valid reading pre-flight."
                )
            req_readings[resolved_name] = raw_val
        if req_readings:
            pre_flight["required_sensors"] = req_readings

        return pre_flight

    def _sample_pids(
        self,
        pids: list[str],
        numeric_series: dict[str, list[float]],
        t0: float,
    ) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for p in pids:
            spec = resolve_pid(p)
            if spec is None:
                continue
            try:
                raw, num = self._read_pid_numeric(spec.name, timeout=1.0)
            except Exception:
                continue
            if raw is not None:
                values[spec.name] = raw
                if num is not None:
                    numeric_series.setdefault(spec.name, []).append(num)
        return {"t": round(time.monotonic() - t0, 3), "values": values}

    def _check_watchdog(
        self,
        actuator: dict[str, Any],
        *,
        secondary_bus: bool = False,
        hard_max_voltage_v: float | None = None,
    ) -> dict[str, Any]:
        """Run live mid-test watchdog checks; raises _AbortTest immediately on violation."""
        engine_state = str(actuator["engine_state"])
        bounds = actuator.get("safety_bounds") or {}
        default_min_v = _DEFAULT_CRANK_MIN_VOLTAGE_V if engine_state == "koeo_crank" else _DEFAULT_MIN_VOLTAGE_V
        min_v = float(bounds["min_voltage_v"]) if bounds.get("min_voltage_v") is not None else default_min_v
        max_v = bounds.get("max_voltage_v")
        if max_v is None:
            max_v = hard_max_voltage_v
        elif hard_max_voltage_v is not None:
            max_v = min(float(max_v), float(hard_max_voltage_v))

        if secondary_bus:
            # Never toggle ATSP0 mid-session on ms_can/sw_can; ATRV voltage-only watchdog.
            voltage_v = self._read_atrv_only()
            if voltage_v is not None:
                if voltage_v < min_v:
                    raise _AbortTest(f"Mid-test watchdog abort (secondary bus): voltage sag {voltage_v:.2f}V < {min_v:.2f}V.")
                if max_v is not None and voltage_v > float(max_v):
                    raise _AbortTest(f"Mid-test watchdog abort (secondary bus): overvoltage {voltage_v:.2f}V > {float(max_v):.2f}V.")
            return {"MODULE_VOLTAGE": voltage_v}

        _spd_raw, speed_kmh = self._read_pid_numeric("SPEED", timeout=1.0)
        if speed_kmh is None:
            raise _AbortTest("Mid-test watchdog abort: SPEED (010D) became unreadable.")
        if speed_kmh > 0.0:
            raise _AbortTest(f"Mid-test watchdog abort: vehicle started moving ({speed_kmh} km/h).")

        _rpm_raw, rpm = self._read_pid_numeric("RPM", timeout=1.0)
        if rpm is None:
            raise _AbortTest("Mid-test watchdog abort: RPM (010C) became unreadable.")
        if engine_state == "koeo_only" and rpm > 0.0:
            raise _AbortTest(f"Mid-test watchdog abort: engine started during koeo_only test ({rpm} RPM).")
        if engine_state == "koeo_crank":
            max_crank = float(bounds.get("max_rpm", _DEFAULT_CRANK_MAX_RPM))
            if rpm < 0.0 or rpm > max_crank:
                raise _AbortTest(f"Mid-test watchdog abort: crank RPM {rpm} outside safe bounds [0, {max_crank}].")
        if engine_state in ("running_idle", "running_warm_idle"):
            min_rpm = float(bounds.get("min_rpm", _DEFAULT_RUNNING_WATCHDOG_MIN_RPM))
            max_rpm = float(bounds.get("max_rpm", _DEFAULT_RUNNING_WATCHDOG_MAX_RPM))
            if rpm < min_rpm or rpm > max_rpm:
                raise _AbortTest(f"Mid-test watchdog abort: RPM {rpm} outside safe bounds [{min_rpm}, {max_rpm}].")

        voltage_v = self._read_voltage()
        if voltage_v is not None:
            if voltage_v < min_v:
                raise _AbortTest(f"Mid-test watchdog abort: voltage sag {voltage_v:.2f}V < {min_v:.2f}V.")
            if max_v is not None and voltage_v > float(max_v):
                raise _AbortTest(f"Mid-test watchdog abort: overvoltage {voltage_v:.2f}V > {float(max_v):.2f}V.")

        evap_kpa = None
        if bounds.get("min_evap_vapor_kpa") is not None:
            _evap_raw, evap_pa = self._read_pid_numeric("EVAP_VAPOR_PRESSURE", timeout=1.0)
            if evap_pa is not None:
                evap_kpa = evap_pa / 1000.0
                if evap_kpa < float(bounds["min_evap_vapor_kpa"]):
                    raise _AbortTest(
                        f"Mid-test watchdog abort: EVAP vapor pressure {evap_kpa:.2f} kPa < {float(bounds['min_evap_vapor_kpa']):.2f} kPa."
                    )

        return {
            "SPEED": speed_kmh,
            "RPM": rpm,
            "MODULE_VOLTAGE": voltage_v,
            **({"EVAP_VAPOR_PRESSURE_KPA": round(evap_kpa, 3)} if evap_kpa is not None else {}),
        }

    def _enter_ecu_header(
        self,
        ecu_cfg: dict[str, Any],
    ) -> tuple[bool, bool]:
        bus_mode = ecu_cfg.get("protocol") if ecu_cfg.get("protocol") in ("ms_can", "sw_can") else None
        bus_switched = False
        rx_filter_set = False
        if bus_mode:
            stp_cmd = "STP 53" if bus_mode == "ms_can" else "STP 61"
            resp = self.client._send(stp_cmd, timeout=1.5)
            bus_switched = True
            if "OK" not in " ".join(resp).upper():
                raise TransportError(f"Failed switching to {bus_mode.upper()} via {stp_cmd!r}: {resp}")
        tx = str(ecu_cfg["tx_header"]).strip().upper()
        if len(tx) == 8:
            self.client._send(f"ATCP {tx[:2]}", timeout=1.5)
            self.client._send(f"ATSH {tx[2:]}", timeout=1.5)
        else:
            self.client._send(f"ATSH {tx}", timeout=1.5)
        if ecu_cfg.get("requires_rx_filter") and ecu_cfg.get("rx_header"):
            self.client._send(f"ATCRA {str(ecu_cfg['rx_header']).strip().upper()}", timeout=1.5)
            rx_filter_set = True
        return bus_switched, rx_filter_set

    def _restore_ecu_header(
        self,
        broadcast: str,
        bus_switched: bool,
        rx_filter_set: bool,
    ) -> str:
        errors: list[str] = []
        if rx_filter_set:
            try:
                self.client._send("ATCRA", timeout=1.5)
            except Exception as exc:
                errors.append(f"ATCRA: {exc}")
        if bus_switched:
            try:
                self.client._send("ATSP0", timeout=1.5)
            except Exception as exc:
                errors.append(f"ATSP0: {exc}")
        try:
            bcast = broadcast.strip().upper()
            if len(bcast) == 8:
                self.client._send(f"ATCP {bcast[:2]}", timeout=1.5)
                self.client._send(f"ATSH {bcast[2:]}", timeout=1.5)
            else:
                self.client._send(f"ATSH {bcast}", timeout=1.5)
        except Exception as exc:
            errors.append(f"ATSH {broadcast}: {exc}")
        return "ok" if not errors else f"error: {'; '.join(errors)}"

    def _abort_payload(
        self,
        *,
        actuator_id: str,
        profile_id: str | None,
        kind: str,
        mode: str,
        ecu: str | None,
        dry_run: bool,
        watch_stopped: bool,
        requested_params: dict[str, Any],
        applied_params: dict[str, Any],
        pre_flight: dict[str, Any],
        cal_id: str | None,
        reason: str,
        status: str = "aborted",
        release_status: dict[str, Any] | None = None,
        trace_session_id: int | None = None,
        notes: list[str] | None = None,
    ) -> dict[str, Any]:
        rel = release_status or {"release_cmd": "not_sent", "default_session_cmd": "not_sent"}
        audit_id = self.store.save_actuator_audit(
            actuator_id=actuator_id,
            kind=kind,
            mode=mode,
            ecu=ecu,
            outcome=status,
            vin=self.client.cached_vin,
            cal_id=cal_id,
            profile_id=profile_id,
            requested_params=requested_params,
            applied_params=applied_params,
            pre_flight=pre_flight,
            abort_reason=reason,
            release_status=rel,
            telemetry_delta={},
            trace_session_id=trace_session_id,
        )
        return {
            "status": status,
            "actuator_id": actuator_id,
            "profile_id": profile_id,
            "cal_id": cal_id,
            "dry_run": dry_run,
            "watch_stopped": watch_stopped,
            "applied_params": applied_params,
            "pre_flight": pre_flight,
            "health_metrics": {},
            "trace_session_id": trace_session_id,
            "audit_id": audit_id,
            "release_status": rel,
            "abort_reason": reason,
            "notes": notes or [reason],
        }

    def run_actuator(
        self,
        *,
        actuator_id: str,
        tool_name: str,
        confirm: bool = False,
        dry_run: bool = False,
        value: float | None = None,
        raw_key: str | None = None,
        cylinder: int | None = None,
        state: int | None = None,
        duration_s: float = 5.0,
        recovery_s: float | None = None,
        extra_monitor_pids: list[str] | None = None,
        extra_required_sensors: list[str] | None = None,
        hard_min_value: float | None = None,
        hard_max_value: float | None = None,
        hard_max_duration_s: float | None = None,
        hard_max_voltage_v: float | None = None,
        enforce_koeo_only: bool = False,
        enforce_hydro_lock: bool = False,
        enforce_tool_match: bool = False,
        exempt_cooldown: bool = False,
        allow_planned_stage3: bool = False,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a single guarded io_control or routine_control actuator test."""
        requested_params: dict[str, Any] = {
            "duration_s": duration_s,
            "value": value,
            "raw_key": raw_key,
            "cylinder": cylinder,
            "state": state,
            "confirm": confirm,
            "dry_run": dry_run,
        }
        applied_params: dict[str, Any] = {}
        pre_flight: dict[str, Any] = {}
        cal_id: str | None = None
        ecu_key: str | None = None
        resolved_profile_id: str | None = profile_id
        kind = "io_control"
        audit_mode = "dry_run" if dry_run else ("verify_3" if allow_planned_stage3 else "execute")
        watch_stopped = False

        try:
            self.client.ensure_connected()
            self._check_tcp_local()

            # Dual-path host opt-in & explicit confirmation (never required for dry_run=True)
            if not dry_run:
                if confirm is not True:
                    raise _AbortTest(
                        "Safety block: explicit confirm=True is required to execute a live actuator test (use dry_run=True to inspect commands first)."
                    )
                if not is_bidirectional_enabled():
                    raise _AbortTest(
                        "Host opt-in gate: bidirectional actuation is disabled. Run "
                        "'uv run obd2-bidirectional enable --for 30m' (or set OBD2_ALLOW_BIDIRECTIONAL=1) "
                        "to enable live tests, or retry with dry_run=True."
                    )

            self._ensure_identity_loaded()
            prof = (
                self.client.profiles.get_profile(profile_id)
                if profile_id
                else self.client.get_matched_profile()
            )
            if prof is None:
                raise _AbortTest("Safety block: no matched vehicle profile available for bidirectional testing.")
            resolved_profile_id = prof["id"]

            actuator = next(
                (a for a in (prof.get("actuators") or []) if a.get("id") == actuator_id),
                None,
            )
            if actuator is None:
                raise _AbortTest(
                    f"Actuator {actuator_id!r} is not defined in profile {resolved_profile_id!r}."
                )
            kind = str(actuator.get("kind") or "io_control")
            ecu_key = str(actuator.get("ecu") or "")

            # Domain isolation for generic tools
            if enforce_tool_match and str(actuator.get("tool") or "") != tool_name:
                raise _AbortTest(
                    f"Safety block: actuator {actuator_id!r} does not declare tool={tool_name!r} (got {actuator.get('tool')!r})."
                )

            effective_actuator = dict(actuator)
            if extra_required_sensors:
                merged_req = list(actuator.get("required_sensors") or [])
                for s in extra_required_sensors:
                    if s not in merged_req:
                        merged_req.append(s)
                effective_actuator["required_sensors"] = merged_req

            try:
                validate_actuator_static(effective_actuator, ecus=prof.get("ecus") or None)
            except ValueError as exc:
                raise _AbortTest(f"Static safety validation failed: {exc}") from exc

            if enforce_koeo_only and effective_actuator.get("engine_state") != "koeo_only":
                raise _AbortTest(
                    f"Safety block: {tool_name} strictly requires engine_state='koeo_only'."
                )

            # Validate ECU config
            ecu_cfg = (prof.get("ecus") or {}).get(ecu_key)
            if not ecu_cfg or not ecu_cfg.get("tx_header"):
                raise _AbortTest(f"Safety block: ECU {ecu_key!r} is missing tx_header in profile.")

            protocol = str(ecu_cfg.get("protocol") or "").lower()
            secondary_bus = protocol in ("ms_can", "sw_can")
            if secondary_bus and effective_actuator.get("engine_state") not in ("koeo_only", "any_stationary"):
                raise _AbortTest(
                    f"Safety block: secondary-bus ({protocol}) actuators only permit engine_state 'koeo_only' or 'any_stationary'."
                )

            if (
                protocol == "ssm_can"
                and kind == "io_control"
                and effective_actuator.get("engine_state") != "koeo_only"
            ):
                raise _AbortTest(
                    "Safety block: RAM-write protocol 'ssm_can' lacks TesterPresent hardware auto-revert and is excluded from running-engine io_control tests."
                )

            # Status gate & mandatory per-ECU cal_id pinning
            act_status = str(effective_actuator.get("status") or "planned")
            if allow_planned_stage3:
                if act_status != "planned":
                    raise _AbortTest(
                        f"Stage 3 verification accepts only status='planned' actuators, got {act_status!r}."
                    )
                cal_id = self._check_cal_id_match(effective_actuator, ecu_cfg, require_verified_cals=False)
                if not dry_run and not self.store.has_recent_dry_run(
                    resolved_profile_id,
                    actuator_id,
                    cal_id=cal_id,
                    max_age_s=1800.0,
                ):
                    raise _AbortTest(
                        f"Stage 3 safety gate: run obd_verify_actuator_candidate(actuator_id={actuator_id!r}, dry_run=True) first for this cal_id (within 30 min)."
                    )
            else:
                if act_status != "verified":
                    raise _AbortTest(
                        f"Safety block: actuator {actuator_id!r} has status={act_status!r} (only 'verified' actuators are enabled)."
                    )
                cal_id = self._check_cal_id_match(effective_actuator, ecu_cfg, require_verified_cals=True)

            # Stop active rolling watch before bus interaction
            if self.client.watch_status().get("watching"):
                self.client.stop_watch()
                watch_stopped = True

            # Pre-flight interlocks
            pre_flight = self._build_pre_flight(effective_actuator, prof)

            # Clamp active-window duration
            max_dur = min(float(effective_actuator.get("max_duration_s", 10.0)), _HARD_MAX_DURATION_S)
            if hard_max_duration_s is not None:
                max_dur = min(max_dur, float(hard_max_duration_s))
            if allow_planned_stage3:
                max_dur = min(max_dur, _STAGE3_MAX_DURATION_S)
            clamped_dur = max(1.0, min(max_dur, float(duration_s)))
            applied_params["duration_s"] = round(clamped_dur, 2)

            # Clamp numeric value
            clamped_val: float | None = None
            if value is not None:
                lo = effective_actuator.get("min_value")
                hi = effective_actuator.get("max_value")
                v = float(value)
                if lo is not None:
                    v = max(float(lo), v)
                if hi is not None:
                    v = min(float(hi), v)
                if hard_min_value is not None:
                    v = max(float(hard_min_value), v)
                if hard_max_value is not None:
                    v = min(float(hard_max_value), v)
                clamped_val = round(v, 3)
                applied_params["value"] = clamped_val
            if raw_key is not None:
                applied_params["raw_key"] = raw_key
            if cylinder is not None:
                applied_params["cylinder"] = int(cylinder)
            if state is not None:
                applied_params["state"] = int(state)

            # Per-actuator cooldown
            cooldown_s = float(effective_actuator.get("cooldown_s", 0.0) or 0.0)
            if not dry_run and not exempt_cooldown and cooldown_s > 0.0:
                last_t = self._last_run_mono.get(actuator_id)
                if last_t is not None and (time.monotonic() - last_t) < cooldown_s:
                    rem = round(cooldown_s - (time.monotonic() - last_t), 1)
                    raise _AbortTest(
                        f"Safety block: actuator {actuator_id!r} is in cooldown ({rem}s remaining of {cooldown_s:.0f}s)."
                    )

            # Hydro-lock lockout (KOEO injector pulse)
            bounds = effective_actuator.get("safety_bounds") or {}
            if not dry_run and (enforce_hydro_lock or bounds.get("max_pulses_per_session") is not None):
                max_pulses = int(bounds.get("max_pulses_per_session", 1))
                cyl_key = str(cylinder or 0)
                mem_key = (actuator_id, cyl_key)
                recent_mem = self._pulse_counts.get(mem_key, 0)
                window_s = max(cooldown_s, 300.0)
                recent_db = self.store.count_recent_actuator_ok(
                    actuator_id,
                    window_s=window_s,
                    vin=self.client.cached_vin,
                )
                if recent_mem >= max_pulses or recent_db >= max_pulses:
                    raise _AbortTest(
                        f"Safety block (hydro-lock lockout): cylinder {cyl_key} already reached max_pulses_per_session={max_pulses} within {window_s:.0f}s."
                    )

            # Build command plan
            ext_session_cmd = str(
                effective_actuator.get("session_cmd")
                or ecu_cfg.get("extended_session_cmd")
                or ("10 03" if protocol in ("uds_can", "uds_29bit") else "10 92")
            ).strip()
            default_session_cmd = str(
                ecu_cfg.get("default_session_cmd")
                or ("10 01" if protocol in ("uds_can", "uds_29bit") else "10 81")
            ).strip()
            tp_cmd = str(
                ecu_cfg.get("tester_present_cmd")
                or ("3E 00" if protocol in ("uds_can", "uds_29bit") else "3E")
            ).strip()

            tmpl = str(effective_actuator.get("control_cmd_template") or "").strip()
            if not tmpl or tmpl.upper() == "TBD":
                raise _AbortTest(f"Actuator {actuator_id!r} lacks an explicit control_cmd_template.")
            control_cmd = format_control_cmd(
                tmpl,
                value=clamped_val,
                raw_key=raw_key,
                cylinder=cylinder,
                state=state,
                value_encoding=effective_actuator.get("value_encoding"),
                value_map=effective_actuator.get("value_map"),
            )

            release_cmd = str(effective_actuator.get("release_cmd") or "").strip()
            routine_status_cmd = str(effective_actuator.get("routine_status_cmd") or "").strip()
            routine_stop_cmd = str(effective_actuator.get("routine_stop_cmd") or "").strip()
            if kind == "io_control":
                if not release_cmd or release_cmd.upper() == "TBD":
                    raise _AbortTest(f"Actuator {actuator_id!r} (io_control) lacks an explicit release_cmd.")
            else:
                if not routine_stop_cmd or routine_stop_cmd.upper() == "TBD":
                    raise _AbortTest(f"Actuator {actuator_id!r} (routine_control) lacks an explicit routine_stop_cmd.")

            broadcast = str(
                (prof.get("quirks") or {}).get("broadcast_header")
                or ("18DB33F1" if len(str(ecu_cfg["tx_header"])) == 8 else "7DF")
            ).strip().upper()

            command_plan = {
                "tx_header": ecu_cfg["tx_header"],
                "rx_header": ecu_cfg.get("rx_header"),
                "broadcast_header": broadcast,
                "extended_session_cmd": ext_session_cmd,
                "control_cmd": control_cmd,
                "tester_present_cmd": tp_cmd,
                **(
                    {"release_cmd": release_cmd}
                    if kind == "io_control"
                    else {
                        "routine_status_cmd": routine_status_cmd or None,
                        "routine_stop_cmd": routine_stop_cmd,
                    }
                ),
                "default_session_cmd": default_session_cmd,
            }

            if dry_run:
                audit_id = self.store.save_actuator_audit(
                    actuator_id=actuator_id,
                    kind=kind,
                    mode="dry_run",
                    ecu=ecu_key,
                    outcome="dry_run",
                    vin=self.client.cached_vin,
                    cal_id=cal_id,
                    profile_id=resolved_profile_id,
                    requested_params=requested_params,
                    applied_params=applied_params,
                    pre_flight=pre_flight,
                    abort_reason=None,
                    release_status={"dry_run": True},
                    telemetry_delta={},
                    trace_session_id=None,
                )
                return {
                    "status": "dry_run",
                    "actuator_id": actuator_id,
                    "profile_id": resolved_profile_id,
                    "cal_id": cal_id,
                    "dry_run": True,
                    "watch_stopped": watch_stopped,
                    "applied_params": applied_params,
                    "pre_flight": pre_flight,
                    "command_plan": command_plan,
                    "health_metrics": {},
                    "trace_session_id": None,
                    "audit_id": audit_id,
                    "release_status": {"dry_run": True},
                    "notes": ["Dry run passed all safety interlocks; no control frames transmitted."],
                }
        except _AbortTest as abort:
            return self._abort_payload(
                actuator_id=actuator_id,
                profile_id=resolved_profile_id,
                kind=kind,
                mode=audit_mode,
                ecu=ecu_key,
                dry_run=dry_run,
                watch_stopped=watch_stopped,
                requested_params=requested_params,
                applied_params=applied_params,
                pre_flight=pre_flight,
                cal_id=cal_id,
                reason=abort.reason,
                status=abort.status,
            )

        # ---- Live Execution Phase ----
        monitor_pids: list[str] = []
        for p in (*(effective_actuator.get("monitor_pids") or []), *(extra_monitor_pids or []), "RPM", "MODULE_VOLTAGE"):
            pu = str(p).strip().upper()
            if pu and pu not in monitor_pids and resolve_pid(pu) is not None:
                monitor_pids.append(pu)

        all_samples: list[dict[str, Any]] = []
        baseline_series: dict[str, list[float]] = {}
        active_series: dict[str, list[float]] = {}
        recovery_series: dict[str, list[float]] = {}
        numeric_series: dict[str, list[float]] = {}
        t0 = time.monotonic()

        # 1) Pre-test baseline snapshot
        baseline_end = time.monotonic() + max(0.0, self.baseline_s)
        while True:
            sample = self._sample_pids(monitor_pids, numeric_series, t0)
            if sample["values"]:
                sample["phase"] = "before"
                all_samples.append(sample)
                for k, v in sample["values"].items():
                    num = _extract_numeric_value(k, v)
                    if num is not None:
                        baseline_series.setdefault(k, []).append(num)
            if time.monotonic() >= baseline_end:
                break
            time.sleep(min(self.poll_interval_s, max(0.0, baseline_end - time.monotonic())))

        bus_switched = False
        rx_filter_set = False
        session_entered = False
        control_started = False
        routine_completed = False
        outcome = "ok"
        abort_reason: str | None = None
        release_status: dict[str, Any] = {
            "release_cmd": "not_needed",
            "default_session_cmd": "not_needed",
        }
        routine_final_payload: str | None = None

        try:
            with self.client._io_lock:
                bus_switched, rx_filter_set = self._enter_ecu_header(ecu_cfg)
                sess_lines = self.client._send(ext_session_cmd, timeout=2.5)
            ok_sess, sess_err, _raw = _is_positive_response(sess_lines, 0x50)
            if not ok_sess:
                raise _AbortTest(
                    f"Failed to enter extended diagnostic session ({ext_session_cmd}): {sess_err}",
                    status="failed",
                )
            session_entered = True

            expected_sid = 0x71 if kind == "routine_control" else (
                0x6F if _compact(control_cmd).startswith("2F") else 0x70
            )
            with self.client._io_lock:
                ctrl_lines = self.client._send(control_cmd, timeout=2.5)
            ok_ctrl, ctrl_err, ctrl_raw = _is_positive_response(ctrl_lines, expected_sid)
            if not ok_ctrl:
                raise _AbortTest(
                    f"ECU rejected command ({control_cmd}): {ctrl_err}",
                    status="failed",
                )
            control_started = True
            routine_final_payload = ctrl_raw

            active_end = time.monotonic() + clamped_dur
            last_tp = time.monotonic()
            eff_tp_interval = min(self.tp_interval_s, 1.5)
            while True:
                now = time.monotonic()
                if (now - last_tp) >= eff_tp_interval:
                    with self.client._io_lock:
                        self.client._send(tp_cmd, timeout=1.5)
                    last_tp = time.monotonic()

                if kind == "routine_control" and routine_status_cmd and routine_status_cmd.upper() != "TBD":
                    with self.client._io_lock:
                        st_lines = self.client._send(routine_status_cmd, timeout=2.0)
                    ok_st, _st_err, st_raw = _is_positive_response(st_lines, 0x71)
                    if ok_st:
                        routine_final_payload = st_raw
                        compact_st = _compact(st_raw)
                        if len(compact_st) >= 10 and compact_st[8:10] == "01":
                            routine_completed = True
                            break

                self._check_watchdog(
                    effective_actuator,
                    secondary_bus=secondary_bus,
                    hard_max_voltage_v=hard_max_voltage_v,
                )

                if not secondary_bus:
                    sample = self._sample_pids(monitor_pids, numeric_series, t0)
                    if sample["values"]:
                        sample["phase"] = "during"
                        all_samples.append(sample)
                        for k, v in sample["values"].items():
                            num = _extract_numeric_value(k, v)
                            if num is not None:
                                active_series.setdefault(k, []).append(num)

                now = time.monotonic()
                if now >= active_end:
                    break
                time.sleep(min(self.poll_interval_s, max(0.0, active_end - now)))

        except _AbortTest as abort:
            outcome = abort.status
            abort_reason = abort.reason
        except Exception as exc:
            outcome = "failed"
            abort_reason = f"Unexpected error during active test: {exc}"
        finally:
            with self.client._io_lock:
                if control_started:
                    if kind == "routine_control":
                        if routine_completed:
                            release_status["release_cmd"] = "ok (completed)"
                        else:
                            try:
                                r_lines = self.client._send(routine_stop_cmd, timeout=2.0)
                                ok_r, r_err, _ = _is_positive_response(r_lines, 0x71)
                                release_status["release_cmd"] = "ok" if ok_r else f"error: {r_err}"
                            except Exception as exc:
                                release_status["release_cmd"] = f"error: {exc}"
                    else:
                        try:
                            r_lines = self.client._send(release_cmd, timeout=2.0)
                            rel_sid = 0x6F if _compact(release_cmd).startswith("2F") else 0x70
                            ok_r, r_err, _ = _is_positive_response(r_lines, rel_sid)
                            release_status["release_cmd"] = "ok" if ok_r else f"error: {r_err}"
                        except Exception as exc:
                            release_status["release_cmd"] = f"error: {exc}"
                if session_entered:
                    try:
                        d_lines = self.client._send(default_session_cmd, timeout=2.0)
                        ok_d, d_err, _ = _is_positive_response(d_lines, 0x50)
                        release_status["default_session_cmd"] = "ok" if ok_d else f"error: {d_err}"
                    except Exception as exc:
                        release_status["default_session_cmd"] = f"error: {exc}"
                release_status["header_restore"] = self._restore_ecu_header(
                    broadcast, bus_switched, rx_filter_set
                )

        # Post-test recovery tail
        rec_dur = self.recovery_s if recovery_s is None else max(0.0, float(recovery_s))
        recovery_end = time.monotonic() + rec_dur
        while rec_dur > 0:
            sample = self._sample_pids(monitor_pids, numeric_series, t0)
            if sample["values"]:
                sample["phase"] = "after"
                all_samples.append(sample)
                for k, v in sample["values"].items():
                    num = _extract_numeric_value(k, v)
                    if num is not None:
                        recovery_series.setdefault(k, []).append(num)
            if time.monotonic() >= recovery_end:
                break
            time.sleep(min(self.poll_interval_s, max(0.0, recovery_end - time.monotonic())))

        if outcome == "ok":
            self._last_run_mono[actuator_id] = time.monotonic()
            if enforce_hydro_lock or bounds.get("max_pulses_per_session") is not None:
                cyl_key = str(cylinder or 0)
                mem_key = (actuator_id, cyl_key)
                self._pulse_counts[mem_key] = self._pulse_counts.get(mem_key, 0) + 1

        health_metrics: dict[str, Any] = {}
        for pid_name in monitor_pids:
            b_vals = baseline_series.get(pid_name) or []
            a_vals = active_series.get(pid_name) or []
            r_vals = recovery_series.get(pid_name) or []
            if b_vals or a_vals or r_vals:
                entry: dict[str, Any] = {}
                if b_vals:
                    entry["before_mean"] = round(statistics.fmean(b_vals), 3)
                if a_vals:
                    entry["during_mean"] = round(statistics.fmean(a_vals), 3)
                    entry["during_min"] = round(min(a_vals), 3)
                    entry["during_max"] = round(max(a_vals), 3)
                if r_vals:
                    entry["after_mean"] = round(statistics.fmean(r_vals), 3)
                if b_vals and a_vals:
                    entry["delta_during_vs_before"] = round(
                        statistics.fmean(a_vals) - statistics.fmean(b_vals), 3
                    )
                health_metrics[pid_name] = entry
        if kind == "routine_control" and routine_final_payload:
            health_metrics["routine_completed"] = routine_completed
            health_metrics["routine_raw_hex"] = routine_final_payload

        stats = {
            pid_name: _compute_stats(vals, is_o2_voltage=(resolve_pid(pid_name).is_o2_voltage if resolve_pid(pid_name) else False))
            for pid_name, vals in numeric_series.items()
        }
        trace_summary = {
            "kind": "bidirectional_trace",
            "actuator_id": actuator_id,
            "tool_name": tool_name,
            "duration_seconds": round(time.monotonic() - t0, 2),
            "sample_count": len(all_samples),
            "stats": stats,
        }
        trace_session_id = self.store.save_trace(
            summary=trace_summary,
            samples=all_samples,
            vin=self.client.cached_vin,
            transport=self.client.transport_name,
            label=f"Active test: {actuator_id}",
        )

        notes: list[str] = []
        if abort_reason:
            notes.append(abort_reason)

        audit_id = self.store.save_actuator_audit(
            actuator_id=actuator_id,
            kind=kind,
            mode=audit_mode,
            ecu=ecu_key,
            outcome=outcome,
            vin=self.client.cached_vin,
            cal_id=cal_id,
            profile_id=resolved_profile_id,
            requested_params=requested_params,
            applied_params=applied_params,
            pre_flight=pre_flight,
            abort_reason=abort_reason,
            release_status=release_status,
            telemetry_delta=health_metrics,
            trace_session_id=trace_session_id,
        )
        if allow_planned_stage3 and outcome == "ok":
            notes.append(
                f"Candidate verification receipt recorded. To promote out-of-band, run: "
                f"uv run obd2-promote-actuator {resolved_profile_id} {actuator_id} --audit-id {audit_id}"
            )

        return {
            "status": outcome,
            "actuator_id": actuator_id,
            "profile_id": resolved_profile_id,
            "cal_id": cal_id,
            "dry_run": False,
            "watch_stopped": watch_stopped,
            "applied_params": applied_params,
            "pre_flight": pre_flight,
            "health_metrics": health_metrics,
            "trace_session_id": trace_session_id,
            "audit_id": audit_id,
            "release_status": release_status,
            **({"abort_reason": abort_reason} if abort_reason else {}),
            "notes": notes,
        }

    # ---- Stage 1B: Non-Actuating KOEO UDS Readiness Probe ----
    def probe_bidirectional_readiness(
        self,
        ecu: str | None = None,
        profile_id: str | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Strictly KOEO, non-actuating UDS 2F <DID> 00 readiness probe (confirm=True only, no host opt-in)."""
        pre_flight: dict[str, Any] = {}
        resolved_profile_id = profile_id
        cal_id: str | None = None
        results: dict[str, Any] = {}
        skipped_ecus: dict[str, str] = {}
        watch_stopped = False

        try:
            if confirm is not True:
                raise _AbortTest(
                    "Safety block: explicit confirm=True is required to run obd_probe_bidirectional_readiness (KOEO non-actuating UDS 2F <DID> 00)."
                )
            self.client.ensure_connected()
            self._check_tcp_local()
            self._ensure_identity_loaded()
            prof = (
                self.client.profiles.get_profile(profile_id)
                if profile_id
                else self.client.get_matched_profile()
            )
            if prof is None:
                raise _AbortTest("No matched vehicle profile available for readiness probe.")
            resolved_profile_id = prof["id"]
            cal_id = next(iter(self.client.cached_cal_ids), None)

            if self.client.watch_status().get("watching"):
                self.client.stop_watch()
                watch_stopped = True

            pre_flight = self._build_pre_flight(
                {"engine_state": "koeo_only", "min_voltage_v": _DEFAULT_MIN_VOLTAGE_V},
                prof,
                enforce_prndl=False,
            )
        except _AbortTest as abort:
            return self._abort_payload(
                actuator_id="readiness_probe",
                profile_id=resolved_profile_id,
                kind="readiness_probe",
                mode="probe_1b",
                ecu=ecu,
                dry_run=False,
                watch_stopped=watch_stopped,
                requested_params={"ecu": ecu, "profile_id": profile_id, "confirm": confirm},
                applied_params={},
                pre_flight=pre_flight,
                cal_id=cal_id,
                reason=abort.reason,
                status="aborted",
            )

        prof_ecus = prof.get("ecus") or {}
        broadcast = str((prof.get("quirks") or {}).get("broadcast_header") or "7DF").strip().upper()
        release_status: dict[str, Any] = {}

        for ecu_key, ecu_cfg in prof_ecus.items():
            if ecu and ecu_key.lower() != ecu.strip().lower():
                continue
            protocol = str(ecu_cfg.get("protocol") or "").lower()
            if protocol not in ("uds_can", "uds_29bit"):
                skipped_ecus[ecu_key] = (
                    f"Protocol {protocol!r} is excluded from Stage 1B readiness probing "
                    "(only UDS '2F <DID> 00' is permitted; KWP2000 '30 <LID> 00' and SSM 'B8' are forbidden)."
                )
                continue
            ext_cmd = str(ecu_cfg.get("extended_session_cmd") or "").strip()
            def_cmd = str(ecu_cfg.get("default_session_cmd") or "").strip()
            if not ext_cmd or not def_cmd or not ecu_cfg.get("tx_header"):
                skipped_ecus[ecu_key] = "Missing tx_header, extended_session_cmd, or default_session_cmd."
                continue

            candidates: list[tuple[str, str]] = []
            for act in prof.get("actuators") or []:
                if str(act.get("ecu") or "").lower() != ecu_key.lower():
                    continue
                did = _extract_uds_2f_did(act)
                if did:
                    candidates.append((str(act["id"]), did))

            if not candidates:
                skipped_ecus[ecu_key] = "No curated UDS 2F actuator candidates defined for this ECU."
                continue

            ecu_probe_results: list[dict[str, Any]] = []
            bus_switched = False
            rx_filter_set = False
            session_entered = False
            ecu_bcast = "18DB33F1" if len(str(ecu_cfg["tx_header"])) == 8 else broadcast

            try:
                with self.client._io_lock:
                    bus_switched, rx_filter_set = self._enter_ecu_header(ecu_cfg)
                    sess_lines = self.client._send(ext_cmd, timeout=2.5)
                ok_sess, sess_err, _ = _is_positive_response(sess_lines, 0x50)
                if not ok_sess:
                    results[ecu_key] = {"error": f"Extended session rejected ({ext_cmd}): {sess_err}"}
                else:
                    session_entered = True
                    for act_id, did in candidates:
                        probe_cmd = f"2F {did} 00"
                        with self.client._io_lock:
                            raw_lines = self.client._send(probe_cmd, timeout=2.0)
                        parsed = parse_isotp(raw_lines)
                        if not parsed:
                            verdict = "inconclusive_precondition"
                            raw_hex = "NO DATA"
                        else:
                            _rx, payload = next(iter(parsed.items()))
                            raw_hex = payload.hex(" ").upper()
                            if payload and payload[0] == 0x6F:
                                verdict = "did_accepted_koeo"
                            elif payload and payload[0] == 0x7F and len(payload) >= 3:
                                nrc = payload[2]
                                if nrc == 0x31:
                                    verdict = "unsupported_did"
                                elif nrc == 0x11:
                                    verdict = "service_unsupported"
                                elif nrc == 0x33:
                                    verdict = "blocked_requires_security_access"
                                else:
                                    verdict = "inconclusive_precondition"
                            else:
                                verdict = "inconclusive_precondition"
                        ecu_probe_results.append({
                            "actuator_id": act_id,
                            "command": probe_cmd,
                            "classification": verdict,
                            "raw_hex": raw_hex,
                        })
                    results[ecu_key] = ecu_probe_results
            finally:
                with self.client._io_lock:
                    if session_entered:
                        try:
                            d_lines = self.client._send(def_cmd, timeout=2.0)
                            ok_d, d_err, _ = _is_positive_response(d_lines, 0x50)
                            release_status[f"{ecu_key}.default_session"] = "ok" if ok_d else f"error: {d_err}"
                        except Exception as exc:
                            release_status[f"{ecu_key}.default_session"] = f"error: {exc}"
                    release_status[f"{ecu_key}.header_restore"] = self._restore_ecu_header(
                        ecu_bcast, bus_switched, rx_filter_set
                    )

        audit_id = self.store.save_actuator_audit(
            actuator_id="readiness_probe",
            kind="readiness_probe",
            mode="probe_1b",
            ecu=ecu,
            outcome="ok",
            vin=self.client.cached_vin,
            cal_id=cal_id,
            profile_id=resolved_profile_id,
            requested_params={"ecu": ecu, "profile_id": profile_id, "confirm": confirm},
            applied_params={"probed_ecus": sorted(results.keys())},
            pre_flight=pre_flight,
            abort_reason=None,
            release_status=release_status,
            telemetry_delta={"probed_count": sum(len(v) for v in results.values() if isinstance(v, list))},
            trace_session_id=None,
        )
        return {
            "status": "ok",
            "profile_id": resolved_profile_id,
            "cal_id": cal_id,
            "watch_stopped": watch_stopped,
            "pre_flight": pre_flight,
            "results": results,
            "skipped_ecus": skipped_ecus,
            "release_status": release_status,
            "audit_id": audit_id,
            "notes": ["Stage 1B probe is strictly non-actuating and never promotes actuators to 'verified'."],
        }


class BidirectionalEngine:
    """High-level facade exposing Stage 1B, Stage 3, and Tier 1/2/3 active diagnostic tools."""

    def __init__(
        self,
        client: OBDClient,
        store: DiagnosticStore,
        *,
        baseline_s: float = 1.0,
        recovery_s: float = 1.0,
        poll_interval_s: float = 0.25,
        tp_interval_s: float = 1.5,
    ) -> None:
        self.client = client
        self.store = store
        self.guard = ActuatorGuard(
            client,
            store,
            baseline_s=baseline_s,
            recovery_s=recovery_s,
            poll_interval_s=poll_interval_s,
            tp_interval_s=tp_interval_s,
        )

    def _find_actuator(self, actuator_id: str) -> dict[str, Any] | None:
        prof = self.client.get_matched_profile()
        if prof is None:
            return None
        return next((a for a in (prof.get("actuators") or []) if a.get("id") == actuator_id), None)

    # ---- Stage 1B & Stage 3 ----
    def probe_bidirectional_readiness(
        self,
        ecu: str | None = None,
        profile_id: str | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        return self.guard.probe_bidirectional_readiness(ecu=ecu, profile_id=profile_id, confirm=confirm)

    def verify_actuator_candidate(
        self,
        actuator_id: str,
        value: float | None = None,
        duration_s: float = 2.0,
        dry_run: bool = True,
        confirm: bool = False,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id=actuator_id,
            tool_name="obd_verify_actuator_candidate",
            confirm=confirm,
            dry_run=dry_run,
            value=value,
            duration_s=duration_s,
            hard_max_duration_s=_STAGE3_MAX_DURATION_S,
            allow_planned_stage3=True,
            profile_id=profile_id,
        )

    # ---- Tier 1 Core Powertrain & Emissions ----
    def test_evap_purge(
        self,
        duty_pct: float = 30.0,
        duration_s: float = 8.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="evap_purge_solenoid",
            tool_name="obd_test_evap_purge",
            value=duty_pct,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            hard_min_value=0.0,
            hard_max_value=60.0,
            extra_monitor_pids=["EVAP_VAPOR_PRESSURE", "STFT_B1", "STFT_B2", "RPM"],
        )

    def test_evap_vent(
        self,
        sealed: bool = True,
        duration_s: float = 15.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="evap_vent_solenoid",
            tool_name="obd_test_evap_vent",
            raw_key="true" if sealed else "false",
            state=1 if sealed else 0,
            value=1.0 if sealed else 0.0,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            extra_monitor_pids=["EVAP_VAPOR_PRESSURE", "MODULE_VOLTAGE"],
        )

    def test_evap_seal(
        self,
        target_vacuum_kpa: float = -1.8,
        hold_s: float = 15.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        self.client.ensure_connected()
        prof = self.client.get_matched_profile()
        if prof and any(
            a.get("id") == "evap_seal_routine" and a.get("status") == "verified"
            for a in (prof.get("actuators") or [])
        ):
            return self.guard.run_actuator(
                actuator_id="evap_seal_routine",
                tool_name="obd_test_evap_seal",
                value=target_vacuum_kpa,
                duration_s=hold_s,
                confirm=confirm,
                dry_run=dry_run,
                extra_monitor_pids=["EVAP_VAPOR_PRESSURE", "EVAP_PURGE", "RPM"],
                extra_required_sensors=["EVAP_VAPOR_PRESSURE"],
            )

        vent_res = self.guard.run_actuator(
            actuator_id="evap_vent_solenoid",
            tool_name="obd_test_evap_seal",
            raw_key="true",
            state=1,
            value=1.0,
            duration_s=min(hold_s, 30.0),
            confirm=confirm,
            dry_run=dry_run,
            extra_monitor_pids=["EVAP_VAPOR_PRESSURE", "EVAP_PURGE", "RPM"],
            extra_required_sensors=["EVAP_VAPOR_PRESSURE"],
        )
        if vent_res["status"] not in ("ok", "dry_run"):
            return vent_res

        purge_res = self.guard.run_actuator(
            actuator_id="evap_purge_solenoid",
            tool_name="obd_test_evap_seal",
            value=30.0,
            duration_s=min(5.0, hold_s),
            confirm=confirm,
            dry_run=dry_run,
            extra_monitor_pids=["EVAP_VAPOR_PRESSURE", "EVAP_PURGE", "RPM"],
            extra_required_sensors=["EVAP_VAPOR_PRESSURE"],
        )

        hm: dict[str, Any] = {
            "target_vacuum_kpa": target_vacuum_kpa,
            "vent_step": vent_res.get("health_metrics"),
            "purge_step": purge_res.get("health_metrics"),
        }
        evap_stats = (purge_res.get("health_metrics") or {}).get("EVAP_VAPOR_PRESSURE") or {}
        if "during_min" in evap_stats and "after_mean" in evap_stats:
            decay_pa = float(evap_stats["after_mean"]) - float(evap_stats["during_min"])
            hm["evap_return_delta_pa"] = round(decay_pa, 2)
            hm["leak_decay_pa_per_s"] = round(
                abs(decay_pa) / max(1.0, float(purge_res.get("applied_params", {}).get("duration_s", 1.0))),
                3,
            )

        return {
            "status": purge_res["status"],
            "actuator_id": "evap_seal_composite",
            "profile_id": purge_res.get("profile_id"),
            "cal_id": purge_res.get("cal_id"),
            "dry_run": dry_run,
            "watch_stopped": bool(vent_res.get("watch_stopped") or purge_res.get("watch_stopped")),
            "applied_params": {"target_vacuum_kpa": target_vacuum_kpa, "hold_s": hold_s},
            "pre_flight": purge_res.get("pre_flight"),
            "health_metrics": hm,
            "trace_session_id": purge_res.get("trace_session_id"),
            "audit_id": purge_res.get("audit_id"),
            "release_status": {
                "vent": vent_res.get("release_status"),
                "purge": purge_res.get("release_status"),
            },
            "notes": [*(vent_res.get("notes") or []), *(purge_res.get("notes") or [])],
        }

    def test_cooling_fan(
        self,
        speed: str = "low",
        duration_s: float = 8.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        spd = speed.strip().lower()
        specific_id = "cooling_fan_high" if spd == "high" else "cooling_fan_low"
        act_id = specific_id if self._find_actuator(specific_id) is not None else "cooling_fan"
        return self.guard.run_actuator(
            actuator_id=act_id,
            tool_name="obd_test_cooling_fan",
            raw_key=spd,
            state=2 if spd == "high" else 1,
            value=100.0 if spd == "high" else 50.0,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            extra_monitor_pids=["MODULE_VOLTAGE", "RPM", "COOLANT_TEMP"],
        )

    def test_idle_rpm(
        self,
        target_rpm: float = 1200.0,
        duration_s: float = 10.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="target_idle_rpm",
            tool_name="obd_test_idle_rpm",
            value=target_rpm,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            hard_min_value=600.0,
            hard_max_value=2000.0,
            extra_monitor_pids=["RPM", "RELATIVE_THROTTLE", "INTAKE_MAP", "STFT_B1"],
        )

    def test_throttle_sweep(
        self,
        duration_s: float = 6.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="koeo_throttle_sweep",
            tool_name="obd_test_throttle_sweep",
            value=50.0,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            enforce_koeo_only=True,
            hard_min_value=0.0,
            hard_max_value=100.0,
            extra_monitor_pids=["THROTTLE_POS", "RELATIVE_THROTTLE"],
        )

    def _resolve_injector_cut_id(self, cylinder: int) -> str:
        specific = f"injector_cut_cyl_{int(cylinder)}"
        if self._find_actuator(specific) is not None:
            return specific
        return "injector_cut"

    def test_injector_cut(
        self,
        cylinder: int,
        duration_s: float = 3.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id=self._resolve_injector_cut_id(cylinder),
            tool_name="obd_test_injector_cut",
            cylinder=cylinder,
            raw_key=str(int(cylinder)),
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            hard_max_duration_s=5.0,
            extra_monitor_pids=["RPM", "INTAKE_MAP", "STFT_B1", "STFT_B2", "O2_B1S1"],
        )

    def test_cylinder_balance(
        self,
        cylinders: list[int] | None = None,
        cut_duration_s: float = 2.5,
        recovery_s: float = 5.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if cylinders:
            cyl_list = list(cylinders)
        else:
            inferred: list[int] = []
            prof = self.client.get_matched_profile()
            if prof:
                inj_act = next(
                    (a for a in (prof.get("actuators") or []) if a.get("id") == "injector_cut"),
                    None,
                )
                if inj_act and isinstance(inj_act.get("value_map"), dict):
                    inferred = sorted(int(k) for k in inj_act["value_map"].keys() if str(k).isdigit())
                if not inferred:
                    for a in prof.get("actuators") or []:
                        aid = str(a.get("id") or "")
                        if aid.startswith("injector_cut_cyl_") and aid[17:].isdigit():
                            inferred.append(int(aid[17:]))
                    inferred.sort()
            cyl_list = inferred or [1, 2, 3, 4]

        per_cyl: dict[str, Any] = {}
        deltas: dict[int, float] = {}
        last_res: dict[str, Any] | None = None

        for idx, cyl in enumerate(cyl_list):
            res = self.guard.run_actuator(
                actuator_id=self._resolve_injector_cut_id(cyl),
                tool_name="obd_test_cylinder_balance",
                cylinder=cyl,
                raw_key=str(int(cyl)),
                duration_s=cut_duration_s,
                recovery_s=(recovery_s if self.guard.recovery_s > 0 else 0.0),
                confirm=confirm,
                dry_run=dry_run,
                exempt_cooldown=(idx > 0),
                hard_max_duration_s=5.0,
                extra_monitor_pids=["RPM", "INTAKE_MAP", "STFT_B1", "STFT_B2", "O2_B1S1"],
            )
            last_res = res
            rpm_hm = (res.get("health_metrics") or {}).get("RPM") or {}
            delta = rpm_hm.get("delta_during_vs_before")
            per_cyl[f"cyl_{cyl}"] = {
                "status": res["status"],
                "delta_rpm": delta,
                "audit_id": res.get("audit_id"),
                "trace_session_id": res.get("trace_session_id"),
            }
            if isinstance(delta, (int, float)):
                deltas[cyl] = float(delta)
            if res["status"] not in ("ok", "dry_run"):
                return {
                    **res,
                    "actuator_id": "cylinder_balance",
                    "health_metrics": {"cylinders": per_cyl, "weak_cylinders": []},
                }

        weak: list[int] = []
        if len(deltas) >= 2:
            avg_drop = statistics.fmean(abs(d) for d in deltas.values())
            if avg_drop > 0:
                weak = [c for c, d in deltas.items() if abs(d) < avg_drop * 0.6]

        base = last_res or {}
        return {
            "status": base.get("status", "aborted"),
            "actuator_id": "cylinder_balance",
            "profile_id": base.get("profile_id"),
            "cal_id": base.get("cal_id"),
            "dry_run": dry_run,
            "watch_stopped": bool(base.get("watch_stopped", False)),
            "applied_params": {
                "cylinders": cyl_list,
                "cut_duration_s": cut_duration_s,
                "recovery_s": recovery_s,
            },
            "pre_flight": base.get("pre_flight", {}),
            "health_metrics": {
                "cylinders": per_cyl,
                "weak_cylinders": sorted(weak),
            },
            "trace_session_id": base.get("trace_session_id"),
            "audit_id": base.get("audit_id"),
            "release_status": base.get("release_status", {}),
            "notes": ["Fuel injector cut only (spark is never cut)."],
        }

    def test_fuel_pump(
        self,
        duration_s: float = 4.0,
        decay_watch_s: float = 20.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        eff_recovery = 0.0 if self.guard.recovery_s == 0.0 else min(30.0, max(1.0, float(decay_watch_s)))
        return self.guard.run_actuator(
            actuator_id="fuel_pump_relay",
            tool_name="obd_test_fuel_pump",
            state=1,
            value=1.0,
            duration_s=duration_s,
            recovery_s=eff_recovery,
            confirm=confirm,
            dry_run=dry_run,
            enforce_koeo_only=True,
            extra_monitor_pids=["MODULE_VOLTAGE", "FUEL_RAIL_PRESSURE"],
        )

    # ---- Tier 2 Expanded Engine, A/F, Valvetrain & Charging ----
    def test_lambda_step(
        self,
        delta_pct: float = 8.0,
        duration_s: float = 4.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="lambda_step",
            tool_name="obd_test_lambda_step",
            value=delta_pct,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            hard_min_value=-20.0,
            hard_max_value=20.0,
            extra_monitor_pids=["O2_B1S1", "O2_B1S2", "CAT_TEMP_B1S1", "RPM"],
        )

    def test_o2_heater(
        self,
        sensor: str = "B1S1",
        duration_s: float = 5.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        specific = f"o2_heater_{sensor.strip().lower()}"
        act_id = specific if self._find_actuator(specific) is not None else "o2_heater"
        return self.guard.run_actuator(
            actuator_id=act_id,
            tool_name="obd_test_o2_heater",
            raw_key=sensor.strip().upper(),
            state=1,
            value=1.0,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            enforce_koeo_only=True,
            extra_monitor_pids=["MODULE_VOLTAGE"],
        )

    def test_egr(
        self,
        duty_pct: float = 30.0,
        duration_s: float = 5.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="egr_valve",
            tool_name="obd_test_egr",
            value=duty_pct,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            hard_min_value=0.0,
            hard_max_value=100.0,
            extra_monitor_pids=["INTAKE_MAP", "MAF", "RPM", "EGR_ERROR"],
        )

    def test_secondary_air(
        self,
        duration_s: float = 8.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="secondary_air_pump",
            tool_name="obd_test_secondary_air",
            state=1,
            value=1.0,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            extra_monitor_pids=["O2_B1S1", "MODULE_VOLTAGE", "RPM"],
        )

    def test_vvt_solenoid(
        self,
        bank: int = 1,
        duty_pct: float = 30.0,
        duration_s: float = 3.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id=f"vvt_solenoid_b{int(bank)}",
            tool_name="obd_test_vvt_solenoid",
            value=duty_pct,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            hard_min_value=0.0,
            hard_max_value=80.0,
            extra_monitor_pids=["RPM", "INTAKE_MAP"],
        )

    def test_intake_actuator(
        self,
        actuator_id: str,
        duration_s: float = 5.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id=actuator_id,
            tool_name="obd_test_intake_actuator",
            state=1,
            value=100.0,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            enforce_koeo_only=True,
            enforce_tool_match=True,
            extra_monitor_pids=["THROTTLE_POS", "MODULE_VOLTAGE"],
        )

    def test_alternator_control(
        self,
        target_voltage_v: float = 14.4,
        duration_s: float = 8.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="alternator_voltage",
            tool_name="obd_test_alternator_control",
            value=target_voltage_v,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            hard_min_value=_ALT_MIN_V,
            hard_max_value=_ALT_MAX_V,
            hard_max_voltage_v=_ALT_ABORT_MAX_V,
            extra_monitor_pids=["MODULE_VOLTAGE", "RPM", "ENGINE_LOAD"],
        )

    def test_ac_clutch(
        self,
        duration_s: float = 6.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="ac_clutch_relay",
            tool_name="obd_test_ac_clutch",
            state=1,
            value=1.0,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            extra_monitor_pids=["RPM", "RELATIVE_THROTTLE", "ENGINE_LOAD"],
        )

    def test_thermal_actuator(
        self,
        actuator_id: str,
        duration_s: float = 8.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id=actuator_id,
            tool_name="obd_test_thermal_actuator",
            state=1,
            value=1.0,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            enforce_tool_match=True,
            extra_monitor_pids=["MODULE_VOLTAGE", "COOLANT_TEMP"],
        )

    def test_injector_pulse(
        self,
        cylinder: int,
        pulse_ms: float = 50.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="injector_pulse",
            tool_name="obd_test_injector_pulse",
            cylinder=cylinder,
            raw_key=str(int(cylinder)),
            value=pulse_ms,
            duration_s=1.0,
            confirm=confirm,
            dry_run=dry_run,
            enforce_koeo_only=True,
            enforce_hydro_lock=True,
            hard_min_value=1.0,
            hard_max_value=_INJ_PULSE_MAX_MS,
            hard_max_duration_s=2.0,
            extra_required_sensors=["FUEL_RAIL_PRESSURE"],
            extra_monitor_pids=["FUEL_RAIL_GAUGE_PRESSURE", "MODULE_VOLTAGE"],
        )

    # ---- Tier 3 KOEO Transmission Solenoids, Low-Risk BCM & Service 31 Routines ----
    def test_trans_solenoid(
        self,
        solenoid_id: str,
        duration_s: float = 2.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id=solenoid_id,
            tool_name="obd_test_trans_solenoid",
            state=1,
            value=1.0,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            enforce_koeo_only=True,
            enforce_tool_match=True,
            hard_max_duration_s=5.0,
            extra_monitor_pids=["MODULE_VOLTAGE", "RPM"],
        )

    def test_bcm_actuator(
        self,
        actuator_id: str,
        duration_s: float = 5.0,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if not actuator_id.strip().lower().startswith("bcm_"):
            return self.guard._abort_payload(
                actuator_id=actuator_id,
                profile_id=None,
                kind="io_control",
                mode="dry_run" if dry_run else "execute",
                ecu=None,
                dry_run=dry_run,
                watch_stopped=False,
                requested_params={"actuator_id": actuator_id, "duration_s": duration_s},
                applied_params={},
                pre_flight={},
                cal_id=None,
                reason=f"Safety block: obd_test_bcm_actuator only permits allowlisted 'bcm_*' comfort/indicator outputs, got {actuator_id!r}.",
            )
        return self.guard.run_actuator(
            actuator_id=actuator_id,
            tool_name="obd_test_bcm_actuator",
            state=1,
            value=1.0,
            duration_s=duration_s,
            confirm=confirm,
            dry_run=dry_run,
            enforce_tool_match=True,
            extra_monitor_pids=["MODULE_VOLTAGE"],
        )

    def routine_relative_compression(
        self,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="routine_relative_compression",
            tool_name="obd_routine_relative_compression",
            duration_s=15.0,
            confirm=confirm,
            dry_run=dry_run,
        )

    def routine_self_test(
        self,
        mode: str = "koeo",
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        m = mode.strip().lower()
        primary = "self_test_koer" if m == "koer" else "self_test_koeo"
        fallback = "routine_self_test_koer" if m == "koer" else "routine_self_test_koeo"
        act_id = primary if self._find_actuator(primary) is not None else fallback
        return self.guard.run_actuator(
            actuator_id=act_id,
            tool_name="obd_routine_self_test",
            duration_s=20.0,
            confirm=confirm,
            dry_run=dry_run,
            enforce_koeo_only=(m != "koer"),
        )

    def routine_throttle_relearn(
        self,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="routine_throttle_relearn",
            tool_name="obd_routine_throttle_relearn",
            duration_s=15.0,
            confirm=confirm,
            dry_run=dry_run,
            enforce_koeo_only=True,
            extra_monitor_pids=["THROTTLE_POS", "RELATIVE_THROTTLE"],
        )

    def routine_reset_adaptives(
        self,
        confirm: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.guard.run_actuator(
            actuator_id="routine_reset_adaptives",
            tool_name="obd_routine_reset_adaptives",
            duration_s=10.0,
            confirm=confirm,
            dry_run=dry_run,
            enforce_koeo_only=True,
        )
