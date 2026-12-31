# Android Companion Logger & SQLite Sync Specification (v0.4 — Planned)

This specification defines the optional, read-only Android companion logger and its idempotent SQLite sync workflow into `obd2-mcp`.

For multi-adapter transports, chipset capability detection, and dual-bus CAN switching (shipped), see [`docs/specs/adapters-and-buses-spec.md`](adapters-and-buses-spec.md).

## Goals
- Capture long or intermittent drives (e.g., cold-start or post-refuel stalls) headlessly without bringing a laptop into the vehicle.
- Sync captured drives directly into the local `obd2-mcp` SQLite history database (`~/.local/share/obd2-mcp/history.db`) for analysis and before/after repair comparisons.

## Storage Compatibility
- Uses the same logical session model (`sessions` + `trace_samples`) as `src/obd2_mcp/storage.py`.
- Adds an optional unique `external_uid` column for idempotent sync so re-importing the same drive never creates duplicate rows.

## Sync Workflow
1. Import command / MCP tool validates the incoming SQLite file or export bundle schema.
2. Deduplicates records by `external_uid` (falling back to `(vin, created_at, kind)` when `external_uid` is absent).
3. Matches each session against `ProfileRegistry` to attach the relevant vehicle profile context.
4. Writes validated sessions and trace samples into `~/.local/share/obd2-mcp/history.db` (or `$OBD2_DB_PATH`).

## Read-Only Safety & Privacy Boundaries
- **Strictly read-only:** The companion logger must never perform DTC clearing (Mode `04`), raw write commands, or bidirectional actuator control.
- **Privacy compliance:** Local history stays on-device; any exported or shared fixtures committed to the repository must pass the VIN/MAC privacy guard defined in [`docs/specs/privacy-and-pii-guard-spec.md`](privacy-and-pii-guard-spec.md).
