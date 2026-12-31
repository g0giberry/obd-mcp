---
name: obd2-onboard-vehicle
description: Standardized read-only workflow to onboard a newly connected vehicle into obd2-mcp as a layered Make Pack / Model Pack profile. Trigger whenever the user asks in plain language to "add this car", "add the connected vehicle profile", "onboard this vehicle", or "create a profile for my car".
---

# Onboard Connected Vehicle Profile

Follow this standardized 6-step **read-only** workflow whenever a user asks to add a connected vehicle to `obd2-mcp`.

## 1. Probe Live Capabilities (Read-Only)
Call `obd_probe_vehicle_capabilities()`. This safely gathers:
- Adapter protocol (`11-bit` vs `29-bit` CAN), voltage, and Mode 09 identity (`vin`, `cal_id`, `cvn`, `ecu_name`).
- Supported Mode 01 PIDs and Mode 06 MIDs.
- Detected capabilities (`o2_upstream_type`, `bank_count`, `can_id_bits`, `has_evap_vapor_pressure`, `has_maf`, `has_map`, `has_mode09_ecu_name`).
- Read-only enhanced dialect probes (`19 02 FF`, `18 00 FF 00`, `22 F1 90`, `21 00`, plus any make-pack probes).
- `recommended_watch_presets` filtered strictly to PIDs this car actually supports.
- Current `matched_profile` (may be a Make Pack such as `make-subaru`, `make-chrysler`, `make-honda`, etc.).

## 2. Identify Vehicle & Check Existing Packs
- Call `obd_list_profiles(include_traits=True)` to see available Trait Packs (`trait-can-11bit`, `trait-can-29bit`, `trait-uds-can`, `trait-kwp2000-can`, `trait-ssm-can`, `trait-wideband-af`) and Make Packs (`make-*`).
- Decode the VIN / Cal ID. Ask the user **only** if something cannot be determined from the scan (e.g., trim, manual vs. automatic when no TCM responds).

## 3. Reuse or Scaffold Traits & Make Pack
- If a matching `make-<brand>` pack already exists, set `"extends": "make-<brand>"` on the new vehicle profile so it inherits OEM headers, quirks, DTC overrides, and common watch presets automatically.
- If no Make Pack exists yet for this brand, consider saving a lightweight `kind: "make"` pack first using reusable `traits` (e.g. `["trait-can-29bit", "trait-uds-can"]`) so future vehicles of the same make onboard faster.

## 4. Test Read-Only Candidate Enhanced PIDs (Optional)
- If the Make Pack or dialect probe exposes candidate read-only enhanced PIDs, run `obd_read_enhanced_pids(include_experimental=True)`.
- Only mark an `enhanced_pids` entry `"status": "verified"` when it returned a clean positive response **and** cross-checks plausibly against a live reading (e.g., coolant temp or battery voltage), and record `verified_cal_ids` with the connected ECU's Cal ID(s) (especially for Cal-ID-sensitive raw RAM/SSM addresses). Keep everything else `"experimental"` or `"planned"`.
- **Never** mark any `actuators` entry `"status": "verified"` via onboarding (`obd_save_vehicle_profile` rejects this in code).
- **Never** run `obd_clear_dtcs` or send write commands during onboarding.

## 5. Save & Hot-Reload the Profile
Build the `"kind": "vehicle"` JSON with:
- Unique kebab-case `id` (`<make>-<model>-<year>-<engine>`), filename, and `years` reflecting the live donor car's exact model year rather than guessing unverified sibling years (sibling years sharing the same `vin_prefixes` will automatically match with `match_confidence: "sibling_vin_prefix"`).
- Narrow `match` rules (`vin_prefixes` of 6–8 chars, exact `cal_ids`, `ecu_names` if available, `protocols`).
- `ecus` with verified `tx_header`/`rx_header`, `protocol`, and `enhanced_dtc_cmd` only if the probe responded positively (otherwise document the `NO DATA`/NRC quirk in `notes`).
- `quirks` (e.g. `o2_upstream`, `can_id_bits`, `mode09_ecu_name`, `notes`).
- `watch_presets` built from `recommended_watch_presets` (every PID must resolve and be supported).
- Vehicle-specific `dtc_overrides` and `known_issues`.

Call `obd_save_vehicle_profile(profile=..., scope="user")` by default so everyday plugin users save cleanly into `~/.config/obd2-mcp/profiles/` and hot-reload immediately. Pass `scope="repo"` **only** when the user explicitly wants to commit the profile into the `obd2-mcp` repository.

## 6. Verify End-to-End
Call `obd_vehicle_summary(save_to_db=True)` and confirm `matched_profile.id` resolves to the newly saved profile, its `match_confidence` is as expected (e.g. `exact_cal_id` or `exact_year_vin`), and its `inheritance_chain` looks right. Summarize what was discovered, which quirks were recorded, and any active DTCs or Mode 06 findings.
