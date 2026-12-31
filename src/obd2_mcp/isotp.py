"""ISO 15765-4 CAN frame parser and ISO-TP reassembler for ELM327 (ATH1, ATS1)."""

from __future__ import annotations

import re

_NOISE_TOKENS = (
    "NO DATA",
    "SEARCHING",
    "STOPPED",
    "UNABLE TO CONNECT",
    "CAN ERROR",
    "BUS INIT",
    "BUS ERROR",
    "DATA ERROR",
    "ERROR",
    "BUFFER FULL",
    "?",
)

_HEX_BYTE_RE = re.compile(r"^[0-9A-Fa-f]{2}$")
_CAN_HEADER_RE = re.compile(r"^[0-9A-Fa-f]{3}$|^[0-9A-Fa-f]{8}$")


def _extract_can_frames(lines: list[str]) -> dict[str, list[list[int]]]:
    """Group valid CAN frame byte lists by ECU header ID."""
    frames_by_ecu: dict[str, list[list[int]]] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line == ">":
            continue
        upper = line.upper()
        if any(tok in upper for tok in _NOISE_TOKENS):
            continue
        # Strip trailing/embedded prompt or CR artifacts
        parts = line.replace(">", "").split()
        if len(parts) < 2:
            continue
        header = parts[0].upper()
        data_tokens = parts[1:]
        if not _CAN_HEADER_RE.match(header):
            continue
        if not all(_HEX_BYTE_RE.match(t) for t in data_tokens):
            continue
        data = [int(t, 16) for t in data_tokens]
        frames_by_ecu.setdefault(header, []).append(data)
    return frames_by_ecu


def _reassemble_ecu_frames(frames: list[list[int]]) -> list[bytes]:
    """Reassemble ISO-TP single/multi-frame messages for a single ECU.

    Handles:
    - Single Frame (PCI 0x0N)
    - First Frame (PCI 0x1N LL) + Consecutive Frames (PCI 0x2S) with wraparound 0x0..0xF
    - Skips Flow Control frames (PCI 0x3X)
    - Skips Negative Response pending (7F <svc> 78) while preserving other 7F NRCs
    """
    messages: list[bytes] = []
    i = 0
    n = len(frames)
    while i < n:
        fr = frames[i]
        if not fr:
            i += 1
            continue
        pci = fr[0] >> 4
        if pci == 0:
            length = fr[0] & 0x0F
            if length > 0:
                payload = bytes(fr[1 : 1 + length])
                if not _is_response_pending(payload):
                    messages.append(payload)
            i += 1
        elif pci == 1:
            if len(fr) < 2:
                i += 1
                continue
            length = ((fr[0] & 0x0F) << 8) | fr[1]
            buf = bytearray(fr[2:])
            expected_sn = 1
            j = i + 1
            while j < n and len(buf) < length:
                cf = frames[j]
                if not cf:
                    j += 1
                    continue
                cf_pci = cf[0] >> 4
                if cf_pci == 2:
                    sn = cf[0] & 0x0F
                    if sn == expected_sn:
                        buf.extend(cf[1:])
                        expected_sn = (expected_sn + 1) & 0x0F
                        j += 1
                    else:
                        # Handle out-of-order / repeated consecutive frames gracefully
                        buf.extend(cf[1:])
                        expected_sn = (sn + 1) & 0x0F
                        j += 1
                elif cf_pci == 3:
                    j += 1
                else:
                    break
            payload = bytes(buf[:length])
            if not _is_response_pending(payload):
                messages.append(payload)
            i = j
        elif pci == 3:
            i += 1
        else:
            # Unexpected standalone consecutive frame or raw payload
            raw = bytes(fr)
            if not _is_response_pending(raw):
                messages.append(raw)
            i += 1
    return messages


def _is_response_pending(payload: bytes) -> bool:
    """ISO 14229 / UDS Negative Response Code 0x78 (Response Pending)."""
    return len(payload) >= 3 and payload[0] == 0x7F and payload[2] == 0x78


def parse_isotp_all(lines: list[str]) -> dict[str, list[bytes]]:
    """Parse ELM327 ATH1/ATS1 output into {ECU_ID: [payload_bytes, ...]}."""
    frames_by_ecu = _extract_can_frames(lines)
    result: dict[str, list[bytes]] = {}
    for ecu, frames in frames_by_ecu.items():
        msgs = _reassemble_ecu_frames(frames)
        if msgs:
            result[ecu] = msgs
    return result


def parse_isotp(lines: list[str]) -> dict[str, bytes]:
    """Parse ELM327 ATH1/ATS1 output into {ECU_ID: first_non_pending_payload}."""
    all_msgs = parse_isotp_all(lines)
    out: dict[str, bytes] = {}
    for ecu, msgs in all_msgs.items():
        if msgs:
            out[ecu] = msgs[-1] if len(msgs) > 1 and msgs[0][0] == 0x7F else msgs[0]
    return out


def parse_supported_bitmap(payload: bytes, expected_mode: int, base_pid: int) -> set[int]:
    """Decode a 4-byte OBD-II supported-PID/MID bitmap response."""
    if len(payload) < 6 or payload[0] != expected_mode or payload[1] != base_pid:
        return set()
    mask = int.from_bytes(payload[2:6], "big")
    supported: set[int] = set()
    for bit in range(32):
        if mask & (1 << (31 - bit)):
            supported.add(base_pid + bit + 1)
    return supported
