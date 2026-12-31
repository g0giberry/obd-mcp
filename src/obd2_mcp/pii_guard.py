"""Pure-stdlib scanner preventing real VINs and personal Bluetooth MAC addresses in the repo."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import subprocess
from typing import Any

_VIN_TRANSLIT: dict[str, int] = {
    "A": 1, "B": 2, "C": 3, "D": 4, "E": 5, "F": 6, "G": 7, "H": 8,
    "J": 1, "K": 2, "L": 3, "M": 4, "N": 5, "P": 7, "R": 9,
    "S": 2, "T": 3, "U": 4, "V": 5, "W": 6, "X": 7, "Y": 8, "Z": 9,
    "0": 0, "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7, "8": 8, "9": 9,
}
_VIN_WEIGHTS = (8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2)
_VALID_MODEL_YEARS = frozenset("ABCDEFGHJKLMNPRSTVWXY123456789")
_SYNTHETIC_MARKERS = ("TEST", "FAKE", "MOCK", "DEMO", "EXAMP", "UNKNOWN", "DUMMY", "SAMPLE")

ALLOWED_SYNTHETIC_MACS: frozenset[str] = frozenset({
    "00:11:22:33:44:55",
    "11:22:33:44:55:66",
    "AA:BB:CC:DD:EE:FF",
    "00:00:00:00:00:00",
    "FF:FF:FF:FF:FF:FF",
    "DE:AD:BE:EF:00:01",
    "01:23:45:67:89:AB",
})

_ASCII_VIN_RE = re.compile(r"(?<![A-Za-z0-9_])[A-HJ-NPR-Za-hj-npr-z0-9]{17}(?![A-Za-z0-9_])")
_MAC_RE = re.compile(
    r"(?<![0-9A-Fa-f:-])"
    r"(?:(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}|(?:[0-9A-Fa-f]{2}-){5}[0-9A-Fa-f]{2})"
    r"(?![0-9A-Fa-f:-])"
)
_CAN_HEX_LINE_RE = re.compile(
    r"\b([0-9A-Fa-f]{3}|[0-9A-Fa-f]{8})\s+((?:[0-9A-Fa-f]{2}\s+)+[0-9A-Fa-f]{2})\b"
)
_ALLOW_MARKER = "pii-guard: allow"
_EXCLUDED_PARTS = frozenset({".git", ".venv", "bin", "__pycache__", ".pytest_cache", "node_modules"})
_EXCLUDED_FILENAMES = frozenset({"uv.lock", "package-lock.json"})


@dataclass(frozen=True)
class PIIFinding:
    path: str
    line: int
    kind: str  # "vin" | "vin_hex" | "mac"
    value: str
    message: str


def is_valid_vin_check_digit(vin: str) -> bool:
    """Return True if a 17-char string satisfies ISO 3779 Mod-11 check digit."""
    v = vin.upper()
    if len(v) != 17:
        return False
    total = 0
    for ch, weight in zip(v, _VIN_WEIGHTS):
        val = _VIN_TRANSLIT.get(ch)
        if val is None:
            return False
        total += val * weight
    remainder = total % 11
    expected = "X" if remainder == 10 else str(remainder)
    return v[8] == expected


def is_synthetic_vin(vin: str) -> bool:
    """Return True for intentional placeholder/synthetic VINs."""
    v = vin.upper()
    if any(marker in v for marker in _SYNTHETIC_MARKERS):
        return True
    serial = v[11:]
    if serial.isdigit():
        if int(serial) <= 99 or serial == "123456" or len(set(serial)) == 1:
            return True
    return False


def is_likely_real_vin(token: str) -> bool:
    """Return True if token looks like a real (non-synthetic) 17-char ISO 3779 VIN."""
    v = token.upper()
    if len(v) != 17:
        return False
    if not all(ch in _VIN_TRANSLIT for ch in v):
        return False
    letters = sum(1 for ch in v if "A" <= ch <= "Z")
    digits = sum(1 for ch in v if "0" <= ch <= "9")
    if letters < 2 or digits < 2:
        return False
    if v[9] not in _VALID_MODEL_YEARS:
        return False
    if not (v[11:].isdigit() or is_valid_vin_check_digit(v)):
        return False
    return not is_synthetic_vin(v)


def is_synthetic_mac(mac: str) -> bool:
    norm = mac.upper().replace("-", ":")
    return norm in ALLOWED_SYNTHETIC_MACS


def _scan_multiframe_hex_vins(
    lines: list[str],
    path: str,
    *,
    respect_allow_markers: bool = True,
) -> list[PIIFinding]:
    """Reassemble CAN Mode 09 02 (49 02) multi-frame hex lines and check decoded VINs."""
    findings: list[PIIFinding] = []
    # Map ecu_id -> [start_line_no, has_allow_marker, bytearray_payload, expected_len, last_seen_line]
    active: dict[str, list[object]] = {}

    for idx, line in enumerate(lines, start=1):
        # Expire stale incomplete assemblies after 6 non-matching lines
        for stale_id in [k for k, st in active.items() if idx - int(st[4]) > 6]:  # type: ignore[arg-type]
            active.pop(stale_id, None)

        matches = list(_CAN_HEX_LINE_RE.finditer(line))
        if not matches:
            continue
        allowed = respect_allow_markers and (_ALLOW_MARKER in line)
        for match in matches:
            ecu_id = match.group(1).upper()
            data = [int(tok, 16) for tok in match.group(2).split()]
            if not data:
                continue
            pci = data[0] >> 4
            if pci == 1 and len(data) >= 5:
                length = ((data[0] & 0x0F) << 8) | data[1]
                payload = bytearray(data[2:])
                if len(payload) >= 2 and payload[0] == 0x49 and payload[1] == 0x02:
                    active[ecu_id] = [idx, allowed, payload, length, idx]
                else:
                    active.pop(ecu_id, None)
            elif pci == 2 and ecu_id in active:
                state = active[ecu_id]
                state[1] = bool(state[1]) or allowed
                state[4] = idx
                buf = state[2]
                assert isinstance(buf, bytearray)
                buf.extend(data[1:])
                expected_len = int(state[3])  # type: ignore[arg-type]
                if len(buf) >= expected_len:
                    if not state[1]:
                        body = bytes(buf[3:expected_len])
                        decoded = "".join(chr(b) for b in body if 32 <= b < 127).strip().upper()
                        if len(decoded) == 17 and is_likely_real_vin(decoded):
                            findings.append(PIIFinding(
                                path=path,
                                line=int(state[0]),  # type: ignore[arg-type]
                                kind="vin_hex",
                                value=decoded,
                                message=(
                                    f"Possible real hex-encoded VIN '{decoded}'. "
                                    f"Replace serial suffix with synthetic placeholder (e.g. '{decoded[:11]}000001')."
                                ),
                            ))
                    active.pop(ecu_id, None)
            else:
                active.pop(ecu_id, None)
    return findings


def scan_text(
    text: str,
    path: str = "<text>",
    *,
    respect_allow_markers: bool = True,
) -> list[PIIFinding]:
    """Scan text content for likely real 17-char VINs (ASCII or hex) and personal BT MACs."""
    findings: list[PIIFinding] = []
    lines = text.splitlines()
    for line_no, line in enumerate(lines, start=1):
        if respect_allow_markers and _ALLOW_MARKER in line:
            continue
        for match in _ASCII_VIN_RE.finditer(line):
            token = match.group(0)
            if is_likely_real_vin(token):
                norm = token.upper()
                findings.append(PIIFinding(
                    path=path,
                    line=line_no,
                    kind="vin",
                    value=norm,
                    message=(
                        f"Possible real VIN '{token}'. "
                        f"Use a 6-8 char vin_prefix or synthetic placeholder (e.g. '{norm[:11]}000001')."
                    ),
                ))
        for match in _MAC_RE.finditer(line):
            mac = match.group(0)
            if not is_synthetic_mac(mac):
                findings.append(PIIFinding(
                    path=path,
                    line=line_no,
                    kind="mac",
                    value=mac,
                    message=(
                        f"Possible personal Bluetooth MAC '{mac}'. "
                        "Use a synthetic placeholder (e.g. '00:11:22:33:44:55')."
                    ),
                ))
    findings.extend(
        _scan_multiframe_hex_vins(lines, path, respect_allow_markers=respect_allow_markers)
    )
    return findings


def _is_excluded_path(rel_path: Path) -> bool:
    if rel_path.name in _EXCLUDED_FILENAMES:
        return True
    return any(part in _EXCLUDED_PARTS for part in rel_path.parts)


def scan_file(
    path: Path,
    display_path: str | None = None,
    *,
    check_excluded: bool = True,
) -> list[PIIFinding]:
    """Scan a single text file on disk, skipping binaries and (optionally) excluded paths."""
    rel = Path(display_path) if display_path else path
    if (check_excluded and _is_excluded_path(rel)) or not path.is_file():
        return []
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    if b"\x00" in raw[:8192]:
        return []
    text = raw.decode("utf-8", errors="ignore")
    # JSON has no comments, so never allow inline bypass markers in .json files
    respect_allow = rel.suffix.lower() != ".json"
    return scan_text(text, path=display_path or str(path), respect_allow_markers=respect_allow)


def scan_repo(repo_root: Path) -> list[PIIFinding]:
    """Scan all git-tracked files in repo_root."""
    proc = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=str(repo_root),
        capture_output=True,
        check=True,
    )
    findings: list[PIIFinding] = []
    for raw_rel in proc.stdout.split(b"\x00"):
        if not raw_rel:
            continue
        rel_str = raw_rel.decode("utf-8", errors="ignore")
        rel_path = Path(rel_str)
        if _is_excluded_path(rel_path):
            continue
        full_path = repo_root / rel_path
        if full_path.is_file():
            findings.extend(scan_file(full_path, display_path=rel_str))
    return findings


_TRUTHY_ENV = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV = frozenset({"0", "false", "no", "off"})
_REDACTED_VIN_HEX = "<redacted: VIN payload masked by OBD2_MASK_VIN>"


def env_flag_enabled(name: str, default: bool = False) -> bool:
    """Parse a boolean environment flag using common truthy/falsy tokens."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    norm = raw.strip().lower()
    if not norm:
        return default
    if norm in _TRUTHY_ENV:
        return True
    if norm in _FALSY_ENV:
        return False
    return default


