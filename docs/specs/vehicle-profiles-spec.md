# Vehicle Profiles Specification (`schema_version: "1.0"`)

Vehicle profiles let `obd2-mcp` adapt to any make, model, year, or engine using declarative, composable JSON files validated against [`profiles/schema.json`](../../profiles/schema.json).

![Layered Vehicle Profiles, Matching, and Cal-ID Gating](../diagrams/profile-inheritance-and-matching.drawio.svg)

## Layered Architecture (Traits → Make Packs → Vehicle Packs)
1. **Trait Packs (`kind: "trait"`, `profiles/traits/`):** Reusable protocol and capability building blocks (e.g., `trait-can-11bit`, `trait-can-29bit`, `trait-uds-can`, `trait-kwp2000-can`, `trait-ssm-can`, `trait-wideband-af`). Traits are never matched directly against a vehicle VIN.
2. **Make Packs (`kind: "make"`, `profiles/makes/`):** OEM-level defaults matching broadly by WMI prefixes (e.g., `make-chrysler`, `make-subaru`, `make-ford`, `make-gm`, `make-toyota`, `make-honda`). Compose one or more `traits` and define typical ECU headers, common OEM DTC overrides, watch presets, and experimental candidate PIDs.
3. **Vehicle Packs (`kind: "vehicle"`, default):** Model/year/engine/calibration-specific profiles (e.g., `chrysler-200-2012-3.6l-pentastar`, `subaru-impreza-2009-2.5i-ej253`). Set `"extends": "make-<brand>"` to inherit OEM defaults and layer on vehicle-specific quirks, verified Cal ID PIDs, and known issues.
   - **Donor-year policy:** Vehicle profiles keep the live-tested donor car's exact model year in `id`, filename, and `years` rather than guessing unverified generation spans. This prevents mid-generation refresh assumptions (protocol swaps, calibration shifts, sensor changes) while still allowing sibling years to match safely via `vin_prefixes` with lower `match_confidence`.

## Inheritance & Merge Rules
Resolution order in `ProfileRegistry._resolve_profile()` (cycle-checked, max depth `3`):
1. `extends` parent (already resolved)
2. Own `traits` (in declared order)
3. Own profile fields

Merge behavior:
- **Dicts (`ecus`, `dtc_overrides`, `watch_presets`):** deep-merged per key; overlay wins. On non-trait profiles, any headerless ECU stub inherited from a trait is dropped after resolution.
- **`quirks`:** deep-merged; `notes` lists are concatenated and deduped in order.
- **Keyed lists (`enhanced_pids`, `actuators`):** merged by `id`; overlay replaces matching `id` (so a vehicle pack can promote an `"experimental"` make-pack PID to `"verified"`).
- **Unkeyed list (`known_issues`):** overlay items are prepended (deduped by `symptom`).
- **`match`:** **never inherited** from parent profiles, preventing child vehicle profiles from accidentally inheriting broad 3-char WMI prefixes.

## Discovery & Override Precedence
`ProfileRegistry` loads all `*.json` files (excluding `schema.json` and filenames starting with `_`) from:
1. `<repo>/profiles/` (bundled traits, make packs, and vehicle profiles)
2. `~/.config/obd2-mcp/profiles/` (or `$OBD2_PROFILES_DIR` if set) — local overrides win when two profiles share the same `id`.

## Matching Precedence
`match_vehicle()` skips `kind == "trait"` profiles and applies:
1. **Protocol filtering:** When a live bus protocol is supplied and a candidate profile defines `match.protocols`, mismatched protocols are disqualified (empty, `AUTO`, `UNKNOWN`, and `?` protocol strings are ignored, and leading `"AUTO,"` / `"AUTO "` from ELM327 `ATDP` output is stripped before comparison). A matching `match.protocols` entry adds a `+2` tiebreaker once identity score > 0.
2. **Identity & specificity scoring:**
   - **`cal_id` exact match** (`+100`)
   - **Longest `vin_prefixes` match** (`+50 + len(prefix)`) and/or **`vin_regex` match** (`+45`)
   - **`ecu_names` exact match** (`+10`)
   - **VIN model-year match** (`+15` when identity score > 0 and VIN position-10 model year falls inside `years`)
   - **Vehicle specificity bonus** (`+5` whenever identity score > 0 and `kind == "vehicle"`)
   - **Protocol match tiebreaker** (`+2` when identity score > 0 and `match.protocols` matches)
