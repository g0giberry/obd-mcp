# Vehicle Profiles Specification (`schema_version: "1.0"`)

Vehicle profiles let `obd2-mcp` adapt to any make, model, year, or engine using declarative JSON files validated against [`profiles/schema.json`](../../profiles/schema.json).

## Discovery & Override Precedence
`ProfileRegistry` loads all `*.json` files (excluding `schema.json` and filenames starting with `_`) from:
1. `<repo>/profiles/` (bundled profiles)
2. `~/.config/obd2-mcp/profiles/` (or `$OBD2_PROFILES_DIR` if set) — local overrides win when two profiles share the same `id`.

## Matching Precedence
When `obd_vehicle_summary()` reads Mode 09 identity (`vin`, `cal_id`, `ecu_name`), `match_vehicle()` scores each profile:
1. **`cal_id` exact match** (`+100` — strongest signal for exact ECU software)
2. **`vin_prefixes` match** (`+50 + len(prefix)`) and/or **`vin_regex` match** (`+45`)
3. **`ecu_names` exact match** (`+10`)

The highest-scoring profile with score `> 0` is attached to `vehicle_summary()` under `matched_profile` and used to enrich DTC descriptions with `common_causes` and `diagnostic_steps`.

## Schema Sections
- **Identity (required):** `id` (unique kebab-case), `schema_version` (`"1.0"`), `make`, `model`, `years` (array of ints or `{min, max}`). Optional: `engine`, `platform`, `notes`.
- **`match`:** `vin_prefixes`, `vin_regex`, `cal_ids`, `ecu_names`, `protocols`.
- **`ecus`:** Map of logical ECU keys (`pcm`, `tcm`, etc.) to `{tx_header, rx_header, protocol, extended_session_cmd, default_session_cmd, tester_present_cmd, enhanced_dtc_cmd, notes}`.
- **`dtc_overrides`:** Make/engine-specific descriptions, `common_causes`, and `diagnostic_steps` keyed by DTC code (e.g. `"P0420"`).
- **`watch_presets`:** Named rolling-watch presets usable via `obd_start_watch(preset="...")`.
- **`enhanced_pids` (v0.2):** Declarative read-only Mode `21`/`22` definitions (`command`, `response_prefix`, `byte_offset`, `byte_length`, `signed`, `scale`, `offset`, `unit`, `status`: `"verified" | "experimental" | "planned"`).
- **`actuators` (v0.3):** Whitelisted bidirectional controls (`session_cmd`, `control_cmd_template`, `release_cmd`, `engine_state`, `max_duration_s`, `min_value`, `max_value`, `unit`, `status`: `"verified" | "planned"`).
- **`known_issues`:** Symptom → suspects → recommended diagnostic checks.

## Onboarding a New Vehicle
1. Run `obd_vehicle_summary()` to capture VIN, Cal ID, ECU name, protocol, and supported Mode 01 PIDs.
2. Copy `profiles/_template.json` to `profiles/<make>/<year>-<make>-<model>.json`.
3. Fill in identity, `match`, ECU headers (test read-only `ATSH <tx>` + enhanced DTC command if known), `watch_presets`, `dtc_overrides`, and `known_issues`.
4. Leave unverified `enhanced_pids` / `actuators` marked `"status": "planned"`.
5. Run `uv run pytest -v` to validate against `profiles/schema.json`.
