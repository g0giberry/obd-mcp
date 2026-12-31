# Android Companion Logger & SQLite Sync Specification (v0.4 — Planned)

This specification defines the optional, read-only Android companion logger and its idempotent SQLite sync workflow into `obd2-mcp`.

For multi-adapter transports, chipset capability detection, and dual-bus CAN switching (shipped), see [`docs/specs/adapters-and-buses-spec.md`](adapters-and-buses-spec.md).

## Goals
- Capture long or intermittent drives (e.g., cold-start or post-refuel stalls) headlessly without bringing a laptop into the vehicle.
- Sync captured drives directly into the local `obd2-mcp` SQLite history database (`~/.local/share/obd2-mcp/history.db`) for analysis and before/after repair comparisons.

## Operating Modes (Mutually Exclusive)
Because ELM327 Bluetooth/BLE adapters support only one active client at a time, the companion app operates in two mutually exclusive modes (**Live Bridge** pauses **Headless Logger**):

### 1. Headless Drive Logger & SQLite Sync
- **Storage compatibility:** Uses the same logical session model (`sessions` + `trace_samples`) as `src/obd2_mcp/storage.py`, with an optional unique `external_uid` column for idempotent sync so re-importing the same drive never creates duplicate rows.
- **Sync workflow:**
  1. Import command / MCP tool validates the incoming SQLite file or export bundle schema.
  2. Deduplicates records by `external_uid` (falling back to `(vin, created_at, kind)` when `external_uid` is absent).
  3. Matches each session against `ProfileRegistry` to attach the relevant vehicle profile context.
  4. Writes validated sessions and trace samples into `~/.local/share/obd2-mcp/history.db` (or `$OBD2_DB_PATH`).

### 2. Live Read-Only BT/BLE-to-TCP Relay Bridge
- **Loopback by default (`127.0.0.1:35000`):** Primary workflow uses `adb forward tcp:35000 tcp:35000` over USB/local tunnel. Any Wi-Fi/LAN binding must require explicit user opt-in, a VPN/SSH tunnel (e.g., WireGuard/Tailscale) or authenticated TLS/token framing *(requires a matching `TCPTransport` extension in `src/obd2_mcp/transports.py`)*, a single-client exclusive lock, a persistent Android foreground notification displaying the connected client IP with a one-tap **Kill Switch**, and an automatic idle disconnect timeout (default 5 min).
- **Strictly read-only allowlist (no write toggle in v0.4):** Enforcement lives on the phone using an **allowlist** (never a naive prefix denylist, which can be bypassed via `ATCAF0` raw framing or `STPX`):
  - Allowed `AT`/`ST` commands: `ATZ`, `ATI`, `AT@1`, `ATE0`, `ATL0`, `ATS1`, `ATH1`, `ATAL`, `ATSP0`, `ATDP`, `ATRV`, `ATSH`, `ATCP`, `ATCRA`, `STI`, `STP 53`, `STP 61` (explicitly rejecting `ATCAF0`, `ATBI`, `ATMA`, `ATMT`, `STPX`, etc.).
  - Allowed OBD/UDS/KWP/SSM request prefixes: `01`, `02`, `03`, `06`, `07`, `09`, `0A`, `18`, `19`, `21`, `22`, `A8` (rejecting `04`, `10`, `11`, `14`, `27`, `28`, `2E`, `2F`, `30`, `31`, `34`, `36`, `37`, `3B`, `3D`, `85`, `B8` with an error token + `>`).
- **Defense in depth:** Per [`docs/specs/bidirectional-safety-spec.md`](bidirectional-safety-spec.md), `ActuatorGuard` independently refuses bidirectional actuation over non-loopback `tcp` transports.

## Pin 16 Power & Auto-Sleep Operational Note
- OBD-II Pin 16 (`+12V`) is unswitched on most vehicles, so always-on adapters (e.g., Veepeak VP11 and generic ELM327 clones drawing ~30–100+ mA) should be unplugged when parked.
- For leave-in headless logging, recommend hardware auto-sleep adapters (e.g., OBDLink MX+/CX/LX or vLinker MC+/BM+ with ~1–3 mA sleep draw).
- **Link teardown requirement:** Even auto-sleep ("BatterySaver") adapters will **not** enter sleep while an app holds an active RFCOMM/GATT connection or keeps polling. Both Headless Logger and Live Bridge modes must detect ignition-off (sustained `NO DATA`/`BUS INIT` or `< 12.6 V` with `RPM == 0`) or idle timeout and **cleanly disconnect BT/BLE** so the adapter sleeps.

## Read-Only Safety & Privacy Boundaries
- **Strictly read-only:** Neither mode performs DTC clearing (Mode `04`), raw write commands, diagnostic session changes (`10`), or bidirectional actuator control.
- **Privacy compliance:** Local history stays on-device; any exported or shared fixtures committed to the repository must pass the VIN/MAC privacy guard defined in [`docs/specs/privacy-and-pii-guard-spec.md`](privacy-and-pii-guard-spec.md).
