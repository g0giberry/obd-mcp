# Privacy & PII Guard Specification

Because `obd2-mcp` is a public repository where contributors and AI agents capture live OBD-II scans, personal vehicle identifiers—especially 17-character VINs and personal Bluetooth MAC addresses—must never be committed to source, profiles, tests, or docs.

## Detection Rules (`src/obd2_mcp/pii_guard.py`)
Pure Python standard library only (zero third-party dependencies) so the same scanner runs identically under plain `python3` in git hooks, in `pytest`, in GitHub Actions CI, and at runtime inside `ProfileRegistry.save_profile()`.

### 1. Real 17-Character VIN Detection
Flags tokens matching `(?<![A-Za-z0-9_])[A-HJ-NPR-Za-hj-npr-z0-9]{17}(?![A-Za-z0-9_])` (case-insensitive) when all of the following hold:
- At least 2 letters and at least 2 digits (filters out plain words and pure numeric IDs).
- Valid ISO 3779 model-year character at index 9 (`ABCDEFGHJKLMNPRSTVWXY123456789`).
- Either the 6-character serial suffix (`token[11:]`) is all digits **or** the ISO 3779 Mod-11 check digit at index 8 is valid.
- **Not** a synthetic placeholder:
  - Serial suffix `token[11:]` is 6 digits with value `<= 99` (e.g., `...000001`), equals `"123456"`, or consists of a single repeated digit (e.g., `000000`).
  - Contains a synthetic marker (`TEST`, `FAKE`, `MOCK`, `DEMO`, `EXAMP`, `UNKNOWN`, `DUMMY`, `SAMPLE`).

### 2. Multi-Frame ISO-TP Hex VIN Detection
Reassembles consecutive CAN-frame-like lines (`7E8 10 14 49 02 01 ...` + `7E8 21 ...` + `7E8 22 ...`, including 29-bit headers) containing Mode `09 02` (`49 02`) ASCII-hex VIN payloads, decodes printable ASCII, and runs the same `is_likely_real_vin()` check so hex-encoded real VINs in tests/fixtures cannot slip through.

### 3. Bluetooth MAC Address Detection
Flags consistent `XX:XX:XX:XX:XX:XX` or `XX-XX-XX-XX-XX-XX` addresses unless normalized uppercase value is in the standard dummy allowlist:
- `00:11:22:33:44:55`, `11:22:33:44:55:66`, `AA:BB:CC:DD:EE:FF`, `00:00:00:00:00:00`, `FF:FF:FF:FF:FF:FF`, `DE:AD:BE:EF:00:01`, `01:23:45:67:89:AB`.

### 4. Inline Opt-Out
A line containing `pii-guard: allow` is skipped in non-JSON source/doc files (intended only for rare, verified non-PII false positives). Opt-out markers are **ignored** inside `.json` files and `ProfileRegistry.save_profile(..., scope="repo")` so JSON profiles cannot bypass the guard.

## Enforcement Layers
1. **Git `pre-commit` hook (`.githooks/pre-commit`):** Activated via `./scripts/install-hooks.sh` (`git config core.hooksPath .githooks`). Scans staged blobs via `python3 scripts/check-pii.py --staged` so unstaged edits cannot mask a leak.
2. **Test suite (`test_no_real_vins_or_macs_in_repo`):** Runs `scan_repo(REPO_ROOT)` during `uv run pytest -v`, catching leaks even when git hooks are not installed.
3. **GitHub Actions CI (`.github/workflows/ci.yml`):** Runs `python3 scripts/check-pii.py --all` and `uv run pytest -v` on every push to `main` and every pull request.
4. **Runtime guard (`ProfileRegistry.save_profile(..., scope="repo")`):** Rejects profiles containing likely real VINs or personal MAC addresses before writing to the repository. Local `scope="user"` saves (`~/.config/obd2-mcp/profiles/`) remain unrestricted for private notes.

## Runtime VIN Masking (`OBD2_MASK_VIN`)
In addition to protecting the repository from committed PII, `obd2-mcp` masks VINs by default at the MCP server output boundary so personal 17-character VINs are not sent to cloud LLM providers during live diagnostic sessions.

- **Environment toggle:** `OBD2_MASK_VIN` defaults to enabled (`1`). Set `OBD2_MASK_VIN=0` (or `false` / `off` / `no`) in the MCP server environment to disable masking locally.
- **Mask format (`mask_vin`):** Preserves WMI, VDS, model year, and assembly plant while masking the check digit (position 9) and 6-character production serial (positions 12–17): `vin[:8] + "*" + vin[9:11] + "******"` (e.g., `1C3CCBBG*CN******`), matching the non-PII prefix used by `mask_vin_for_vpic`.
- **Stable correlation fingerprint (`vin_fingerprint`):** `"sha256:" + sha256(vin.strip().upper())[:12]` is attached alongside masked VINs so AI agents can correlate multiple sessions for the same vehicle without seeing the serial number.
- **Recursive sanitization (`redact_vin_payload`):** Applied non-mutatingly to MCP tool return payloads in `src/obd2_mcp/server.py`:
  - Masks `"vin"` dictionary keys and attaches `"vin_fingerprint"` and `"vin_masked": true`.
  - Masks stray 17-character VIN strings matching either known connected VINs or `is_likely_real_vin()`.
  - Redacts Mode `09 02` (`49 02`) and UDS `22 F1 90` (`62 F1 90`) ASCII-hex VIN payloads in `obd_raw_command` and `obd_probe_vehicle_capabilities`.
- **Local fidelity:** `OBDClient` retains the full VIN internally for exact vehicle profile matching and local SQLite (`history.db`) storage. Masking runs **after** local persistence, so `obd_list_sessions` and `obd_get_session` also return masked VINs when `OBD2_MASK_VIN` is enabled while the on-disk database keeps the exact record.