def is_vin_masking_enabled() -> bool:
    """Return True when runtime VIN masking at the MCP boundary is active (default: True)."""
    return env_flag_enabled("OBD2_MASK_VIN", default=True)


def mask_vin(vin: str) -> str:
    """Mask check digit and production serial of a VIN while preserving WMI/VDS/year/plant."""
    v = vin.strip().upper()
    if not v or "*" in v:
        return v
    if len(v) == 17 and all(ch in _VIN_TRANSLIT for ch in v):
        return f"{v[:8]}*{v[9:11]}******"
    if len(v) >= 12:
        return v[:8] + "*" * (len(v) - 8)
    return v


def vin_fingerprint(vin: str) -> str:
    """Return a short deterministic SHA-256 fingerprint for correlating sessions locally."""
    digest = hashlib.sha256(vin.strip().upper().encode("utf-8")).hexdigest()[:12]
    return f"sha256:{digest}"


def _extract_vin_from_hex_payload(hex_str: str) -> str | None:
    """Return decoded 17-char VIN from a 49 02 or 62 F1 90 hex string, '' if VIN payload else None."""
    tokens = hex_str.strip().split()
    if not tokens:
        return None
    try:
        raw = bytes(int(t, 16) for t in tokens)
    except ValueError:
        return None
    body: bytes | None = None
    if len(raw) >= 2 and raw[0] == 0x49 and raw[1] == 0x02:
        # Mode 09 PID 02: normally 49 02 01 <17 ASCII bytes>
        body = raw[3:] if len(raw) >= 20 else raw[2:]
    elif len(raw) >= 3 and raw[0] == 0x62 and raw[1] == 0xF1 and raw[2] == 0x90:
        body = raw[3:]
    else:
        return None
    decoded = "".join(chr(b) for b in body if 32 <= b < 127).strip().upper()
    return decoded if len(decoded) == 17 else ""


