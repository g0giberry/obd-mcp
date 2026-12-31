"""ELM327 transports: macOS IOBluetooth RFCOMM, Serial, TCP socket, and Mock simulator."""

from __future__ import annotations

import json
import logging
import math
import os
import socket
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_BRIDGE_BIN = _PROJECT_ROOT / "bin" / "rfcomm-bridge"


class TransportError(RuntimeError):
    """Raised when an adapter transport fails to connect or communicate."""


class BaseTransport(ABC):
    name: str
    target: str | None = None

    @abstractmethod
    def connect(self) -> dict[str, Any]:
        """Open transport connection and return metadata."""

    @abstractmethod
    def disconnect(self) -> None:
        """Close transport connection cleanly."""

    @abstractmethod
    def is_connected(self) -> bool:
        """Return True if transport currently appears open."""

    @abstractmethod
    def send(self, command: str, timeout: float = 3.0) -> list[str]:
        """Send an ELM327/OBD command and return stripped non-empty response lines."""


class MacOSRFCOMMTransport(BaseTransport):
    """Uses compiled Swift IOBluetooth helper (bin/rfcomm-bridge) via persistent NDJSON."""

    name = "macos_rfcomm"

    def __init__(self, target: str | None = None, bridge_path: Path | None = None) -> None:
        self.target = target
        self._bridge_path = bridge_path or _DEFAULT_BRIDGE_BIN
        self._proc: subprocess.Popen[str] | None = None
        self._connected = False
        self._lock = threading.Lock()
        self._device_info: dict[str, Any] = {}

    def _ensure_proc(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        if not self._bridge_path.exists():
            raise TransportError(
                f"macOS RFCOMM bridge binary not found at {self._bridge_path}. "
                "Compile it with: swiftc -O -framework IOBluetooth -framework Foundation "
                "swift/rfcomm_bridge.swift -o bin/rfcomm-bridge"
            )
        self._proc = subprocess.Popen(
            [str(self._bridge_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        return self._proc

    def _rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        proc = self._ensure_proc()
        assert proc.stdin is not None and proc.stdout is not None
        line = json.dumps(payload) + "\n"
        try:
            proc.stdin.write(line)
            proc.stdin.flush()
            resp_line = proc.stdout.readline()
        except OSError as exc:
            self._connected = False
            self._terminate_proc()
            raise TransportError(f"RFCOMM bridge pipe error: {exc}") from exc

        if not resp_line:
            self._connected = False
            stderr_tail = ""
            if proc.stderr is not None:
                try:
                    stderr_tail = proc.stderr.read().strip()
                except Exception:
                    pass
            self._terminate_proc()
            raise TransportError(f"RFCOMM bridge exited unexpectedly. {stderr_tail}".strip())

        try:
            return json.loads(resp_line)
        except json.JSONDecodeError as exc:
            raise TransportError(f"Invalid JSON from RFCOMM bridge: {resp_line!r}") from exc

    def _terminate_proc(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def list_paired(self) -> list[dict[str, Any]]:
        with self._lock:
            resp = self._rpc({"cmd": "list_paired"})
            if not resp.get("ok"):
                raise TransportError(resp.get("error", "Failed to list paired Bluetooth devices"))
            return resp.get("devices", [])

    def connect(self) -> dict[str, Any]:
        with self._lock:
            req: dict[str, Any] = {"cmd": "connect"}
            if self.target:
                req["address"] = self.target
            resp = self._rpc(req)
            if not resp.get("ok"):
                self._connected = False
                raise TransportError(resp.get("error", "Failed to connect via macOS RFCOMM"))
            self._connected = True
            self._device_info = {
                "transport": self.name,
                "name": resp.get("name"),
                "address": resp.get("address"),
                "channel": resp.get("channel"),
            }
            return dict(self._device_info)

    def disconnect(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._rpc({"cmd": "disconnect"})
                except TransportError:
                    pass
            self._connected = False
            self._device_info = {}
            self._terminate_proc()

    def is_connected(self) -> bool:
        return self._connected and self._proc is not None and self._proc.poll() is None

    def send(self, command: str, timeout: float = 3.0) -> list[str]:
        with self._lock:
            if not self.is_connected():
                raise TransportError("Not connected to macOS RFCOMM adapter")
            resp = self._rpc({
                "cmd": "send",
                "data": command,
                "timeout_ms": int(max(100, timeout * 1000)),
            })
            if not resp.get("ok"):
                if resp.get("disconnected"):
                    self._connected = False
                raise TransportError(resp.get("error", "RFCOMM send failed"))
            return list(resp.get("lines", []))


class SerialTransport(BaseTransport):
    """pyserial transport for USB ELM327/OBDLink adapters or /dev/cu.* ports."""

    name = "serial"

    def __init__(self, target: str, baudrate: int = 38400) -> None:
        self.target = target
        self.baudrate = baudrate
        self._ser: Any = None
        self._lock = threading.Lock()

    def connect(self) -> dict[str, Any]:
        import serial

        with self._lock:
            self.disconnect()
            try:
                self._ser = serial.Serial(
                    port=self.target,
                    baudrate=self.baudrate,
                    timeout=0.2,
                    write_timeout=2.0,
                )
            except Exception as exc:
                raise TransportError(f"Failed to open serial port {self.target}: {exc}") from exc
            return {"transport": self.name, "port": self.target, "baudrate": self.baudrate}

    def disconnect(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None

    def is_connected(self) -> bool:
        return self._ser is not None and bool(self._ser.is_open)

    def send(self, command: str, timeout: float = 3.0) -> list[str]:
        with self._lock:
            if not self.is_connected():
                raise TransportError("Serial port is not open")
            self._ser.reset_input_buffer()
            payload = (command if command.endswith("\r") else command + "\r").encode("ascii")
            self._ser.write(payload)
            self._ser.flush()
            buf = bytearray()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                chunk = self._ser.read(4096)
                if chunk:
                    buf.extend(chunk)
                    if b">" in buf:
                        break
            raw = buf.decode("ascii", errors="replace").replace("\r", "\n")
            return [ln.strip() for ln in raw.splitlines() if ln.strip() and ln.strip() != ">"]


class TCPTransport(BaseTransport):
    """TCP socket transport for Wi-Fi ELM327 adapters or Android Bluetooth-to-TCP bridges."""

    name = "tcp"

    def __init__(self, target: str = "192.168.0.10:35000") -> None:
        self.target = target
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()

    def _parse_host_port(self) -> tuple[str, int]:
        tgt = (self.target or "192.168.0.10:35000").strip()
        if tgt.startswith("socket://"):
            tgt = tgt[len("socket://") :]
        if ":" in tgt:
            host, port_str = tgt.rsplit(":", 1)
            return host.strip(), int(port_str.strip())
        return tgt, 35000

    def connect(self) -> dict[str, Any]:
        with self._lock:
            self.disconnect()
            host, port = self._parse_host_port()
            try:
                sock = socket.create_connection((host, port), timeout=5.0)
                sock.settimeout(0.25)
            except Exception as exc:
                raise TransportError(f"Failed to connect TCP {host}:{port}: {exc}") from exc
            self._sock = sock
            return {"transport": self.name, "host": host, "port": port}

    def disconnect(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def is_connected(self) -> bool:
        return self._sock is not None

    def send(self, command: str, timeout: float = 3.0) -> list[str]:
        with self._lock:
            if self._sock is None:
                raise TransportError("TCP socket is not connected")
            # Drain stale bytes
            while True:
                try:
                    self._sock.recv(4096)
                except (socket.timeout, BlockingIOError):
                    break
                except OSError:
                    break
            payload = (command if command.endswith("\r") else command + "\r").encode("ascii")
            try:
                self._sock.sendall(payload)
            except OSError as exc:
                self.disconnect()
                raise TransportError(f"TCP send error: {exc}") from exc

            buf = bytearray()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    chunk = self._sock.recv(4096)
                except socket.timeout:
                    continue
                except OSError as exc:
                    self.disconnect()
                    raise TransportError(f"TCP recv error: {exc}") from exc
                if not chunk:
                    self.disconnect()
                    raise TransportError("TCP peer closed connection")
                buf.extend(chunk)
                if b">" in buf:
                    break
            raw = buf.decode("ascii", errors="replace").replace("\r", "\n")
            return [ln.strip() for ln in raw.splitlines() if ln.strip() and ln.strip() != ">"]


class MockTransport(BaseTransport):
    """Offline simulator modeled on a 2012 Chrysler 200 3.6L Pentastar V6."""

    name = "mock"

    def __init__(self, target: str | None = "2012-chrysler-200") -> None:
        self.target = target or "2012-chrysler-200"
        self._connected = False
        self._tick = 0
        self._stored_dtcs: list[tuple[int, int]] = [(0x04, 0x20)]  # P0420
        self._distance_since_clear = 23262
        self._rpm_override: float | None = None

    def set_rpm_override(self, rpm: float | None) -> None:
        """Override simulated RPM (e.g. 0.0 to simulate a stall in tests)."""
        self._rpm_override = rpm

    def connect(self) -> dict[str, Any]:
        self._connected = True
        return {"transport": self.name, "vehicle": "2012 Chrysler 200 3.6L V6 (Simulated)"}

    def disconnect(self) -> None:
        self._connected = False

    def is_connected(self) -> bool:
        return self._connected

    def _frame_single(self, ecu: str, payload: list[int]) -> list[str]:
        length = len(payload)
        padded = payload + [0x00] * max(0, 7 - length)
        return [f"{ecu} {length:02X} " + " ".join(f"{b:02X}" for b in padded[:7])]

    def _frame_multi(self, ecu: str, payload: list[int]) -> list[str]:
        total = len(payload)
        ff_len_hi = 0x10 | ((total >> 8) & 0x0F)
        ff_len_lo = total & 0xFF
        first = [ff_len_hi, ff_len_lo] + payload[:6]
        lines = [f"{ecu} " + " ".join(f"{b:02X}" for b in first)]
        idx = 6
        seq = 1
        while idx < total:
            chunk = payload[idx : idx + 7]
            chunk += [0x00] * (7 - len(chunk))
            lines.append(f"{ecu} {0x20 | (seq & 0x0F):02X} " + " ".join(f"{b:02X}" for b in chunk))
            idx += 7
            seq += 1
        return lines

    def send(self, command: str, timeout: float = 3.0) -> list[str]:
        if not self._connected:
            raise TransportError("Mock transport is not connected")
        cmd = command.strip().upper().replace(" ", "")
        self._tick += 1

        if cmd == "ATZ":
            return ["ELM327 v1.5"]
        if cmd in ("ATE0", "ATL0", "ATS1", "ATH1", "ATH0", "ATSP0"):
            return ["OK"]
        if cmd == "ATRV":
            return ["14.2V"]
        if cmd == "ATDP":
            return ["AUTO, ISO 15765-4 (CAN 11/500)"]

        # Mode 04 clear
        if cmd == "04":
            self._stored_dtcs = []
            self._distance_since_clear = 0
            return self._frame_single("7E8", [0x44])

        # Mode 03 / 07 / 0A DTCs
        if cmd == "03":
            if self._stored_dtcs:
                body = [0x43, len(self._stored_dtcs)]
                for b1, b2 in self._stored_dtcs:
                    body.extend([b1, b2])
                return self._frame_single("7E8", body)
            return self._frame_single("7E8", [0x43, 0x00])
        if cmd == "07":
            return self._frame_single("7E8", [0x47, 0x00])
        if cmd == "0A":
            return self._frame_single("7E8", [0x4A, 0x00])

        # Mode 09 identity
        if cmd == "0902":
            vin = list(b"1C3CCBBG0CN301809")
            return self._frame_multi("7E8", [0x49, 0x02, 0x01] + vin)
        if cmd == "0904":
            cal = list(b"68068449AD\x00\x00\x00\x00\x00\x00")
            return self._frame_multi("7E8", [0x49, 0x04, 0x01] + cal)
        if cmd == "0906":
            return self._frame_single("7E8", [0x49, 0x06, 0x01, 0xD7, 0x36, 0xD4, 0xEF])
        if cmd == "090A":
            name = list(b"PCM\x00-PowertrainCtrl\x00")
            return self._frame_multi("7E8", [0x49, 0x0A, 0x01] + name)

        # Mode 01 supported PID bitmasks (matches captured 2012 Chrysler 200)
        if cmd == "0100":
            return self._frame_single("7E8", [0x41, 0x00, 0xBF, 0xBE, 0xB9, 0x93])
        if cmd == "0120":
            return self._frame_single("7E8", [0x41, 0x20, 0x80, 0x07, 0xF0, 0x01])
        if cmd == "0140":
            return self._frame_single("7E8", [0x41, 0x40, 0xFE, 0xD0, 0x00, 0x00])
        if cmd in ("0160", "0180", "01A0"):
            return ["NO DATA"]

        # Mode 01 PID 01 MIL & readiness (MIL OFF, DTC count, all READY)
        if cmd == "0101":
            cnt = len(self._stored_dtcs)
            return self._frame_single("7E8", [0x41, 0x01, cnt, 0x07, 0xE5, 0x00])

        # Mode 01 live sensors with oscillating O2 sensors
        t = self._tick * 0.4
        b1s1_v = int(max(0.05, min(0.90, 0.45 + 0.38 * math.sin(t))) * 200)
        b1s2_v = int(max(0.05, min(0.90, 0.48 + 0.30 * math.sin(t - 0.6))) * 200)  # degraded cat switching
        b2s1_v = int(max(0.05, min(0.90, 0.45 + 0.38 * math.sin(t + 0.4))) * 200)
        b2s2_v = int(max(0.45, min(0.75, 0.62 + 0.04 * math.sin(t * 0.5))) * 200)  # healthy steady cat
        rpm_val = (755 + 15 * math.sin(t * 0.3)) if self._rpm_override is None else max(0.0, self._rpm_override)
        rpm_raw = int(rpm_val * 4)

        m01: dict[str, list[int]] = {
            "0103": [0x02, 0x02],
            "0104": [79],
            "0105": [111],  # 71 C
            "0106": [124],  # -3.12%
            "0107": [135],  # +5.47%
            "0108": [126],  # -1.56%
            "0109": [134],  # +4.69%
            "010B": [35],
            "010C": [(rpm_raw >> 8) & 0xFF, rpm_raw & 0xFF],
            "010D": [0],
            "010E": [149],  # +10.5 deg
            "010F": [54],   # 14 C
            "0111": [31],   # 12.2%
            "0113": [0x33],
            "0114": [b1s1_v, 127],
            "0115": [b1s2_v, 0xFF],
            "0118": [b2s1_v, 124],
            "0119": [b2s2_v, 0xFF],
            "011C": [0x03],
            "011F": [0x01, 0xD2],  # 466 s
            "0121": [0x00, 0xC1],  # 193 km
            "012E": [72],
            "012F": [91],
            "0130": [255],
            "0131": [(self._distance_since_clear >> 8) & 0xFF, self._distance_since_clear & 0xFF],
            "0132": [0xFF, 0xF0],
            "0133": [98],
            "013C": [0x15, 0x18],  # 500.0 C
            "013D": [0x15, 0x18],  # 500.0 C
            "0142": [0x39, 0x1F],  # 14.623 V
            "0143": [58],
            "0144": [0x80, 0x00],  # 1.0000 lambda
            "0145": [6],
            "0146": [47],  # 7 C
            "0147": [32],
            "0149": [45],
            "014A": [22],
            "014C": [6],
        }
        if cmd in m01:
            pid = int(cmd[2:], 16)
            return self._frame_single("7E8", [0x41, pid] + m01[cmd])

        # Mode 02 freeze frame (frame 00)
        if cmd.startswith("02") and cmd.endswith("00"):
            if not self._stored_dtcs:
                return ["NO DATA"]
            pid = int(cmd[2:4], 16)
            if pid == 0x02:
                b1, b2 = self._stored_dtcs[0]
                return self._frame_single("7E8", [0x42, 0x02, 0x00, b1, b2])
            if pid == 0x00:
                return self._frame_single("7E8", [0x42, 0x00, 0x00, 0x40, 0x00, 0x00, 0x00])
            ff_data = {
                0x04: [115],
                0x05: [129],  # 89 C
                0x06: [130],
                0x07: [136],
                0x0B: [62],
                0x0C: [0x22, 0x60],  # 2200 rpm
                0x0D: [88],  # 88 km/h
                0x0F: [58],
                0x11: [64],
            }
            if pid in ff_data:
                return self._frame_single("7E8", [0x42, pid, 0x00] + ff_data[pid])
            return ["NO DATA"]

        # Mode 06 catalyst monitors
        if cmd == "0600":
            return self._frame_single("7E8", [0x46, 0x00, 0xC0, 0x00, 0x00, 0x01])
        if cmd == "0620":
            return self._frame_single("7E8", [0x46, 0x20, 0xC0, 0x00, 0x00, 0x00])
        if cmd in ("0640", "0660", "0680", "06A0"):
            return ["NO DATA"]
        if cmd == "0621":
            # Bank 1 catalyst monitor (marginal/low margin)
            rec = [0x46, 0x21, 0x80, 0x05, 0x03, 0x20, 0x00, 0x00, 0x04, 0x00]
            return self._frame_multi("7E8", rec)
        if cmd == "0622":
            # Bank 2 catalyst monitor (healthy passing)
            rec = [0x46, 0x22, 0x80, 0x05, 0x08, 0x50, 0x00, 0x00, 0x04, 0x00]
            return self._frame_multi("7E8", rec)

        return ["NO DATA"]


def discover_serial_ports() -> list[str]:
    """List /dev/cu.* serial ports on macOS (or /dev/ttyUSB* / ttyACM* on Linux)."""
    dev = Path("/dev")
    if not dev.exists():
        return []
    ports: list[str] = []
    for pattern in ("cu.*", "ttyUSB*", "ttyACM*"):
        ports.extend(str(p) for p in sorted(dev.glob(pattern)))
    return ports


def list_paired_bluetooth_adapters() -> list[dict[str, Any]]:
    """Query macOS IOBluetooth paired devices via bin/rfcomm-bridge if available."""
    if sys.platform != "darwin" or not _DEFAULT_BRIDGE_BIN.exists():
        return []
    try:
        t = MacOSRFCOMMTransport()
        devices = t.list_paired()
        t.disconnect()
        return devices
    except Exception as exc:
        log.warning("Bluetooth discovery failed: %s", exc)
        return []


def create_transport(transport: str = "auto", target: str | None = None) -> BaseTransport:
    mode = (transport or "auto").strip().lower()
    if mode == "auto":
        mode = "macos_rfcomm" if sys.platform == "darwin" else "serial"
    if mode == "macos_rfcomm":
        return MacOSRFCOMMTransport(target=target)
    if mode == "serial":
        if not target:
            ports = [p for p in discover_serial_ports() if "debug-console" not in p and "Incoming-Port" not in p]
            if not ports:
                raise TransportError("No serial port specified and none auto-detected.")
            target = ports[0]
        return SerialTransport(target=target)
    if mode == "tcp":
        return TCPTransport(target=target or "192.168.0.10:35000")
    if mode == "mock":
        return MockTransport(target=target)
    raise TransportError(f"Unsupported transport: {transport!r}. Use auto, macos_rfcomm, serial, tcp, or mock.")
