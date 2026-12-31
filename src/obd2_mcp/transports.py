"""ELM327/STN transports: macOS IOBluetooth RFCOMM, BLE (bleak), Serial (auto-baud), TCP, and Mock."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_BRIDGE_BIN = _PROJECT_ROOT / "bin" / "rfcomm-bridge"
_DEFAULT_ADAPTER_CONFIG = Path.home() / ".config" / "obd2-mcp" / "adapter.json"

OBD_ADAPTER_NAME_TOKENS: tuple[str, ...] = (
    "OBD", "ELM", "VEEPEAK", "V-LINK", "VLINK", "VGATE", "VLINKER", "OBDLINK",
    "BAFX", "KONNWEI", "CARISTA", "BLUEDRIVER", "FIXD", "TONWON", "NEXAS",
    "NEXLINK", "LELINK", "KIWI", "PLX", "CARLY", "SCANTOOL", "ANCIEL", "ICAR",
)

_SERIAL_CANDIDATE_TOKENS: tuple[str, ...] = (
    "FTDI", "CP210", "CH340", "CH341", "OBDLINK", "STN", "ELM", "VLINKER",
    "PROLIFIC", "SILICON LABS", "OBD",
)

# Standard Bluetooth SIG services to skip during generic BLE UART fallback
_IGNORED_BLE_SERVICE_UUIDS: frozenset[str] = frozenset({
    "00001800-0000-1000-8000-00805f9b34fb",  # Generic Access
    "00001801-0000-1000-8000-00805f9b34fb",  # Generic Attribute (Service Changed 0x2A05)
    "0000180a-0000-1000-8000-00805f9b34fb",  # Device Information
    "0000180f-0000-1000-8000-00805f9b34fb",  # Battery Service
})

# (profile_name, service_uuid, notify_char_uuid, write_char_uuid)
BLE_GATT_PROFILES: tuple[tuple[str, str, str, str], ...] = (
    (
        "Veepeak/Vgate FFF0",
        "0000fff0-0000-1000-8000-00805f9b34fb",
        "0000fff1-0000-1000-8000-00805f9b34fb",
        "0000fff2-0000-1000-8000-00805f9b34fb",
    ),
    (
        "OBDLink/vLinker Transparent UART",
        "e7810a71-73ae-499d-8c15-faa9aef0c3f2",
        "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f",
        "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f",
    ),
    (
        "HM-10/Carista FFE0",
        "0000ffe0-0000-1000-8000-00805f9b34fb",
        "0000ffe1-0000-1000-8000-00805f9b34fb",
        "0000ffe1-0000-1000-8000-00805f9b34fb",
    ),
    (
        "ISSC/Microchip Transparent UART",
        "49535343-fe7d-4ae5-8fa9-9fafd205e455",
        "49535343-1e4d-4bd9-ba61-23c647249616",
        "49535343-8841-43f4-a8d4-ecbe34729bb3",
    ),
    (
        "Nordic UART Service",
        "6e400001-b5a3-f393-e0a9-e50e24dcca9e",
        "6e400003-b5a3-f393-e0a9-e50e24dcca9e",
        "6e400002-b5a3-f393-e0a9-e50e24dcca9e",
    ),
)

_KNOWN_BLE_SERVICE_UUIDS: frozenset[str] = frozenset(p[1] for p in BLE_GATT_PROFILES)

_UUID_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)
_MAC_RE = re.compile(r"^[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}$")
_HOST_PORT_RE = re.compile(r"^[^/\s:]+:\d{1,5}$")
_COM_PORT_RE = re.compile(r"^COM\d+(?:@\d+)?$", re.IGNORECASE)


def is_obd_adapter_name(name: str | None) -> bool:
    if not name:
        return False
    upper = name.upper()
    return any(tok in upper for tok in OBD_ADAPTER_NAME_TOKENS)


def resolve_adapter_config_path(config_path: str | Path | None = None) -> Path:
    if config_path is not None:
        return Path(config_path)
    env_path = os.environ.get("OBD2_ADAPTER_CONFIG")
    if env_path:
        return Path(env_path)
    return _DEFAULT_ADAPTER_CONFIG


def load_saved_adapter_config(config_path: str | Path | None = None) -> dict[str, Any] | None:
    path = resolve_adapter_config_path(config_path)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("transport"):
            return data
    except Exception as exc:
        log.warning("Failed to read adapter config %s: %s", path, exc)
    return None


def save_adapter_config(
    transport: str,
    target: str | None = None,
    baudrate: int | None = None,
    config_path: str | Path | None = None,
) -> str:
    path = resolve_adapter_config_path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"transport": transport}
    if target is not None:
        payload["target"] = target
    if baudrate is not None:
        payload["baudrate"] = int(baudrate)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return str(path)


def infer_transport_from_target(target: str) -> str | None:
    """Infer transport name from a target string (URI, UUID, COM port, /dev/*, host:port, MAC)."""
    tgt = target.strip()
    if not tgt:
        return None
    lower = tgt.lower()
    if lower.startswith("ble://") or _UUID_RE.match(tgt):
        return "ble"
    if lower.startswith(("tcp://", "socket://")) or _HOST_PORT_RE.match(tgt):
        return "tcp"
    if tgt.startswith("/dev/") or _COM_PORT_RE.match(tgt):
        return "serial"
    if _MAC_RE.match(tgt):
        return "macos_rfcomm" if sys.platform == "darwin" else "ble"
    return None


def select_ble_characteristics(
    services: Any,
) -> tuple[str, str, str, bool]:
    """Select (profile_name, notify_uuid, write_uuid, write_without_response) from GATT services."""
    svc_list = list(services or [])
    char_by_uuid: dict[str, Any] = {}
    svc_by_uuid: dict[str, Any] = {}
    for svc in svc_list:
        svc_uuid = str(getattr(svc, "uuid", "")).lower()
        svc_by_uuid[svc_uuid] = svc
        for ch in getattr(svc, "characteristics", []) or []:
            char_by_uuid[str(getattr(ch, "uuid", "")).lower()] = ch

    for profile_name, svc_uuid, notify_uuid, write_uuid in BLE_GATT_PROFILES:
        if svc_uuid in svc_by_uuid and notify_uuid in char_by_uuid and write_uuid in char_by_uuid:
            write_props = {str(p).lower() for p in (getattr(char_by_uuid[write_uuid], "properties", []) or [])}
            write_no_resp = "write-without-response" in write_props and "write" not in write_props
            return profile_name, notify_uuid, write_uuid, write_no_resp

    # Generic fallback: skip standard SIG services; prefer notify+write in the same service
    custom_services = [
        svc
        for svc in svc_list
        if str(getattr(svc, "uuid", "")).lower() not in _IGNORED_BLE_SERVICE_UUIDS
    ]
    for svc in custom_services:
        n_cand: str | None = None
        w_cand: str | None = None
        w_no_resp = False
        for ch in getattr(svc, "characteristics", []) or []:
            ch_uuid = str(getattr(ch, "uuid", "")).lower()
            props = {str(p).lower() for p in (getattr(ch, "properties", []) or [])}
            if n_cand is None and ("notify" in props or "indicate" in props):
                n_cand = ch_uuid
            if w_cand is None and ("write" in props or "write-without-response" in props):
                w_cand = ch_uuid
                w_no_resp = "write-without-response" in props and "write" not in props
        if n_cand and w_cand:
            return "Generic BLE UART", n_cand, w_cand, w_no_resp

    # Cross-service fallback across non-SIG services only
    notify_candidate: str | None = None
    write_candidate: str | None = None
    write_no_resp = False
    for svc in custom_services:
        for ch in getattr(svc, "characteristics", []) or []:
            ch_uuid = str(getattr(ch, "uuid", "")).lower()
            props = {str(p).lower() for p in (getattr(ch, "properties", []) or [])}
            if notify_candidate is None and ("notify" in props or "indicate" in props):
                notify_candidate = ch_uuid
            if write_candidate is None and ("write" in props or "write-without-response" in props):
                write_candidate = ch_uuid
                write_no_resp = "write-without-response" in props and "write" not in props
    if notify_candidate and write_candidate:
        return "Generic BLE UART", notify_candidate, write_candidate, write_no_resp

    raise TransportError(
        "No compatible OBD-II BLE GATT notify/write characteristics found on device."
    )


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
                "Compile it with: ./scripts/build-rfcomm-bridge.sh"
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
            if not self.target and resp.get("address"):
                self.target = resp.get("address")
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


class BLETransport(BaseTransport):
    """Bluetooth Low Energy transport via optional `bleak` dependency (`uv sync --extra ble`)."""

    name = "ble"

    def __init__(
        self,
        target: str | None = None,
        *,
        scan_timeout: float = 3.0,
        _client_factory: Callable[[str], Any] | None = None,
        _scanner: Callable[[float], Any] | None = None,
    ) -> None:
        self.target = target
        self._scan_timeout = scan_timeout
        self._client_factory = _client_factory
        self._scanner = _scanner
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._client: Any = None
        self._notify_uuid: str | None = None
        self._write_uuid: str | None = None
        self._write_no_resp: bool = False
        self._profile_name: str | None = None
        self._buf = bytearray()
        self._prompt_event: asyncio.Event | None = None
        self._connected = False
        self._lock = threading.Lock()

    def _ensure_bleak(self) -> tuple[Any, Any]:
        if self._client_factory is not None and self._scanner is not None:
            return self._client_factory, self._scanner
        try:
            from bleak import BleakClient, BleakScanner
        except ImportError as exc:
            raise TransportError(
                "BLE transport requires bleak. Install with: uv sync --extra ble"
            ) from exc
        client_factory = self._client_factory or BleakClient
        scanner = self._scanner or (lambda t: BleakScanner.discover(timeout=t, return_adv=True))
        return client_factory, scanner

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is not None and self._loop.is_running():
            return self._loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _runner() -> None:
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        thread = threading.Thread(target=_runner, name="obd2-ble-loop", daemon=True)
        thread.start()
        ready.wait(timeout=2.0)
        self._loop = loop
        self._loop_thread = thread
        return loop

    def _run_coro(self, coro: Any, timeout: float = 15.0) -> Any:
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)

    def _on_notify(self, _sender: Any, data: bytearray | bytes) -> None:
        self._buf.extend(data)
        if b">" in self._buf and self._prompt_event is not None:
            self._prompt_event.set()

    async def _connect_async(self) -> dict[str, Any]:
        client_factory, scanner = self._ensure_bleak()
        addr = self.target.strip() if self.target else ""
        if addr.lower().startswith("ble://"):
            addr = addr[6:]

        device_name: str | None = None
        if not addr:
            found = await scanner(self._scan_timeout)
            candidates = []
            if isinstance(found, dict):
                entries = found.values()
            else:
                entries = [(d, None) for d in (found or [])]
            for entry in entries:
                if isinstance(entry, tuple) and len(entry) == 2:
                    dev, adv = entry
                else:
                    dev, adv = entry, None
                name = (
                    getattr(dev, "name", None)
                    or (getattr(adv, "local_name", None) if adv is not None else None)
                    or ""
                )
                d_addr = getattr(dev, "address", None) or ""
                if adv is not None:
                    raw_uuids = getattr(adv, "service_uuids", None) or []
                else:
                    meta = getattr(dev, "metadata", None) or {}
                    raw_uuids = meta.get("uuids") or []
                uuids = {str(u).lower() for u in raw_uuids}
                if is_obd_adapter_name(name) or bool(uuids & _KNOWN_BLE_SERVICE_UUIDS):
                    candidates.append((name, d_addr))
            if not candidates:
                raise TransportError(
                    "No BLE OBD-II adapters found. Pass an explicit address/UUID or verify Bluetooth permissions."
                )
            device_name, addr = candidates[0]
            self.target = addr

        client = client_factory(addr)
        await client.connect()
        try:
            services = getattr(client, "services", None)
            if services is None and hasattr(client, "get_services"):
                services = await client.get_services()
            profile_name, notify_uuid, write_uuid, write_no_resp = select_ble_characteristics(services)

            self._prompt_event = asyncio.Event()
            self._buf.clear()
            await client.start_notify(notify_uuid, self._on_notify)
        except Exception:
            try:
                await client.disconnect()
            except Exception:
                pass
            raise

        self._client = client
        self._profile_name = profile_name
        self._notify_uuid = notify_uuid
        self._write_uuid = write_uuid
        self._write_no_resp = write_no_resp
        self._connected = True
        return {
            "transport": self.name,
            "address": addr,
            "name": device_name,
            "gatt_profile": profile_name,
            "notify_uuid": notify_uuid,
            "write_uuid": write_uuid,
        }

    async def _send_async(self, command: str, timeout: float) -> list[str]:
        if self._client is None or self._write_uuid is None or self._prompt_event is None:
            raise TransportError("BLE adapter is not connected")
        self._buf.clear()
        self._prompt_event.clear()
        payload = (command if command.endswith("\r") else command + "\r").encode("ascii")
        # Chunk to 20 bytes for maximum BLE MTU compatibility
        for i in range(0, len(payload), 20):
            chunk = payload[i : i + 20]
            await self._client.write_gatt_char(
                self._write_uuid,
                chunk,
                response=not self._write_no_resp,
            )
        try:
            await asyncio.wait_for(self._prompt_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        raw = bytes(self._buf).decode("ascii", errors="replace").replace("\r", "\n")
        return [ln.strip() for ln in raw.splitlines() if ln.strip() and ln.strip() != ">"]

    async def _disconnect_async(self) -> None:
        if self._client is not None:
            if self._notify_uuid:
                try:
                    await self._client.stop_notify(self._notify_uuid)
                except Exception:
                    pass
            try:
                await self._client.disconnect()
            except Exception:
                pass
            self._client = None
        self._connected = False
        self._notify_uuid = None
        self._write_uuid = None

    def _shutdown_loop(self) -> None:
        if self._loop is not None and self._loop.is_running():
            try:
                self._run_coro(self._disconnect_async(), timeout=5.0)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=2.0)
            self._loop_thread = None
        if self._loop is not None:
            try:
                if not self._loop.is_closed():
                    self._loop.close()
            except Exception:
                pass
            self._loop = None
        self._connected = False

    def connect(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_bleak()
            try:
                return self._run_coro(self._connect_async(), timeout=self._scan_timeout + 15.0)
            except TransportError:
                self._shutdown_loop()
                raise
            except Exception as exc:
                self._shutdown_loop()
                raise TransportError(f"BLE connection failed: {exc}") from exc

    def disconnect(self) -> None:
        with self._lock:
            self._shutdown_loop()

    def is_connected(self) -> bool:
        if not self._connected or self._client is None:
            return False
        return bool(getattr(self._client, "is_connected", True))

    def send(self, command: str, timeout: float = 3.0) -> list[str]:
        with self._lock:
            if not self.is_connected():
                raise TransportError("BLE adapter is not connected")
            try:
                return self._run_coro(self._send_async(command, timeout), timeout=timeout + 3.0)
            except TransportError:
                raise
            except Exception as exc:
                raise TransportError(f"BLE send failed: {exc}") from exc


def _parse_serial_target(target: str, explicit_baud: int | None = None) -> tuple[str, int | None]:
    tgt = target.strip()
    if "@" in tgt:
        port, baud_str = tgt.rsplit("@", 1)
        if baud_str.strip().isdigit():
            return port.strip(), int(baud_str.strip()) if explicit_baud is None else explicit_baud
    return tgt, explicit_baud


class SerialTransport(BaseTransport):
    """Cross-platform pyserial transport with auto-baudrate negotiation."""

    name = "serial"
    AUTO_BAUDRATES: tuple[int, ...] = (115200, 38400, 500000, 9600, 230400)

    def __init__(
        self,
        target: str,
        baudrate: int | None = None,
        *,
        _serial_factory: Callable[..., Any] | None = None,
    ) -> None:
        port, parsed_baud = _parse_serial_target(target, explicit_baud=baudrate)
        self.target = port
        self.baudrate: int | None = parsed_baud
        self._serial_factory = _serial_factory
        self._ser: Any = None
        self._lock = threading.Lock()

    def _open_port(self, baudrate: int) -> Any:
        factory = self._serial_factory
        if factory is None:
            import serial

            factory = serial.Serial
        return factory(
            port=self.target,
            baudrate=baudrate,
            timeout=0.2,
            write_timeout=2.0,
        )

    def _probe_baudrate(self, ser: Any) -> bool:
        for probe_cmd in (b"ATI\r", b"ATZ\r"):
            try:
                ser.reset_input_buffer()
                ser.write(probe_cmd)
                ser.flush()
                buf = bytearray()
                deadline = time.monotonic() + 0.8
                while time.monotonic() < deadline:
                    chunk = ser.read(512)
                    if chunk:
                        buf.extend(chunk)
                        if b">" in buf:
                            break
                text = buf.decode("ascii", errors="ignore").upper()
                if any(tok in text for tok in ("ELM", "STN", "OBD", "OK")):
                    return True
            except Exception:
                continue
        return False

    def connect(self) -> dict[str, Any]:
        with self._lock:
            self.disconnect()
            if self.baudrate is not None:
                try:
                    self._ser = self._open_port(self.baudrate)
                except Exception as exc:
                    raise TransportError(
                        f"Failed to open serial port {self.target} @ {self.baudrate}: {exc}"
                    ) from exc
                return {"transport": self.name, "port": self.target, "baudrate": self.baudrate}

            last_exc: Exception | None = None
            for baud in self.AUTO_BAUDRATES:
                ser = None
                try:
                    ser = self._open_port(baud)
                    if self._probe_baudrate(ser):
                        self._ser = ser
                        self.baudrate = baud
                        return {
                            "transport": self.name,
                            "port": self.target,
                            "baudrate": baud,
                            "auto_baudrate": True,
                        }
                    ser.close()
                except Exception as exc:
                    last_exc = exc
                    if ser is not None:
                        try:
                            ser.close()
                        except Exception:
                            pass

            # Fallback to classic 38400 so caller gets standard ELM init diagnostics
            try:
                self._ser = self._open_port(38400)
                self.baudrate = 38400
                return {
                    "transport": self.name,
                    "port": self.target,
                    "baudrate": 38400,
                    "auto_baudrate": False,
                }
            except Exception as exc:
                raise TransportError(
                    f"Failed to open serial port {self.target}: {last_exc or exc}"
                ) from exc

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
        self.host, self.port = self._parse_host_port()
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()

    def _parse_host_port(self) -> tuple[str, int]:
        tgt = (self.target or "192.168.0.10:35000").strip()
        for prefix in ("socket://", "tcp://"):
            if tgt.lower().startswith(prefix):
                tgt = tgt[len(prefix) :]
        if tgt.startswith("["):
            end_idx = tgt.find("]")
            if end_idx != -1:
                host = tgt[1:end_idx].strip()
                rest = tgt[end_idx + 1 :].strip()
                port = int(rest[1:].strip()) if rest.startswith(":") and rest[1:].strip().isdigit() else 35000
                return host, port
        if ":" in tgt:
            host, port_str = tgt.rsplit(":", 1)
            return host.strip().strip("[]"), int(port_str.strip())
        return tgt.strip("[]"), 35000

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
    """Offline simulator modeled on a 2012 Chrysler 200 3.6L Pentastar V6.

    Supports target='stn' (simulated OBDLink/STN adapter with MS-CAN/SW-CAN) and
    target='clone_v21' (simulated cheap ELM327 v2.1 clone rejecting ATAL).
    """

    name = "mock"

    def __init__(self, target: str | None = "2012-chrysler-200") -> None:
        self.target = target or "2012-chrysler-200"
        self._connected = False
        self._tick = 0
        self._stored_dtcs: list[tuple[int, int]] = [(0x04, 0x20)]  # P0420
        self._distance_since_clear = 23262
        self._rpm_override: float | None = None
        self._speed_override: int | None = None
        self._coolant_override: float | None = None
        self._voltage_override: float | None = None
        self._evap_vp_override: float | None = None
        self._fuel_rail_pressure_override: float | None = None
        self._nrc_map: dict[str, int] = {}
        self._fail_on_command: dict[str, Exception] = {}
        self._active_session: str | None = None
        self._active_io_cmd: str | None = None
        self._routine_polls: int = 0
        self._routine_polls_until_done: int = 2
        self._tx_header = "7DF"
        self._can_priority = "18"
        self._rx_filter: str | None = None
        self._sent_commands: list[str] = []

    def set_rpm_override(self, rpm: float | None) -> None:
        """Override simulated RPM (e.g. 0.0 to simulate a stall in tests)."""
        self._rpm_override = rpm

    def set_speed_override(self, kmh: int | None) -> None:
        """Override simulated vehicle speed in km/h (negative value simulates NO DATA)."""
        self._speed_override = kmh

    def set_coolant_override(self, temp_c: float | None) -> None:
        """Override simulated coolant temperature in C."""
        self._coolant_override = temp_c

    def set_voltage_override(self, voltage_v: float | None) -> None:
        """Override simulated module voltage in V."""
        self._voltage_override = voltage_v

    def set_evap_vp_override(self, pa: float | None) -> None:
        """Override simulated EVAP vapor pressure in Pa (None restores default)."""
        self._evap_vp_override = pa

    def set_fuel_rail_pressure_override(self, kpa: float | None) -> None:
        """Override simulated fuel rail gauge pressure (PID 0x23) in kPa."""
        self._fuel_rail_pressure_override = kpa

    def set_nrc_map(self, nrc_map: dict[str, int]) -> None:
        """Map compact uppercase hex commands to NRC bytes (e.g. {'2F010200': 0x31})."""
        self._nrc_map = {k.strip().upper().replace(" ", ""): int(v) for k, v in nrc_map.items()}

    def set_fail_on_command(self, cmd: str, exc: Exception) -> None:
        """Raise an exception when the given compact command is sent (for cleanup tests)."""
        self._fail_on_command[cmd.strip().upper().replace(" ", "")] = exc

    def set_routine_polls_until_done(self, polls: int) -> None:
        """Configure how many 31 03 status polls occur before reporting completed (0x01)."""
        self._routine_polls_until_done = max(1, int(polls))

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
        self._sent_commands.append(cmd)
        self._tick += 1

        is_stn = self.target == "stn"
        is_clone_v21 = self.target == "clone_v21"

        if cmd in self._fail_on_command:
            exc = self._fail_on_command.pop(cmd)
            raise exc

        if cmd in self._nrc_map:
            nrc = self._nrc_map[cmd]
            svc = int(cmd[:2], 16)
            return self._frame_single("7E8", [0x7F, svc, nrc])

        if cmd == "ATZ":
            self._tx_header = "7DF"
            self._can_priority = "18"
            self._rx_filter = None
            self._active_session = None
            self._active_io_cmd = None
            if is_stn:
                return ["ELM327 v1.4b"]
            if is_clone_v21:
                return ["ELM327 v2.1"]
            return ["ELM327 v1.5"]
        if cmd == "ATI":
            if is_stn:
                return ["ELM327 v1.4b"]
            if is_clone_v21:
                return ["ELM327 v2.1"]
            return ["ELM327 v1.5"]
        if cmd == "STI":
            return ["STN2255 v5.6.5"] if is_stn else ["?"]
        if cmd == "AT@1":
            return ["OBDLink MX+ (Simulated)"] if is_stn else ["OBDII to RS232 Interpreter"]
        if cmd == "ATAL":
            return ["?"] if is_clone_v21 else ["OK"]
        if cmd.startswith("STP"):
            return ["OK"] if is_stn else ["?"]
        if cmd in ("ATE0", "ATL0", "ATS1", "ATH1", "ATH0", "ATSP0"):
            return ["OK"]
        if cmd.startswith("ATSH"):
            self._tx_header = cmd[4:]
            return ["OK"]
        if cmd.startswith("ATCP"):
            self._can_priority = cmd[4:]
            return ["OK"]
        if cmd.startswith("ATCRA"):
            self._rx_filter = cmd[5:] or None
            return ["OK"]
        if cmd == "ATRV":
            if self._voltage_override is not None:
                return [f"{self._voltage_override:.1f}V"]
            return ["14.2V"]
        if cmd == "ATDP":
            return ["AUTO, ISO 15765-4 (CAN 11/500)"]

        # Bidirectional session control, TesterPresent, IO Control (2F/30), Routine Control (31)
        if cmd in ("1092", "1003", "1081", "1001"):
            sub = int(cmd[2:], 16)
            if sub in (0x81, 0x01):
                self._active_session = None
                self._active_io_cmd = None
            else:
                self._active_session = cmd
            return self._frame_single("7E8", [0x50, sub])
        if cmd in ("3E", "3E00"):
            return self._frame_single("7E8", [0x7E, 0x00] if cmd == "3E00" else [0x7E])
        if cmd.startswith("2F") and len(cmd) >= 8:
            did_hi = int(cmd[2:4], 16)
            did_lo = int(cmd[4:6], 16)
            ctrl = int(cmd[6:8], 16)
            if ctrl == 0x00:
                self._active_io_cmd = None
            else:
                self._active_io_cmd = cmd
            return self._frame_single("7E8", [0x6F, did_hi, did_lo, ctrl])
        if cmd.startswith("30") and len(cmd) >= 6:
            lid = int(cmd[2:4], 16)
            ctrl = int(cmd[4:6], 16)
            if ctrl in (0x00, 0x01):
                self._active_io_cmd = None
            else:
                self._active_io_cmd = cmd
            return self._frame_single("7E8", [0x70, lid, ctrl])
        if cmd.startswith("31") and len(cmd) >= 8:
            sub = int(cmd[2:4], 16)
            rid_hi = int(cmd[4:6], 16)
            rid_lo = int(cmd[6:8], 16)
            if sub == 0x01:
                self._routine_polls = 0
                return self._frame_single("7E8", [0x71, 0x01, rid_hi, rid_lo, 0x00])
            if sub == 0x03:
                self._routine_polls += 1
                done = 0x01 if self._routine_polls >= self._routine_polls_until_done else 0x00
                return self._frame_single("7E8", [0x71, 0x03, rid_hi, rid_lo, done])
            if sub == 0x02:
                return self._frame_single("7E8", [0x71, 0x02, rid_hi, rid_lo, 0x00])

        # Enhanced diagnostics (KWP2000 Service 18, UDS Service 19/22)
        if cmd == "1800FF00":
            if self._tx_header == "7E0":
                if self._stored_dtcs:
                    body = [0x58, len(self._stored_dtcs)]
                    for b1, b2 in self._stored_dtcs:
                        body.extend([b1, b2, 0x60])
                    return self._frame_single("7E8", body)
                return self._frame_single("7E8", [0x58, 0x00])
            return ["NO DATA"]
        if cmd == "1902FF":
            if self._tx_header == "7E0":
                return self._frame_single("7E8", [0x7F, 0x19, 0x11])
            return ["NO DATA"]
        if cmd == "22F405":
            if self._tx_header in ("7E0", "7DF"):
                return self._frame_single("7E8", [0x62, 0xF4, 0x05, 0x6F])
            return ["NO DATA"]
        if cmd == "2100":
            return ["NO DATA"]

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
            vin = list(b"1C3CCBBG0CN000001")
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

        # Mode 01 PID 01 MIL & readiness
        if cmd == "0101":
            cnt = len(self._stored_dtcs)
            return self._frame_single("7E8", [0x41, 0x01, cnt, 0x07, 0xE5, 0x00])

        # Mode 01 live sensors with oscillating O2 sensors
        t = self._tick * 0.4
        b1s1_v = int(max(0.05, min(0.90, 0.45 + 0.38 * math.sin(t))) * 200)
        b1s2_v = int(max(0.05, min(0.90, 0.48 + 0.30 * math.sin(t - 0.6))) * 200)
        b2s1_v = int(max(0.05, min(0.90, 0.45 + 0.38 * math.sin(t + 0.4))) * 200)
        b2s2_v = int(max(0.45, min(0.75, 0.62 + 0.04 * math.sin(t * 0.5))) * 200)
        rpm_val = (755 + 15 * math.sin(t * 0.3)) if self._rpm_override is None else max(0.0, self._rpm_override)
        rpm_raw = int(rpm_val * 4)

        if cmd == "010D" and self._speed_override is not None and self._speed_override < 0:
            return ["NO DATA"]
        speed_byte = (
            max(0, min(255, int(self._speed_override)))
            if self._speed_override is not None
            else 0
        )
        coolant_byte = (
            max(0, min(255, int(round(self._coolant_override + 40))))
            if self._coolant_override is not None
            else 111
        )
        if self._voltage_override is not None:
            v_mv = max(0, min(65535, int(round(self._voltage_override * 1000))))
            volt_bytes = [(v_mv >> 8) & 0xFF, v_mv & 0xFF]
        else:
            volt_bytes = [0x39, 0x1F]
        if self._evap_vp_override is not None:
            evap_raw = max(-32768, min(32767, int(round(self._evap_vp_override * 4.0))))
            evap_bytes = list(evap_raw.to_bytes(2, "big", signed=True))
        elif self._active_io_cmd is not None:
            evap_raw = int(round(-1500.0 * 4.0))
            evap_bytes = list(evap_raw.to_bytes(2, "big", signed=True))
        else:
            evap_bytes = [0xFF, 0xF0]
        if self._fuel_rail_pressure_override is not None:
            frp_raw = max(0, min(65535, int(round(self._fuel_rail_pressure_override / 10.0))))
            frp_bytes = [(frp_raw >> 8) & 0xFF, frp_raw & 0xFF]
        else:
            frp_bytes = [0x00, 0x26]  # 380 kPa
        frp_rel_raw = int(round(300.0 / 0.079))
        frp_rel_bytes = [(frp_rel_raw >> 8) & 0xFF, frp_rel_raw & 0xFF]

        m01: dict[str, list[int]] = {
            "0103": [0x02, 0x02],
            "0104": [79],
            "0105": [coolant_byte],
            "0106": [124],
            "0107": [135],
            "0108": [126],
            "0109": [134],
            "010B": [35],
            "010C": [(rpm_raw >> 8) & 0xFF, rpm_raw & 0xFF],
            "010D": [speed_byte],
            "010E": [149],
            "010F": [54],
            "0111": [31],
            "0112": [0x04],
            "0113": [0x33],
            "0114": [b1s1_v, 127],
            "0115": [b1s2_v, 0xFF],
            "0118": [b2s1_v, 124],
            "0119": [b2s2_v, 0xFF],
            "011C": [0x03],
            "011F": [0x01, 0xD2],
            "0121": [0x00, 0xC1],
            "0122": frp_rel_bytes,
            "0123": frp_bytes,
            "012E": [72],
            "012F": [91],
            "0130": [255],
            "0131": [(self._distance_since_clear >> 8) & 0xFF, self._distance_since_clear & 0xFF],
            "0132": evap_bytes,
            "0133": [98],
            "013C": [0x15, 0x18],
            "013D": [0x15, 0x18],
            "0142": volt_bytes,
            "0143": [58],
            "0144": [0x80, 0x00],
            "0145": [6],
            "0146": [47],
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
                0x05: [129],
                0x06: [130],
                0x07: [136],
                0x0B: [62],
                0x0C: [0x22, 0x60],
                0x0D: [88],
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
            rec = [0x46, 0x21, 0x80, 0x05, 0x03, 0x20, 0x00, 0x00, 0x04, 0x00]
            return self._frame_multi("7E8", rec)
        if cmd == "0622":
            rec = [0x46, 0x22, 0x80, 0x05, 0x08, 0x50, 0x00, 0x00, 0x04, 0x00]
            return self._frame_multi("7E8", rec)

        return ["NO DATA"]


def discover_serial_ports() -> list[dict[str, Any]]:
    """List USB/serial ports cross-platform using pyserial comports()."""
    try:
        from serial.tools import list_ports
    except ImportError:
        dev = Path("/dev")
        if not dev.exists():
            return []
        ports: list[dict[str, Any]] = []
        for pattern in ("cu.*", "ttyUSB*", "ttyACM*"):
            for p in sorted(dev.glob(pattern)):
                name = str(p)
                if "debug-console" in name or "Bluetooth-Incoming-Port" in name:
                    continue
                ports.append({
                    "port": name,
                    "description": name,
                    "manufacturer": None,
                    "vid": None,
                    "pid": None,
                    "is_obd_candidate": any(t in name.upper() for t in _SERIAL_CANDIDATE_TOKENS),
                })
        return ports

    results: list[dict[str, Any]] = []
    for info in sorted(list_ports.comports(), key=lambda x: x.device):
        port = info.device
        if "debug-console" in port or "Bluetooth-Incoming-Port" in port:
            continue
        desc = info.description or ""
        mfg = info.manufacturer or ""
        haystack = f"{port} {desc} {mfg}".upper()
        results.append({
            "port": port,
            "description": desc,
            "manufacturer": mfg or None,
            "vid": f"0x{info.vid:04X}" if info.vid is not None else None,
            "pid": f"0x{info.pid:04X}" if info.pid is not None else None,
            "is_obd_candidate": any(tok in haystack for tok in _SERIAL_CANDIDATE_TOKENS),
        })
    return results


def discover_ble_adapters(timeout: float = 2.5) -> dict[str, Any]:
    """Scan for nearby BLE OBD-II adapters via optional `bleak` dependency."""
    try:
        from bleak import BleakScanner
    except ImportError:
        return {
            "available": False,
            "reason": "bleak not installed (run: uv sync --extra ble)",
            "devices": [],
        }

    async def _scan() -> list[dict[str, Any]]:
        found = await BleakScanner.discover(timeout=timeout, return_adv=True)
        items: list[dict[str, Any]] = []
        for _key, pair in found.items():
            dev, adv = pair
            name = getattr(dev, "name", None) or getattr(adv, "local_name", None) or ""
            addr = getattr(dev, "address", "") or ""
            rssi = getattr(adv, "rssi", None)
            uuids = {str(u).lower() for u in (getattr(adv, "service_uuids", None) or [])}
            is_obd = is_obd_adapter_name(name) or bool(uuids & _KNOWN_BLE_SERVICE_UUIDS)
            items.append({
                "name": name,
                "address": addr,
                "rssi": rssi,
                "is_obd_candidate": is_obd,
            })
        items.sort(key=lambda d: (not d["is_obd_candidate"], -(d["rssi"] or -999)))
        return items

    try:
        loop = asyncio.new_event_loop()
        try:
            devices = loop.run_until_complete(_scan())
        finally:
            loop.close()
        return {"available": True, "devices": devices}
    except Exception as exc:
        log.warning("BLE discovery failed: %s", exc)
        return {"available": False, "reason": str(exc), "devices": []}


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


def create_transport(
    transport: str = "auto",
    target: str | None = None,
    baudrate: int | None = None,
) -> BaseTransport:
    mode = (transport or "auto").strip().lower()
    if mode == "auto" and not target:
        env_transport = os.environ.get("OBD2_TRANSPORT")
        env_target = os.environ.get("OBD2_TARGET")
        env_baud = os.environ.get("OBD2_BAUDRATE")
        if env_transport:
            mode = env_transport.strip().lower()
            target = env_target or None
            if baudrate is None and env_baud and env_baud.isdigit():
                baudrate = int(env_baud)
        else:
            saved = load_saved_adapter_config()
            if saved:
                mode = str(saved["transport"]).strip().lower()
                target = saved.get("target")
                if baudrate is None and saved.get("baudrate") is not None:
                    baudrate = int(saved["baudrate"])
            else:
                serial_candidates = [p for p in discover_serial_ports() if p.get("is_obd_candidate")]
                if serial_candidates:
                    return SerialTransport(target=serial_candidates[0]["port"], baudrate=baudrate)
                if sys.platform == "darwin":
                    paired = list_paired_bluetooth_adapters()
                    if any(d.get("is_obd_candidate") for d in paired):
                        return MacOSRFCOMMTransport()
                ble_info = discover_ble_adapters(timeout=2.0)
                if ble_info.get("available"):
                    ble_candidates = [d for d in ble_info.get("devices", []) if d.get("is_obd_candidate")]
                    if ble_candidates:
                        return BLETransport(target=ble_candidates[0]["address"])
                if sys.platform == "darwin":
                    return MacOSRFCOMMTransport()
                raise TransportError(
                    "No OBD-II adapter auto-detected. Specify transport ('macos_rfcomm', 'ble', 'serial', 'tcp', or 'mock') and target."
                )

    if mode == "auto" and target:
        inferred = infer_transport_from_target(target)
        if inferred is None:
            raise TransportError(
                f"Could not infer transport from target {target!r}. Specify transport explicitly: macos_rfcomm, ble, serial, tcp, or mock."
            )
        mode = inferred

    if mode == "macos_rfcomm":
        return MacOSRFCOMMTransport(target=target)
    if mode == "ble":
        return BLETransport(target=target)
    if mode == "serial":
        if not target:
            ports = discover_serial_ports()
            if not ports:
                raise TransportError("No serial port specified and none auto-detected.")
            candidates = [p for p in ports if p.get("is_obd_candidate")]
            target = (candidates or ports)[0]["port"]
        return SerialTransport(target=target, baudrate=baudrate)
    if mode == "tcp":
        return TCPTransport(target=target or "192.168.0.10:35000")
    if mode == "mock":
        return MockTransport(target=target)
    raise TransportError(
        f"Unsupported transport: {transport!r}. Use auto, macos_rfcomm, ble, serial, tcp, or mock."
    )