def _collect_known_vins(obj: Any, out: set[str]) -> None:
    if isinstance(obj, dict):
        vin_val = obj.get("vin")
        if isinstance(vin_val, str):
            norm = vin_val.strip().upper()
            if len(norm) == 17 and "*" not in norm and all(ch in _VIN_TRANSLIT for ch in norm):
                out.add(norm)
        for v in obj.values():
            _collect_known_vins(v, out)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _collect_known_vins(item, out)


def _redact_string(text: str, known: set[str]) -> str:
    if not text:
        return text
    result = text
    for v in known:
        if v.lower() in result.lower():
            result = re.sub(re.escape(v), mask_vin(v), result, flags=re.IGNORECASE)

    def _replace_match(m: re.Match[str]) -> str:
        tok = m.group(0)
        if is_likely_real_vin(tok):
            return mask_vin(tok)
        return tok

    return _ASCII_VIN_RE.sub(_replace_match, result)


def _redact_recursive(obj: Any, known: set[str]) -> Any:
    if isinstance(obj, str):
        return _redact_string(obj, known)
    if isinstance(obj, list):
        return [_redact_recursive(item, known) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_redact_recursive(item, known) for item in obj)
    if not isinstance(obj, dict):
        return obj

    out: dict[str, Any] = {}
    raw_vin_str: str | None = None
    decoded_hex_vin: str | None = None
    saw_vin_hex = False

    # First handle raw_command shape: {"command": ..., "parsed_by_ecu": ..., "raw_lines": ...}
    is_raw_cmd = (
        "command" in obj and "parsed_by_ecu" in obj and "raw_lines" in obj
        and isinstance(obj.get("parsed_by_ecu"), dict)
    )
    compact_cmd = (
        str(obj.get("command", "")).strip().upper().replace(" ", "")
        if is_raw_cmd
        else ""
    )
    cmd_is_vin = compact_cmd.startswith("0902") or compact_cmd.startswith("22F190")

    for k, v in obj.items():
        if k == "vin" and isinstance(v, str) and v.strip() and "*" not in v:
            raw_vin_str = v.strip().upper()
            out[k] = mask_vin(raw_vin_str)
            continue
        if k == "raw_hex" and isinstance(v, str):
            ext = _extract_vin_from_hex_payload(v)
            if ext is not None:
                saw_vin_hex = True
                if len(ext) == 17:
                    decoded_hex_vin = ext
                out[k] = _REDACTED_VIN_HEX
                continue
        if is_raw_cmd and k == "parsed_by_ecu" and isinstance(v, dict):
            new_parsed: dict[str, Any] = {}
            for ecu_id, msgs in v.items():
                if isinstance(msgs, list):
                    redacted_msgs: list[Any] = []
                    for msg in msgs:
                        if isinstance(msg, str):
                            ext = _extract_vin_from_hex_payload(msg)
                            if ext is not None or cmd_is_vin:
                                saw_vin_hex = True
                                if ext and len(ext) == 17 and not decoded_hex_vin:
                                    decoded_hex_vin = ext
                                redacted_msgs.append(_REDACTED_VIN_HEX)
                                continue
                        redacted_msgs.append(_redact_recursive(msg, known))
                    new_parsed[ecu_id] = redacted_msgs
                else:
                    new_parsed[ecu_id] = _redact_recursive(msgs, known)
            out[k] = new_parsed
            continue
        out[k] = _redact_recursive(v, known)

    if is_raw_cmd and (cmd_is_vin or saw_vin_hex):
        out["raw_lines"] = [_REDACTED_VIN_HEX]
        out["vin_masked"] = True
        if decoded_hex_vin:
            out.setdefault("vin", mask_vin(decoded_hex_vin))
            out.setdefault("vin_fingerprint", vin_fingerprint(decoded_hex_vin))
    elif saw_vin_hex:
        out["vin_masked"] = True
        if decoded_hex_vin:
            out.setdefault("vin", mask_vin(decoded_hex_vin))
            out.setdefault("vin_fingerprint", vin_fingerprint(decoded_hex_vin))

    if raw_vin_str is not None:
        out.setdefault("vin_fingerprint", vin_fingerprint(raw_vin_str))
        out["vin_masked"] = True

    return out


def redact_vin_payload(obj: Any, *, known_vins: set[str] | None = None) -> Any:
    """Return a non-mutated copy of an MCP response payload with VINs and VIN hex redacted."""
    known: set[str] = {v.strip().upper() for v in (known_vins or set()) if isinstance(v, str) and v.strip()}
    _collect_known_vins(obj, known)
    return _redact_recursive(obj, known)
