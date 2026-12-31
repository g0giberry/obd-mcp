"""Standard OBD-II PID, DTC, I/M readiness, Mode 06, and Mode 09 decoders."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class PIDSpec:
    pid: int
    name: str
    description: str
    unit: str
    decoder: Callable[[bytes], Any]
    is_o2_voltage: bool = False


_FUEL_SYS_STATUS = {
    0: "Motor Off",
    1: "Open loop (insufficient engine temp)",
    2: "Closed loop (using O2 sensor)",
    4: "Open loop (engine load / decel)",
    8: "Open loop (system failure)",
    16: "Closed loop (O2 sensor fault)",
}

_OBD_STANDARDS = {
    1: "OBD-II (CARB)",
    2: "OBD (EPA)",
    3: "OBD and OBD-II",
    4: "OBD-I",
    5: "Not OBD compliant",
    6: "EOBD",
    7: "EOBD and OBD-II",
    9: "EOBD, OBD and OBD-II",
    10: "JOBD",
    11: "JOBD and OBD-II",
    12: "JOBD and EOBD",
    13: "JOBD, EOBD, and OBD-II",
}

_SECONDARY_AIR_STATUS = {
    1: "Upstream",
    2: "Downstream of catalytic converter",
    4: "From the outside atmosphere or off",
    8: "Pump commanded on for diagnostics",
}

_FUEL_TYPES = {
    1: "Gasoline",
    2: "Methanol",
    3: "Ethanol",
    4: "Diesel",
    5: "LPG",
    6: "CNG",
    7: "Propane",
    8: "Electric",
    9: "Bifuel Gasoline",
    17: "Hybrid Gasoline",
    18: "Hybrid Ethanol",
    19: "Hybrid Diesel",
    20: "Hybrid Electric",
}


def _c_to_f(c: float) -> float:
    return round(c * 9.0 / 5.0 + 32.0, 1)


def _decode_temp(d: bytes) -> dict[str, float]:
    c = float(d[0] - 40)
    return {"c": c, "f": _c_to_f(c)}


def _decode_pct(d: bytes) -> float:
    return round(d[0] * 100.0 / 255.0, 1)


def _decode_trim(d: bytes) -> float:
    return round((d[0] - 128) * 100.0 / 128.0, 2)


def _decode_o2(d: bytes) -> dict[str, Any]:
    voltage = round(d[0] / 200.0, 3)
    out: dict[str, Any] = {"voltage_v": voltage}
    if len(d) >= 2 and d[1] != 0xFF:
        out["stft_pct"] = round((d[1] - 128) * 100.0 / 128.0, 2)
    return out


def _decode_fuel_system(d: bytes) -> dict[str, str]:
    out = {"bank1": _FUEL_SYS_STATUS.get(d[0], f"Unknown ({d[0]})")}
    if len(d) >= 2:
        out["bank2"] = _FUEL_SYS_STATUS.get(d[1], f"Unknown ({d[1]})")
    return out


def _decode_speed(d: bytes) -> dict[str, float]:
    kmh = float(d[0])
    return {"kmh": kmh, "mph": round(kmh * 0.621371, 1)}


def _decode_distance(d: bytes) -> dict[str, float]:
    km = float((d[0] << 8) | d[1])
    return {"km": km, "mi": round(km * 0.621371, 1)}


def _decode_evap_vp(d: bytes) -> float:
    raw = int.from_bytes(d[:2], "big", signed=True)
    return round(raw / 4.0, 2)


def _decode_cat_temp(d: bytes) -> dict[str, float]:
    c = round(((d[0] << 8) | d[1]) / 10.0 - 40.0, 1)
    return {"c": c, "f": _c_to_f(c)}


def _decode_wideband_v(d: bytes) -> dict[str, float]:
    lam = round(((d[0] << 8) | d[1]) * 2.0 / 65536.0, 4)
    v = round(((d[2] << 8) | d[3]) * 8.0 / 65536.0, 3)
    return {"lambda": lam, "voltage_v": v}


def _decode_wideband_ma(d: bytes) -> dict[str, float]:
    lam = round(((d[0] << 8) | d[1]) * 2.0 / 65536.0, 4)
    ma = round(((d[2] << 8) | d[3]) / 256.0 - 128.0, 3)
    return {"lambda": lam, "current_ma": ma}


PID_SPECS: dict[int, PIDSpec] = {
    0x03: PIDSpec(0x03, "FUEL_STATUS", "Fuel system status", "status", _decode_fuel_system),
    0x04: PIDSpec(0x04, "ENGINE_LOAD", "Calculated engine load", "%", _decode_pct),
    0x05: PIDSpec(0x05, "COOLANT_TEMP", "Engine coolant temperature", "C/F", _decode_temp),
    0x06: PIDSpec(0x06, "STFT_B1", "Short-term fuel trim - Bank 1", "%", _decode_trim),
    0x07: PIDSpec(0x07, "LTFT_B1", "Long-term fuel trim - Bank 1", "%", _decode_trim),
    0x08: PIDSpec(0x08, "STFT_B2", "Short-term fuel trim - Bank 2", "%", _decode_trim),
    0x09: PIDSpec(0x09, "LTFT_B2", "Long-term fuel trim - Bank 2", "%", _decode_trim),
    0x0A: PIDSpec(0x0A, "FUEL_PRESSURE", "Fuel pressure (gauge)", "kPa", lambda d: float(d[0] * 3)),
    0x0B: PIDSpec(0x0B, "INTAKE_MAP", "Intake manifold absolute pressure", "kPa", lambda d: float(d[0])),
    0x0C: PIDSpec(0x0C, "RPM", "Engine RPM", "rpm", lambda d: round(((d[0] << 8) | d[1]) / 4.0, 1)),
    0x0D: PIDSpec(0x0D, "SPEED", "Vehicle speed", "kmh/mph", _decode_speed),
    0x0E: PIDSpec(0x0E, "TIMING_ADVANCE", "Timing advance", "deg", lambda d: round(d[0] / 2.0 - 64.0, 1)),
    0x0F: PIDSpec(0x0F, "INTAKE_TEMP", "Intake air temperature", "C/F", _decode_temp),
    0x10: PIDSpec(0x10, "MAF", "Mass air flow rate", "g/s", lambda d: round(((d[0] << 8) | d[1]) / 100.0, 2)),
    0x11: PIDSpec(0x11, "THROTTLE_POS", "Throttle position", "%", _decode_pct),
    0x12: PIDSpec(0x12, "SECONDARY_AIR_STATUS", "Commanded secondary air status", "enum", lambda d: _SECONDARY_AIR_STATUS.get(d[0], f"Unknown ({d[0]})")),
    0x13: PIDSpec(0x13, "O2_SENSORS_PRESENT", "Oxygen sensors present bitmask", "bitmask", lambda d: f"0x{d[0]:02X}"),
    0x14: PIDSpec(0x14, "O2_B1S1", "O2 Sensor Bank 1 Sensor 1 (upstream)", "V", _decode_o2, is_o2_voltage=True),
    0x15: PIDSpec(0x15, "O2_B1S2", "O2 Sensor Bank 1 Sensor 2 (downstream)", "V", _decode_o2, is_o2_voltage=True),
    0x18: PIDSpec(0x18, "O2_B2S1", "O2 Sensor Bank 2 Sensor 1 (upstream)", "V", _decode_o2, is_o2_voltage=True),
    0x19: PIDSpec(0x19, "O2_B2S2", "O2 Sensor Bank 2 Sensor 2 (downstream)", "V", _decode_o2, is_o2_voltage=True),
    0x1C: PIDSpec(0x1C, "OBD_STANDARD", "OBD standards this vehicle conforms to", "enum", lambda d: _OBD_STANDARDS.get(d[0], f"Standard {d[0]}")),
    0x1F: PIDSpec(0x1F, "RUN_TIME", "Run time since engine start", "s", lambda d: (d[0] << 8) | d[1]),
    0x21: PIDSpec(0x21, "DISTANCE_W_MIL", "Distance traveled with MIL on", "km/mi", _decode_distance),
    0x22: PIDSpec(0x22, "FUEL_RAIL_PRESSURE_VAC", "Fuel rail pressure (relative to manifold vacuum)", "kPa", lambda d: round(((d[0] << 8) | d[1]) * 0.079, 2)),
    0x23: PIDSpec(0x23, "FUEL_RAIL_GAUGE_PRESSURE", "Fuel rail gauge pressure (diesel / gasoline direct injection)", "kPa", lambda d: float(((d[0] << 8) | d[1]) * 10)),
    0x24: PIDSpec(0x24, "AF_B1S1", "Wideband A/F Sensor Bank 1 Sensor 1 (lambda & voltage)", "lambda/V", _decode_wideband_v),
    0x28: PIDSpec(0x28, "AF_B2S1", "Wideband A/F Sensor Bank 2 Sensor 1 (lambda & voltage)", "lambda/V", _decode_wideband_v),
    0x2C: PIDSpec(0x2C, "COMMANDED_EGR", "Commanded EGR", "%", _decode_pct),
    0x2D: PIDSpec(0x2D, "EGR_ERROR", "EGR error", "%", _decode_trim),
    0x2E: PIDSpec(0x2E, "EVAP_PURGE", "Commanded evaporative purge", "%", _decode_pct),
    0x2F: PIDSpec(0x2F, "FUEL_LEVEL", "Fuel tank level input", "%", _decode_pct),
    0x30: PIDSpec(0x30, "WARMUPS_SINCE_CLEAR", "Warm-ups since codes cleared", "count", lambda d: int(d[0])),
    0x31: PIDSpec(0x31, "DISTANCE_SINCE_CLEAR", "Distance traveled since codes cleared", "km/mi", _decode_distance),
    0x32: PIDSpec(0x32, "EVAP_VAPOR_PRESSURE", "Evap. system vapor pressure", "Pa", _decode_evap_vp),
    0x33: PIDSpec(0x33, "BARO_PRESSURE", "Absolute barometric pressure", "kPa", lambda d: float(d[0])),
    0x34: PIDSpec(0x34, "AF_B1S1_CURRENT", "Wideband A/F Sensor Bank 1 Sensor 1 (lambda & current)", "lambda/mA", _decode_wideband_ma),
    0x38: PIDSpec(0x38, "AF_B2S1_CURRENT", "Wideband A/F Sensor Bank 2 Sensor 1 (lambda & current)", "lambda/mA", _decode_wideband_ma),
    0x3C: PIDSpec(0x3C, "CAT_TEMP_B1S1", "Catalyst temperature Bank 1 Sensor 1", "C/F", _decode_cat_temp),
    0x3D: PIDSpec(0x3D, "CAT_TEMP_B2S1", "Catalyst temperature Bank 2 Sensor 1", "C/F", _decode_cat_temp),
    0x42: PIDSpec(0x42, "MODULE_VOLTAGE", "Control module voltage", "V", lambda d: round(((d[0] << 8) | d[1]) / 1000.0, 3)),
    0x43: PIDSpec(0x43, "ABSOLUTE_LOAD", "Absolute load value", "%", lambda d: round(((d[0] << 8) | d[1]) * 100.0 / 255.0, 1)),
    0x44: PIDSpec(0x44, "COMMANDED_EQUIV_RATIO", "Commanded equivalence ratio (lambda)", "lambda", lambda d: round(((d[0] << 8) | d[1]) * 2.0 / 65536.0, 4)),
    0x45: PIDSpec(0x45, "RELATIVE_THROTTLE", "Relative throttle position", "%", _decode_pct),
    0x46: PIDSpec(0x46, "AMBIENT_TEMP", "Ambient air temperature", "C/F", _decode_temp),
    0x47: PIDSpec(0x47, "ABS_THROTTLE_B", "Absolute throttle position B", "%", _decode_pct),
    0x49: PIDSpec(0x49, "ACCEL_PEDAL_D", "Accelerator pedal position D", "%", _decode_pct),
    0x4A: PIDSpec(0x4A, "ACCEL_PEDAL_E", "Accelerator pedal position E", "%", _decode_pct),
    0x4C: PIDSpec(0x4C, "COMMANDED_THROTTLE", "Commanded throttle actuator", "%", _decode_pct),
    0x4D: PIDSpec(0x4D, "TIME_W_MIL", "Time run with MIL on", "min", lambda d: (d[0] << 8) | d[1]),
    0x4E: PIDSpec(0x4E, "TIME_SINCE_CLEAR", "Time since trouble codes cleared", "min", lambda d: (d[0] << 8) | d[1]),
    0x51: PIDSpec(0x51, "FUEL_TYPE", "Fuel type", "enum", lambda d: _FUEL_TYPES.get(d[0], f"Type {d[0]}")),
    0x5A: PIDSpec(0x5A, "REL_ACCEL_PEDAL", "Relative accelerator pedal position", "%", _decode_pct),
}

PID_BY_NAME: dict[str, PIDSpec] = {spec.name.upper(): spec for spec in PID_SPECS.values()}


def resolve_pid(identifier: str | int) -> PIDSpec | None:
    """Resolve a PID by name ('RPM', 'COOLANT_TEMP'), hex ('0C', '0x0C'), or integer."""
    if isinstance(identifier, int):
        return PID_SPECS.get(identifier)
    s = str(identifier).strip().upper()
    if s in PID_BY_NAME:
        return PID_BY_NAME[s]
    # Allow Mode 01 prefix like "010C"
    if s.startswith("0X"):
        s = s[2:]
    elif len(s) == 4 and s.startswith("01"):
        s = s[2:]
    try:
        pid_int = int(s, 16)
    except ValueError:
        return None
    return PID_SPECS.get(pid_int)


def decode_pid_payload(payload: bytes, mode: int = 0x01) -> tuple[int, Any] | None:
    """Decode a Mode 01 or Mode 02 ISO-TP payload.

    CRITICAL:
    - Mode 01 response format: 41 <PID> <data...>        -> data starts at index 2
    - Mode 02 response format: 42 <PID> <FRAME> <data...> -> data starts at index 3
    """
    expected_resp_mode = mode + 0x40
    header_len = 2 if mode == 0x01 else 3
    if len(payload) <= header_len or payload[0] != expected_resp_mode:
        return None
    pid = payload[1]
    data = payload[header_len:]
    spec = PID_SPECS.get(pid)
    if spec is None:
        return pid, {"raw_hex": data.hex(" ").upper()}
    try:
        return pid, spec.decoder(data)
    except Exception as exc:
        return pid, {"error": str(exc), "raw_hex": data.hex(" ").upper()}


def decode_monitor_status(payload: bytes) -> dict[str, Any] | None:
    """Decode Mode 01 PID 01 (or Mode 02 PID 01) MIL & I/M readiness monitors."""
    if len(payload) < 6 or payload[0] not in (0x41, 0x42) or payload[1] != 0x01:
        return None
    offset = 2 if payload[0] == 0x41 else 3
    if len(payload) < offset + 4:
        return None
    a, b, c, d = payload[offset : offset + 4]
    mil_on = bool(a & 0x80)
    dtc_count = a & 0x7F
    ignition = "Compression" if bool(b & 0x08) else "Spark"

    monitors: dict[str, str] = {}
    for name, bit in (("Misfire", 0), ("Fuel System", 1), ("Components", 2)):
        if b & (1 << bit):
            monitors[name] = "INCOMPLETE" if (b & (1 << (bit + 4))) else "READY"
    non_cont = (
        ("Catalyst", 0),
        ("Heated Catalyst", 1),
        ("EVAP System", 2),
        ("Secondary Air", 3),
        ("A/C Refrigerant", 4),
        ("O2 Sensor", 5),
        ("O2 Sensor Heater", 6),
        ("EGR/VVT System", 7),
    )
    for name, bit in non_cont:
        if c & (1 << bit):
            monitors[name] = "INCOMPLETE" if (d & (1 << bit)) else "READY"

    return {
        "mil_on": mil_on,
        "dtc_count": dtc_count,
        "ignition_type": ignition,
        "monitors": monitors,
        "all_ready": all(v == "READY" for v in monitors.values()) if monitors else False,
    }


def decode_mode09_text(payload: bytes, is_binary: bool = False) -> str | None:
    """Decode Mode 09 vehicle identity payloads (VIN, Cal ID, CVN, ECU Name)."""
    if not payload or payload[0] != 0x49 or len(payload) < 3:
        return None
    body = payload[3:]
    if is_binary:
        return body.hex(" ").upper()
    return "".join(chr(b) if 32 <= b < 127 else "" for b in body).strip()


# Common DTC description lookup (powertrain, network, and Chrysler-common codes)
DTC_DESCRIPTIONS: dict[str, str] = {
    "P0016": "Crankshaft Position - Camshaft Position Correlation (Bank 1 Sensor A)",
    "P0026": "Intake Valve Control Solenoid Circuit Range/Performance (Bank 1)",
    "P0028": "Intake Valve Control Solenoid Circuit Range/Performance (Bank 2)",
    "P0101": "Mass or Volume Air Flow Circuit Range/Performance",
    "P0113": "Intake Air Temperature Sensor 1 Circuit High",
    "P0118": "Engine Coolant Temperature Sensor 1 Circuit High",
    "P0128": "Coolant Thermostat (Coolant Temp Below Thermostat Regulating Temp)",
    "P0131": "O2 Sensor Circuit Low Voltage (Bank 1 Sensor 1)",
    "P0133": "O2 Sensor Circuit Slow Response (Bank 1 Sensor 1)",
    "P0135": "O2 Sensor Heater Circuit (Bank 1 Sensor 1)",
    "P0137": "O2 Sensor Circuit Low Voltage (Bank 1 Sensor 2)",
    "P0138": "O2 Sensor Circuit High Voltage (Bank 1 Sensor 2)",
    "P0141": "O2 Sensor Heater Circuit (Bank 1 Sensor 2)",
    "P0151": "O2 Sensor Circuit Low Voltage (Bank 2 Sensor 1)",
    "P0157": "O2 Sensor Circuit Low Voltage (Bank 2 Sensor 2)",
    "P0171": "System Too Lean (Bank 1)",
    "P0172": "System Too Rich (Bank 1)",
    "P0174": "System Too Lean (Bank 2)",
    "P0175": "System Too Rich (Bank 2)",
    "P0300": "Random/Multiple Cylinder Misfire Detected",
    "P0301": "Cylinder 1 Misfire Detected",
    "P0302": "Cylinder 2 Misfire Detected",
    "P0303": "Cylinder 3 Misfire Detected",
    "P0304": "Cylinder 4 Misfire Detected",
    "P0305": "Cylinder 5 Misfire Detected",
    "P0306": "Cylinder 6 Misfire Detected",
    "P0325": "Knock Sensor 1 Circuit (Bank 1)",
    "P0340": "Camshaft Position Sensor A Circuit (Bank 1)",
    "P0344": "Camshaft Position Sensor A Circuit Intermittent (Bank 1)",
    "P0401": "Exhaust Gas Recirculation Flow Insufficient",
    "P0420": "Catalyst System Efficiency Below Threshold (Bank 1)",
    "P0430": "Catalyst System Efficiency Below Threshold (Bank 2)",
    "P0440": "Evaporative Emission System Malfunction",
    "P0441": "Evaporative Emission System Incorrect Purge Flow",
    "P0442": "Evaporative Emission System Leak Detected (Small Leak)",
    "P0455": "Evaporative Emission System Leak Detected (Gross Leak)",
    "P0456": "Evaporative Emission System Leak Detected (Very Small Leak)",
    "P0457": "Evaporative Emission System Leak Detected (Fuel Cap Loose/Off)",
    "P0480": "Fan 1 Control Circuit",
    "P0481": "Fan 2 Control Circuit",
    "P0507": "Idle Air Control System RPM Higher Than Expected",
    "P0520": "Engine Oil Pressure Sensor/Switch Circuit",
    "P0562": "System Voltage Low",
    "P0563": "System Voltage High",
    "P0622": "Generator Field/F Terminal Circuit",
    "P0700": "Transmission Control System (MIL Request)",
    "P0730": "Incorrect Gear Ratio",
    "P2096": "Post Catalyst Fuel Trim System Too Lean (Bank 1)",
    "P2098": "Post Catalyst Fuel Trim System Too Lean (Bank 2)",
    "P2195": "O2 Sensor Signal Biased/Stuck Lean (Bank 1 Sensor 1)",
    "P2196": "O2 Sensor Signal Biased/Stuck Rich (Bank 1 Sensor 1)",
    "U0100": "Lost Communication With ECM/PCM A",
    "U0101": "Lost Communication With TCM",
    "U0121": "Lost Communication With ABS Control Module",
    "U0140": "Lost Communication With Body Control Module",
}


def describe_dtc(code: str) -> str:
    return DTC_DESCRIPTIONS.get(code.upper(), "Manufacturer/generic diagnostic trouble code")


def decode_dtc_pair(b1: int, b2: int) -> str | None:
    if b1 == 0 and b2 == 0:
        return None
    prefixes = ("P", "C", "B", "U")
    prefix = prefixes[(b1 >> 6) & 0x03]
    d1 = (b1 >> 4) & 0x03
    d2 = b1 & 0x0F
    d3 = (b2 >> 4) & 0x0F
    d4 = b2 & 0x0F
    return f"{prefix}{d1}{d2:X}{d3:X}{d4:X}"


def decode_dtcs(payload: bytes, expected_mode: int) -> list[dict[str, str]]:
    """Decode Mode 03 (0x43), Mode 07 (0x47), or Mode 0A (0x4A) DTC payloads."""
    if not payload or payload[0] != expected_mode:
        return []
    # CAN ISO 15765-4 includes a DTC count byte after the mode byte
    data = payload[2:] if len(payload) >= 2 else b""
    codes: list[dict[str, str]] = []
    for i in range(0, len(data) - 1, 2):
        code = decode_dtc_pair(data[i], data[i + 1])
        if code:
            codes.append({"code": code, "description": describe_dtc(code)})
    return codes


# SAE J1979 Mode 06 Unit & Scaling IDs (UASID) -> (scale, offset, unit, signed)
_MODE06_UASID: dict[int, tuple[float, float, str, bool]] = {
    0x01: (1.0, 0.0, "count", False),
    0x02: (0.1, 0.0, "count", False),
    0x03: (0.01, 0.0, "count", False),
    0x04: (0.001, 0.0, "count", False),
    0x05: (0.0000305, 0.0, "ratio", False),
    0x06: (0.000305, 0.0, "ratio", False),
    0x07: (0.00305, 0.0, "ratio", False),
    0x0A: (0.122, 0.0, "mV", False),
    0x0B: (0.001, 0.0, "V", False),
    0x0C: (0.01, 0.0, "V", False),
    0x0D: (0.00390625, 0.0, "mA", False),
    0x0E: (0.001, 0.0, "A", False),
    0x10: (1.0, 0.0, "ms", False),
    0x11: (100.0, 0.0, "ms", False),
    0x12: (1.0, 0.0, "s", False),
    0x13: (1.0, 0.0, "mOhm", False),
    0x14: (1.0, 0.0, "Ohm", False),
    0x15: (100.0, 0.0, "Ohm", False),
    0x16: (0.1, -40.0, "C", False),
    0x1D: (0.0005, 0.0, "ratio", False),
    0x20: (0.00390625, 0.0, "ratio", False),
    0x24: (1.0, 0.0, "count", False),
    0x25: (1.0, 0.0, "count", False),
    0x2F: (0.01, 0.0, "%", False),
    0x30: (0.001526, 0.0, "%", False),
    0x33: (0.00024414, 0.0, "ratio", False),
    0x81: (1.0, 0.0, "count", True),
    0x85: (0.0000305, 0.0, "ratio", True),
    0x8A: (0.122, 0.0, "mV", True),
    0x8B: (0.001, 0.0, "V", True),
    0x8C: (0.01, 0.0, "V", True),
    0x90: (1.0, 0.0, "ms", True),
    0x96: (0.1, 0.0, "C", True),
    0x9C: (0.01, 0.0, "deg", True),
    0xB0: (0.003052, 0.0, "%", True),
    0xFC: (0.01, 0.0, "kPa", True),
    0xFD: (0.001, 0.0, "kPa", True),
    0xFE: (0.25, 0.0, "Pa", True),
}

_MODE06_MIDS: dict[int, str] = {
    0x01: "O2 Monitor Bank 1 - Sensor 1",
    0x02: "O2 Monitor Bank 1 - Sensor 2",
    0x05: "O2 Monitor Bank 2 - Sensor 1",
    0x06: "O2 Monitor Bank 2 - Sensor 2",
    0x21: "Catalyst Monitor Bank 1",
    0x22: "Catalyst Monitor Bank 2",
    0x31: "EGR Monitor Bank 1",
    0x32: "EGR Monitor Bank 2",
    0x35: "VVT Monitor Bank 1",
    0x36: "VVT Monitor Bank 2",
    0x39: "EVAP Monitor (Cap Off / 0.150\")",
    0x3A: "EVAP Monitor (0.090\")",
    0x3B: "EVAP Monitor (0.040\")",
    0x3C: "EVAP Monitor (0.020\")",
    0x3D: "Purge Flow Monitor",
    0x41: "O2 Sensor Heater Monitor Bank 1 - Sensor 1",
    0x42: "O2 Sensor Heater Monitor Bank 1 - Sensor 2",
    0x45: "O2 Sensor Heater Monitor Bank 2 - Sensor 1",
    0x46: "O2 Sensor Heater Monitor Bank 2 - Sensor 2",
    0xA1: "Misfire Monitor General Data",
    0xA2: "Misfire Cylinder 1 Data",
    0xA3: "Misfire Cylinder 2 Data",
    0xA4: "Misfire Cylinder 3 Data",
    0xA5: "Misfire Cylinder 4 Data",
    0xA6: "Misfire Cylinder 5 Data",
    0xA7: "Misfire Cylinder 6 Data",
}


def decode_mode06_records(payload: bytes) -> list[dict[str, Any]]:
    """Decode SAE J1979 CAN Mode 06 payload containing 9-byte test records.

    Payload format: 0x46 followed by N * 9 bytes:
      [MID, TID, UASID, val_hi, val_lo, min_hi, min_lo, max_hi, max_lo]
    """
    if not payload or payload[0] != 0x46:
        return []
    body = payload[1:]
    records: list[dict[str, Any]] = []
    for i in range(0, len(body) - 8, 9):
        mid, tid, uasid = body[i], body[i + 1], body[i + 2]
        scale, offset, unit, signed = _MODE06_UASID.get(uasid, (1.0, 0.0, f"uasid_0x{uasid:02X}", False))
        raw_val = int.from_bytes(body[i + 3 : i + 5], "big", signed=signed)
        raw_min = int.from_bytes(body[i + 5 : i + 7], "big", signed=signed)
        raw_max = int.from_bytes(body[i + 7 : i + 9], "big", signed=signed)

        val = round(raw_val * scale + offset, 5)
        min_v = round(raw_min * scale + offset, 5)
        max_v = round(raw_max * scale + offset, 5)
        passed = min_v <= val <= max_v

        records.append({
            "mid": f"0x{mid:02X}",
            "mid_name": _MODE06_MIDS.get(mid, f"Monitor 0x{mid:02X}"),
            "tid": f"0x{tid:02X}",
            "uasid": f"0x{uasid:02X}",
            "value": val,
            "min": min_v,
            "max": max_v,
            "unit": unit,
            "passed": passed,
            "raw": {"value": raw_val, "min": raw_min, "max": raw_max},
        })
    return records


def decode_enhanced_dtcs(payload: bytes) -> dict[str, Any]:
    """Decode UDS Service 19 02 (0x59 0x02) or KWP2000 Service 18 (0x58) DTC payloads."""
    if not payload:
        return {"dtcs": [], "raw_hex": ""}
    raw_hex = payload.hex(" ").upper()
    if payload[0] == 0x7F and len(payload) >= 3:
        return {
            "dtcs": [],
            "nrc": {
                "service": f"0x{payload[1]:02X}",
                "code": f"0x{payload[2]:02X}",
            },
            "raw_hex": raw_hex,
        }
    if payload[0] == 0x59 and len(payload) >= 3 and payload[1] == 0x02:
        dtcs: list[dict[str, Any]] = []
        body = payload[3:]
        for i in range(0, len(body) - 3, 4):
            b1, b2, ftb, status = body[i], body[i + 1], body[i + 2], body[i + 3]
            code = decode_dtc_pair(b1, b2)
            if not code:
                continue
            dtcs.append({
                "code": code,
                "description": describe_dtc(code),
                "ftb": f"0x{ftb:02X}",
                "status_byte": f"0x{status:02X}",
                "status_flags": {
                    "test_failed": bool(status & 0x01),
                    "pending": bool(status & 0x04),
                    "confirmed": bool(status & 0x08),
                    "mil_requested": bool(status & 0x80),
                },
            })
        return {"protocol": "uds_19_02", "dtcs": dtcs, "raw_hex": raw_hex}
    if payload[0] == 0x58 and len(payload) >= 2:
        dtcs = []
        body = payload[2:]
        for i in range(0, len(body) - 2, 3):
            b1, b2, status = body[i], body[i + 1], body[i + 2]
            code = decode_dtc_pair(b1, b2)
            if not code:
                continue
            dtcs.append({
                "code": code,
                "description": describe_dtc(code),
                "status_byte": f"0x{status:02X}",
            })
        return {"protocol": "kwp2000_18", "dtcs": dtcs, "raw_hex": raw_hex}
    return {"dtcs": [], "raw_hex": raw_hex}


def decode_enhanced_pid_value(payload: bytes, spec: dict[str, Any]) -> dict[str, Any]:
    """Decode a Mode 21/22/SSM-over-CAN enhanced PID payload using a profile spec."""
    if not payload:
        return {"ok": False, "error": "Empty payload", "raw_hex": ""}
    raw_hex = payload.hex(" ").upper()
    if payload[0] == 0x7F and len(payload) >= 3:
        return {
            "ok": False,
            "nrc": {
                "service": f"0x{payload[1]:02X}",
                "code": f"0x{payload[2]:02X}",
            },
            "raw_hex": raw_hex,
        }

    prefix_str = str(spec.get("response_prefix") or "").strip()
    try:
        prefix = bytes.fromhex(prefix_str) if prefix_str else b""
    except ValueError:
        return {
            "ok": False,
            "error": f"Invalid hex in response_prefix: {prefix_str!r}",
            "raw_hex": raw_hex,
        }
    if prefix and not payload.startswith(prefix):
        return {
            "ok": False,
            "error": "Response prefix mismatch",
            "expected_prefix": prefix.hex(" ").upper(),
            "raw_hex": raw_hex,
        }

    has_bit_offset = "bit_offset" in spec
    has_bit_length = "bit_length" in spec
    if has_bit_offset != has_bit_length:
        return {
            "ok": False,
            "error": "bit_offset and bit_length must both be specified",
            "raw_hex": raw_hex,
        }

    if has_bit_offset and has_bit_length:
        bit_offset = int(spec["bit_offset"])
        bit_length = int(spec["bit_length"])
        data = payload[len(prefix) :]
        total_bits = len(data) * 8
        if bit_length <= 0 or bit_offset < 0 or bit_offset + bit_length > total_bits:
            return {
                "ok": False,
                "error": f"Bit slice [{bit_offset}:{bit_offset + bit_length}] out of range ({total_bits} bits)",
                "raw_hex": raw_hex,
            }
        big_int = int.from_bytes(data, "big", signed=False)
        shift = total_bits - (bit_offset + bit_length)
        raw_int = (big_int >> shift) & ((1 << bit_length) - 1)
        if spec.get("signed") and raw_int >= (1 << (bit_length - 1)):
            raw_int -= 1 << bit_length
    else:
        offset = int(spec.get("byte_offset", len(prefix)))
        length = int(spec.get("byte_length", 1))
        if offset < 0 or length <= 0 or offset + length > len(payload):
            return {
                "ok": False,
                "error": f"Byte slice [{offset}:{offset + length}] out of range ({len(payload)} bytes)",
                "raw_hex": raw_hex,
            }
        byteorder = "little" if spec.get("endianness") == "little" else "big"
        raw_int = int.from_bytes(
            payload[offset : offset + length],
            byteorder=byteorder,
            signed=bool(spec.get("signed", False)),
        )

    enum_map = spec.get("enum_map")
    if isinstance(enum_map, dict) and str(raw_int) in enum_map:
        value: Any = enum_map[str(raw_int)]
    else:
        scale = float(spec.get("scale", 1.0))
        add_offset = float(spec.get("offset", 0.0))
        value = round(raw_int * scale + add_offset, 4)

    return {
        "ok": True,
        "value": value,
        "raw": raw_int,
        "unit": spec.get("unit"),
        "raw_hex": raw_hex,
    }