3. **`match_confidence` tiers:** Attached to matched profiles (`_match_confidence` and `_match_details`) and exposed via `summarize_profile()` / `obd_vehicle_summary()`:
   - `exact_cal_id` — vehicle profile matched by exact Calibration ID
   - `exact_year_vin` — vehicle profile matched by VIN prefix/regex and VIN model year is in `years`
   - `sibling_vin_prefix` — vehicle profile matched by VIN prefix/regex, but VIN model year is missing or outside `years`
   - `ecu_name` — vehicle profile matched only by Mode 09 ECU name
   - `make_fallback` — matched an OEM Make Pack fallback (`kind == "make"`)

## Schema Sections
- **Identity:** `id`, `schema_version` (`"1.0"`), optional `kind` (`"trait" | "make" | "vehicle"`), optional `extends`, optional `traits`, `make`, `model`, `years`, `engine`, `platform`, `notes`.
- **`quirks`:** `o2_upstream` (`"narrowband" | "wideband" | "mixed"`), `can_id_bits` (`11 | 29`), `broadcast_header`, `mode09_ecu_name`, `notes`.
- **`match`:** `vin_prefixes`, `vin_regex`, `cal_ids`, `ecu_names`, `protocols`.
- **`ecus`:** Map of logical ECU keys to `{tx_header?, rx_header?, protocol?, extended_session_cmd?, default_session_cmd?, tester_present_cmd?, enhanced_dtc_cmd?, enhanced_pid_dialect?, requires_rx_filter?, probe_commands?, notes?}`.
- **`dtc_overrides`:** OEM/engine-specific DTC descriptions, `common_causes`, and `diagnostic_steps`.
- **`watch_presets`:** Named rolling-watch presets usable via `obd_start_watch(preset="...")`.
- **`enhanced_pids`:** Declarative read-only Mode `21`/`22`/SSM-over-CAN definitions supporting byte slicing (`byte_offset`, `byte_length`, `endianness`) **or** bit slicing (`bit_offset`, `bit_length`), `signed`, `scale`, `offset`, `unit`, `enum_map`, optional `verified_cal_ids`, and `status` (`"verified" | "experimental" | "planned"`). When `verified_cal_ids` is set on a `"verified"` entry and the connected vehicle's Cal IDs do not intersect it, `read_enhanced_pids()` downgrades the entry's effective status to `"experimental"` (skipped by default unless `include_experimental=True`).
- **`actuators` (v0.3):** Whitelisted bidirectional controls (`status`: `"verified" | "planned"`). Supports optional `tool` domain tags, `value_encoding` / `value_map` hex encoding for `{value}` placeholders, `engine_state` (including `koeo_crank`), pre-flight vs. mid-test `safety_bounds`, and mandatory per-ECU `verified_cal_ids` for live execution. `obd_save_vehicle_profile` refuses to save actuators marked `"verified"` and enforces the static per-field command allowlist (`2F`/`30`, `31 01`/`03`/`02`, non-programming `10`) and ABS/SRS/EPS ECU exclusions.
- **`known_issues`:** Symptom → suspects → recommended diagnostic checks.

## Onboarding a New Vehicle
- **Via MCP skill (`obd2-onboard-vehicle`):** Ask *"add the connected vehicle profile"*. The skill calls `obd_probe_vehicle_capabilities()`, reuses matching Trait & Make Packs, keeps the donor car's exact model year in `id`, filename, and `years`, records `verified_cal_ids` for live-verified enhanced PIDs, builds capability-matched presets, saves via `obd_save_vehicle_profile(scope="user")` (or `scope="repo"` when contributing), and verifies with `obd_vehicle_summary()` (including `matched_profile.match_confidence`).
- **Via OBDb importer:** Run `uv run obd2-import-obdb <signalset.json> -o <out.json> --id <id> --make <make> --model <model> --years <range> --extends make-<brand>`.
