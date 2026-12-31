# Service Manuals & NHTSA Intelligence Specification (v0.6 — Planned)

This specification defines a strictly read-only, local-first diagnostic knowledge layer combining:
1. **NHTSA Intelligence:** Official US-government recalls, Manufacturer Communications (TSBs / service campaigns / emissions bulletins / OTA notices), optional owner complaints, privacy-preserving masked-VIN vPIC decoding, and one-step OEM TSB PDF ingestion.
2. **Local Vehicle Manual Library (BYO):** Persistent per-vehicle storage and indexing of user-supplied service manuals (PDF, HTML, Markdown, TXT, folders, and ZIP archives) using a hybrid Markdown + SQLite FTS5 + DTC index pipeline with on-demand PNG rendering for wiring diagrams and scanned tables.
3. **Clean-Room Profile Extensions:** Backward-compatible additive fields in [`profiles/schema.json`](../../profiles/schema.json) for nominal sensor ranges, DTC monitor enable criteria, and CAN/network bus topology.

This milestone is **100% read-only** and independent of v0.3 bidirectional actuation and v0.5 UI work.

![v0.6 Service Manuals and NHTSA Intelligence Architecture](../diagrams/service-manuals-and-nhtsa-architecture.drawio.svg)

---

## 1. Goals & Non-Goals

### Goals
- Surface official NHTSA recalls, TSBs (including internal campaign IDs / software versions), and optional owner complaints by `(year, make, model)` with local SQLite caching and offline fallback.
- Disambiguate engine, trim, drivetrain, and canonical NHTSA model naming from a connected vehicle using a **masked non-PII VIN** sent to NHTSA vPIC (`vin[:8] + "*" + vin[9:11]`).
- Let users import their own legally obtained service manuals once per vehicle, store them persistently under `~/.local/share/obd2-mcp/manuals/`, and search them instantly via FTS5 or DTC code across future diagnostic sessions.
- Preserve original source files so visual pages (wiring diagrams, connector pinouts, image-based spec tables) can be rendered on demand as PNG images for multimodal inspection.
- Allow clean-room structured facts (`nominal_sensor_ranges`, `dtc_overrides.*.enable_criteria`, `dtc_overrides.*.set_condition`, `bus_topology`) to live in vehicle profiles without copying copyrighted manual prose.
- Expose a lightweight, strictly local, zero-network `knowledge_base` summary inside `obd_vehicle_summary`.

### Non-Goals
- No scraping, bundling, or redistribution of copyrighted OEM service manuals or unofficial third-party archives in the repository.
- Never transmit a full 17-character personal VIN to any external endpoint.
- Never auto-infer raw hex UDS/KWP2000/SSM PIDs, security-access algorithms, or Service `2F`/`30`/`31` actuator IDs from manual prose.
- No bundled heavy ML/OCR engines (e.g., `docling`, `marker`, or local VLM weights) in v1.
- No automatic background network calls during `obd_connect` or `obd_vehicle_summary`.

---

## 2. Storage Layout & Vehicle Linking

All manual and NHTSA cache data lives outside the repository under:
- Default root: `~/.local/share/obd2-mcp/manuals/`
- Override env var: `OBD2_MANUALS_DIR`

```text
~/.local/share/obd2-mcp/manuals/
├── manuals.db                          # SQLite + FTS5 index + DTC map + NHTSA cache
└── <vehicle_key>/                      # e.g. chrysler-200-2012-3.6l-pentastar/
    ├── sources/                        # Copied single files, archives, and fetched NHTSA TSB PDFs
    └── renders/                        # Cached on-demand PNG renders (m<manual_id>_p<page_number>_d<dpi>.png)
```

### Path Containment
Every path created under `<vehicle_key>/sources/`, `<vehicle_key>/renders/`, and any sanitized ZIP extraction `<slug>` directory must pass a strict containment check:
`dest.resolve().is_relative_to(manuals_root.resolve())`.

### Vehicle Key Resolution
Manuals can be attached **before** ever connecting to a vehicle or matched automatically once connected:
1. If `profile_id` is supplied (or auto-matched from the active connection), `vehicle_key = profile_id` (validated against `^[a-z0-9]+(?:-[a-z0-9.]+)*$` with no `..` substring and no trailing `.` or `-`, matching [`profiles/schema.json`](../../profiles/schema.json)).
2. Otherwise, when `(make, model, year)` are supplied (or decoded via masked vPIC), `vehicle_key = ym-<year>-<slug(make)>-<slug(model)>` (e.g., `ym-2012-chrysler-200`), where `slug()` lowercases, strips non-alphanumeric runs to single `-`, and trims leading/trailing `-`.
3. When `obd_list_manuals` or `obd_search_manual` queries by `profile_id`:
   - `kind in ("make", "trait")` profiles never match `ym-*` pre-connection keys (they lack `model`/`years`).
   - For `kind == "vehicle"` profiles, match both exact `profile_id` and any pre-connection `ym-*` manual whose `(make, model)` matches case-insensitively (normalized slug) and whose `year` satisfies `year_in_profile(year, profile)`:
     - If `years` is `list[int]`: `year in years`
     - If `years` is `{"min": int, "max": int}`: `years["min"] <= year <= years["max"]`

### Hybrid Storage Policy (`storage_mode`)
`storage_mode` accepts `"auto"` (default), `"copy"`, or `"link"`. Invalid `storage_mode` or `doc_type` values return a structured validation error **before** touching disk or SQLite.
- **`"auto"`:**
  - Single files and archives `<= 100 MB` are **copied** into `<vehicle_key>/sources/` (self-contained).
  - Directories (`folder`) or files `> 100 MB` are **linked in place** (`stored_path = absolute original path`) to avoid duplicating multi-gigabyte manual archives.
  - Downloaded NHTSA TSB PDFs are **always copied** into `<vehicle_key>/sources/`.
- **`"copy"`:** Copies the source into `<vehicle_key>/sources/` (subject to safety size limits for archives).
- **`"link"`:** Keeps the source at its original absolute path and stores only extracted Markdown, metadata, and cached renders in `manuals.db` / `renders/`.
- **Missing linked source handling:** If a linked external file is later moved or unmounted, FTS5 search and `obd_get_manual_page` continue working from `manuals.db`, while `obd_render_manual_page` returns `{ "ok": false, "source_missing": true, "source_path": "..." }` instead of raising an unhandled error.

### SQLite Schema (`manuals.db`)
- Database-wide journal mode: `PRAGMA journal_mode = WAL;` (enabled at initialization).
- **Per-connection requirement:** Every `_connect()` call **must** execute `sqlite3.connect(..., timeout=5.0)`, `PRAGMA foreign_keys = ON;`, and `PRAGMA busy_timeout = 5000;` so `ON DELETE CASCADE` and FTS5 delete triggers always fire and concurrent access between the MCP server and `obd2-import-manual` CLI does not fail with `SQLITE_BUSY`.

```sql
CREATE TABLE IF NOT EXISTS manuals (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_key        TEXT NOT NULL,
    profile_id         TEXT,
    make               TEXT,
    model              TEXT,
    year               INTEGER,
    title              TEXT NOT NULL,
    doc_type           TEXT NOT NULL CHECK (doc_type IN ('fsm', 'wiring', 'tsb', 'obd_ref', 'owners', 'other')),
    source_kind        TEXT NOT NULL CHECK (source_kind IN ('pdf', 'html', 'markdown', 'text', 'folder', 'zip')),
    storage_mode       TEXT NOT NULL CHECK (storage_mode IN ('copy', 'link')),
    source_path        TEXT NOT NULL,
    stored_path        TEXT NOT NULL,
    sha256             TEXT NOT NULL,
    page_count         INTEGER NOT NULL DEFAULT 0,
    dtc_count          INTEGER NOT NULL DEFAULT 0,
    diagram_page_count INTEGER NOT NULL DEFAULT 0,
    nhtsa_id           INTEGER,
    created_at         REAL NOT NULL,
    updated_at         REAL NOT NULL,
    UNIQUE(vehicle_key, sha256)
);

CREATE TABLE IF NOT EXISTS manual_pages (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    manual_id            INTEGER NOT NULL REFERENCES manuals(id) ON DELETE CASCADE,
    page_number          INTEGER NOT NULL,            -- sequential 1-indexed page across the whole manual
    source_relpath       TEXT,                        -- relative path within folder/zip (or filename for single file)
    file_page_number     INTEGER,                     -- 1-indexed page within source_relpath (for PDF rendering)
    toc_path             TEXT NOT NULL DEFAULT '',
    heading              TEXT NOT NULL DEFAULT '',
    markdown_text        TEXT NOT NULL DEFAULT '',
    char_count           INTEGER NOT NULL DEFAULT 0,
    image_count          INTEGER NOT NULL DEFAULT 0,
    is_diagram_candidate INTEGER NOT NULL DEFAULT 0,
    UNIQUE(manual_id, page_number)
);

CREATE VIRTUAL TABLE IF NOT EXISTS manual_pages_fts USING fts5(
    heading,
    toc_path,
    markdown_text,
    content='manual_pages',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS manual_pages_ai AFTER INSERT ON manual_pages BEGIN
    INSERT INTO manual_pages_fts(rowid, heading, toc_path, markdown_text)
    VALUES (new.id, new.heading, new.toc_path, new.markdown_text);
END;

CREATE TRIGGER IF NOT EXISTS manual_pages_ad AFTER DELETE ON manual_pages BEGIN
    INSERT INTO manual_pages_fts(manual_pages_fts, rowid, heading, toc_path, markdown_text)
    VALUES ('delete', old.id, old.heading, old.toc_path, old.markdown_text);
END;

CREATE TRIGGER IF NOT EXISTS manual_pages_au AFTER UPDATE ON manual_pages BEGIN
    INSERT INTO manual_pages_fts(manual_pages_fts, rowid, heading, toc_path, markdown_text)
    VALUES ('delete', old.id, old.heading, old.toc_path, old.markdown_text);
    INSERT INTO manual_pages_fts(rowid, heading, toc_path, markdown_text)
    VALUES (new.id, new.heading, new.toc_path, new.markdown_text);
END;

CREATE TABLE IF NOT EXISTS manual_dtc_index (
    manual_id   INTEGER NOT NULL REFERENCES manuals(id) ON DELETE CASCADE,
    dtc_code    TEXT NOT NULL,
    page_number INTEGER NOT NULL,
    match_kind  TEXT NOT NULL CHECK (match_kind IN ('heading', 'body')),
    snippet     TEXT NOT NULL DEFAULT '',
    UNIQUE(manual_id, dtc_code, page_number, match_kind)
);

CREATE INDEX IF NOT EXISTS idx_manual_dtc_lookup
    ON manual_dtc_index(dtc_code, manual_id);

CREATE TABLE IF NOT EXISTS nhtsa_vpic_cache (
    masked_vin         TEXT PRIMARY KEY,
    canonical_year     INTEGER,
    canonical_make     TEXT,
    canonical_model    TEXT,
    trim               TEXT,
    series             TEXT,
    body_class         TEXT,
    drive_type         TEXT,
    displacement_l     TEXT,
    cylinders          TEXT,
    engine_model       TEXT,
    fuel_type          TEXT,
    transmission_style TEXT,
    raw_json           TEXT NOT NULL,
    fetched_at         REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS nhtsa_cache (
    cache_key             TEXT PRIMARY KEY,   -- "<year>|<slug(make)>|<slug(model)>"
    vehicle_ids_json      TEXT NOT NULL DEFAULT '[]',
    recalls_json          TEXT NOT NULL DEFAULT '[]',
    tsbs_json             TEXT NOT NULL DEFAULT '[]',
    complaints_json       TEXT,               -- NULL until include_complaints=True is fetched
    fetched_at            REAL NOT NULL,
    complaints_fetched_at REAL
);
```

---

## 3. NHTSA Intelligence Subsystem (`src/obd2_mcp/nhtsa.py`)

Uses Python standard library HTTP (`urllib.request`) with explicit timeouts (`15s` JSON API, `30s` PDF download), a clean `User-Agent` (`obd2-mcp/0.6`), proper `urllib.parse.urlencode` / `urllib.parse.quote` query encoding (handling spaces, hyphens, and slashes such as `GRAND CHEROKEE`, `F-150`, `CR-V`), and **zero `stdout` writes**.

### TLS Certificate Handling
- Always enforces TLS certificate verification (**never** passes `ssl.CERT_NONE`).
- On macOS Python installations where the system root bundle may be missing, optionally loads `certifi.where()` if `certifi` is importable; otherwise returns a clear error explaining how to install certificates or `certifi`.

### Privacy-Preserving Masked VIN vPIC Decode
- `mask_vin_for_vpic(vin)`:
  1. Normalizes with `vin = vin.strip().upper()`.
  2. Rejects any input whose length is not `11` or `17` (or `< 11`) with `ValueError`, and validates the first 11 characters against `^[A-HJ-NPR-Z0-9]{8}[A-HJ-NPR-Z0-9*][A-HJ-NPR-Z0-9]{2}$` (rejects spaces, punctuation, non-ASCII, and ISO 3779 forbidden chars `I`, `O`, `Q`).
  3. Returns `vin[:8] + "*" + vin[9:11]`:
     - Keeps positions `1–8` (WMI + vehicle descriptor) and `10–11` (model year + assembly plant).
     - Replaces position `9` (check digit) with `*` and drops positions `12–17` (personal production serial number).
     - Example synthetic masked VINs: `1C3CCBBG*CN`, `JF1GE616*9G`.
- Endpoint:
  ```text
  https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{masked_vin}?format=json
  ```
- Cached in `nhtsa_vpic_cache` for **30 days**.
- Extracted metadata (`canonical_year`, `canonical_make`, `canonical_model`, `trim`, `series`, `body_class`, `drive_type`, `displacement_l`, `cylinders`, `engine_model`, `fuel_type`, `transmission_style`) is used for:
  1. Canonical NHTSA model naming when querying `api.nhtsa.gov`.
  2. Engine/trim ranking and filtering of TSBs (e.g., `3.6L V6` vs `2.4L L4`).
  3. Zero-profile onboarding assistance inside `obd2-onboard-vehicle`.
- **Open-recall caveat:** Individual serial-level open/completed recall status and build-date cutoff filtering are **not** available on NHTSA's public unauthenticated API (`vehicles/byVin` and `recalls/recallsByVin` require authentication). Responses include:
  - `"open_recall_note"`: `"Serial-level recall completion status is not available via NHTSA's public API; check open recalls for your specific vehicle at https://www.nhtsa.gov/recalls."`
  - `"open_recall_url"`: `"https://www.nhtsa.gov/recalls"`

### Recalls, Manufacturer Communications (TSBs) & Optional Complaints
- `cache_key` normalization: `f"{int(year)}|{slug(make)}|{slug(model)}"` where `slug()` matches §2.
- Primary endpoint (query parameters encoded via `urllib.parse.urlencode`):
  ```text
  https://api.nhtsa.gov/vehicles/byYmmt?modelYear={year}&make={make}&model={model}&data=manufacturercommunications,recalls
  ```
  - Appends `,complaints` **only** when `include_complaints=True` (opt-in to keep default payloads compact and focused).
  - If `byYmmt` returns zero variants due to model naming mismatch, falls back to canonical model lookup via:
    ```text
    https://api.nhtsa.gov/products/vehicle/models?modelYear={year}&make={make}&issueType=r
    ```
    using normalized token matching (`slug()`).
- **Filtering & Ranking:**
  - `dtc`: matches DTC tokens inside recall/TSB summaries or complaint text.
  - `component`: case-insensitive substring match against component name/description.
  - `query`: case-insensitive keyword filter across summary/subject/campaign ID.
  - Engine/trim boost: when vPIC metadata is available, items mentioning the decoded displacement/engine/trim rank ahead of unrelated trims.
  - Flags items likely representing ECU/PCM software or calibration updates (`has_calibration_update: true`) via keywords such as `reprogram`, `flash`, `software`, `calibration`, `PCM`, `ECM`, `TCM`, `OTA`.
- **Caching & Offline Fallback:**
  - Default TTL: **7 days** (bypass with `refresh=True`).
  - Complaints are cached separately (`complaints_fetched_at`) so requesting `include_complaints=False` never overwrites cached complaints, and `include_complaints=True` fetches only when missing or stale.
  - If a live request fails (offline / timeout / HTTP 5xx) and cached data exists, returns the cached data with `"stale": true` and `"offline_fallback": true`.

### Official OEM TSB PDF Download (`obd_fetch_nhtsa_tsb_pdf`)
- Validates `nhtsa_id` is a positive integer (`isinstance(nhtsa_id, int) and not isinstance(nhtsa_id, bool) and nhtsa_id > 0`).
- **Pre-download deduplication:** Checks `manuals` for an existing `(vehicle_key, nhtsa_id)` row and returns `{ "ok": true, "deduplicated": true, "manual_id": ..., ... }` before issuing any HTTP download (unless `refresh` is added later).
- Resolves document metadata via:
  ```text
  https://api.nhtsa.gov/safetyIssues/byNhtsaId?nhtsaId={nhtsa_id}&filter=issueType&filterValue=manufacturerCommunications
  ```
- **Strict SSRF & Download Guard:**
  - Parses every URL with `urllib.parse.urlsplit()` and requires:
    - `scheme == "https"`
    - `hostname is not None and hostname.lower() == "static.nhtsa.gov"` (exact match — never `.startswith()` or suffix check)
    - `username is None and password is None`
    - `port in (None, 443)`
  - Enforced on the **initial URL and every HTTP redirect hop** via a custom `urllib.request.HTTPRedirectHandler` rejecting any non-allowlisted target.
  - Hard download size cap: **`50 MB`** (checked on `Content-Length` if present and enforced while streaming bytes).
  - File header validation: first 5 bytes must equal `b"%PDF-"`.
- Saves to `<vehicle_key>/sources/nhtsa-MC-<nhtsa_id>.pdf` (`storage_mode="copy"`) and indexes immediately through the local manual pipeline with `doc_type="tsb"` and `nhtsa_id`.

---

## 4. Local Manual Ingestion & Conversion Pipeline

Modules:
- `src/obd2_mcp/manuals.py` — SQLite store, FTS5 search, DTC indexing, format extractors, and PNG page rendering.
- `src/obd2_mcp/manual_importer.py` — CLI entry point registered as `obd2-import-manual` in `pyproject.toml`.

### Optional Dependency Group (`pyproject.toml`)
```toml
manuals = [
    "pymupdf4llm>=0.0.17",
    "beautifulsoup4>=4.12",
    "markdownify>=0.13",
]
```
- Lazy-imported (mirroring `--extra ble`): the core server, NHTSA lookups, and native `.md`/`.txt` manuals work with **zero** extra packages installed.
- Attempting to import or render a PDF/HTML manual without `--extra manuals` returns a clear, actionable error: `"PDF/HTML manual support requires optional dependencies. Install with: uv sync --extra manuals"`.
- **Stdout hygiene:** All PDF/HTML extraction calls execute inside `contextlib.redirect_stdout(sys.stderr)` so third-party library banners or warnings never corrupt the MCP JSON-RPC `stdout` stream.

### Per-Format Ingestion Strategy
| Format | Extractor | Chunking & Metadata |
|---|---|---|
| **PDF** (`.pdf`) | `pymupdf` (`fitz`) + `pymupdf4llm` | One `manual_pages` row per PDF page (`file_page_number = 1..N`). Extracts PDF bookmark/TOC hierarchy (`toc_path`) and Markdown tables/headings. Counts `char_count`, `image_count`, and vector-drawing count per page. |
| **HTML** (`.html`, `.htm`) | `beautifulsoup4` + `markdownify` | Strips `<script>`, `<style>`, `<nav>`, and boilerplate chrome. Uses `<title>` / first `<h1>` as `heading`, preserves relative image links, and assigns sequential `page_number`. |
| **Markdown / TXT** (`.md`, `.markdown`, `.txt`) | Built-in stdlib | Splits on Markdown headings (`#`–`###`) when present, or `~4 KB` paragraph-aligned chunks when headingless. |
| **Folder** | `os.walk(..., followlinks=False)` | Walks supported files (`.pdf`, `.html`, `.htm`, `.md`, `.txt`) in deterministic sorted order, skips any symlink whose target escapes the folder root (and never recurses into symlinked directories), records `source_relpath` and per-file `file_page_number` (for PDFs), and uses directory ancestry as `toc_path` fallback. |
| **ZIP Archive** (`.zip`) | Built-in `zipfile` | When `storage_mode="copy"`, extracts safely into `<vehicle_key>/sources/<slug>/`. When `storage_mode="link"`, extracts into `tempfile.TemporaryDirectory()` (always cleaned up in `finally`) and records the archive path as `stored_path`. Ingests supported files using the folder rules. |

### Diagram & Scanned-Table Detection
On PDF pages, `is_diagram_candidate` is set to `1` when:
- `image_count > 0` and `char_count < 250`, **or**
- vector-drawing density is high (`drawing_count >= 100`) and `char_count < 400`.

This accurately flags wiring schematics, connector end-views, and image-based spec tables (common in factory manuals and ALLDATA-derived archives) so search results clearly tell the agent when to call `obd_render_manual_page`.

### ZIP Safety Guardrails (Zip-Slip & Zip-Bomb)
Before extracting any member from a `.zip` archive:
- Reject absolute paths, drive prefixes, and any member whose resolved path escapes the extraction root (`..` traversal).
- Reject symlink entries (POSIX mode `0o120000` in `external_attr >> 16`).
- Enforce hard caps: max **`25,000` entries** and max **`2 GB` total uncompressed size** (stream-checked while extracting, never trusting header sizes alone).

### DTC Auto-Indexing
- Regex: `\b([PBCU][0-3][0-9A-F]{3})\b` (case-insensitive, stored uppercase).
- Tags each unique `(manual_id, dtc_code, page_number, match_kind)` with:
  - `match_kind = "heading"` if matched in `heading` or `toc_path` (prioritized first in search results).
  - `match_kind = "body"` otherwise, with a short surrounding `snippet` (max ~240 chars).
- `manuals.dtc_count` counts distinct DTC codes indexed for that manual (`COUNT(DISTINCT dtc_code)`).

### FTS5 Query Sanitization
OBD terms frequently contain punctuation (`P0456-00`, `O2/AF`, `B1S1`, `3.6L`, `EVAP+vent`) that breaks raw FTS5 `MATCH` syntax. A dedicated sanitizer:
- Extracts safe alphanumeric/hyphenated/decimal tokens.
- Wraps each token in double quotes (escaping embedded quotes).
- Joins with `AND` (or preserves explicit `OR` between alphanumeric terms) so searches never throw `sqlite3.OperationalError`.

### Deduplication
- For single files and `.zip` archives: computes `sha256` of file bytes.
- For folders: computes a deterministic `sha256` over sorted `(relpath, file_size, file_sha256)` entries (independent of `mtime_ns` so copying or re-extracting a folder still deduplicates cleanly).
- If `(vehicle_key, sha256)` already exists in `manuals`, returns `{ "ok": true, "deduplicated": true, "manual_id": ... }` unless `force=True` (which deletes and re-indexes that manual cleanly via `ON DELETE CASCADE`).

### On-Demand Diagram Rendering (`obd_render_manual_page`)
- Looks up `manual_pages` for `(manual_id, page_number)` and opens the underlying PDF:
  - Single PDF manual: opens `stored_path` and renders `file_page_number` (equals `page_number`).
  - Folder manual (or copied ZIP): resolves `stored_path / source_relpath` (checking containment within `stored_path`) and renders `file_page_number`.
  - Linked ZIP manual (`storage_mode="link"` and `source_kind="zip"`): returns `{ "ok": false, "error": "Page rendering is not supported for link-mode ZIP manuals; re-import with storage_mode='copy' or extract the folder first." }` in v1 (avoids re-scanning multi-gigabyte ZIPs on every render call).
- Renders via `fitz.Pixmap` at `dpi` (default `150`, clamped to `[72, 250]`).
- Caches output at `<vehicle_key>/renders/m<manual_id>_p<page_number>_d<dpi>.png`.
- If the rendered PNG exceeds `2 MB`, re-renders at progressively lower DPI down to `96` (or `72`) so inline MCP payloads stay within client limits.
- Returns JSON metadata (including `image_path`, `width`, `height`, `dpi`, `bytes`, `cached`). When `include_inline_image=True`, also returns inline MCP `ImageContent` (`mimeType="image/png"`, base64 PNG). Note: [`src/obd2_mcp/server.py`](../../src/obd2_mcp/server.py) uses `from mcp.server.mcpserver import MCPServer` where all 21 existing tools return `dict[str, Any]`; exact multi-content return helper (`mcp.types.ImageContent` / `ToolResult`) will be verified against the pinned `mcp>=1.2.0` version during Phase 2 implementation.

### CLI Bulk Importer (`obd2-import-manual`)
Large factory service manuals (2,000–12,000+ pages) can exceed MCP tool call timeouts. Registering `obd2-import-manual = "obd2_mcp.manual_importer:main"` in `pyproject.toml` lets users run bulk imports in a terminal with progress output on `stderr`:

```bash
uv run obd2-import-manual /path/to/factory-manual.pdf \
  --profile chrysler-200-2012-3.6l-pentastar \
  --doc-type fsm \
  --storage-mode auto
```

---

## 5. MCP Tool Catalog & Integration

All 7 new tools are strictly **read-only** with respect to the vehicle (none touch the OBD-II bus). This brings `obd2-mcp` from 21 to 28 MCP tools when implemented.

### NHTSA Tools
1. **`obd_lookup_nhtsa(make=None, model=None, year=None, profile_id=None, dtc=None, component=None, query=None, include_complaints=False, refresh=False)`**
   - Resolves `(year, make, model)` from explicit args, `profile_id`, matched profile, or active connection's **masked VIN** vPIC decode.
   - Returns:
     ```json
     {
       "vehicle": { "year": 2012, "make": "CHRYSLER", "model": "200" },
       "vpic": { "...": "or null" },
       "source": "live",
       "stale": false,
       "offline_fallback": false,
       "recalls": [],
       "tsbs": [],
       "complaints": null,
       "counts": { "recalls": 4, "tsbs": 171, "complaints": null },
       "open_recall_note": "Serial-level recall completion status is not available via NHTSA's public API; check open recalls for your specific vehicle at https://www.nhtsa.gov/recalls.",
       "open_recall_url": "https://www.nhtsa.gov/recalls"
     }
     ```
2. **`obd_fetch_nhtsa_tsb_pdf(nhtsa_id, profile_id=None, make=None, model=None, year=None)`**
   - Downloads the official OEM TSB PDF from `static.nhtsa.gov` (SSRF-allowlisted, `<= 50 MB`, `%PDF-` validated) into `<vehicle_key>/sources/nhtsa-MC-<nhtsa_id>.pdf` and indexes it into `manuals.db` (deduplicating on `(vehicle_key, nhtsa_id)` first).
   - Returns `{ "ok": true, "manual_id": int, "nhtsa_id": int, "deduplicated": bool, "stored_path": str, "page_count": int, "dtc_count": int, "diagram_page_count": int }`.

### Local Manual Tools
3. **`obd_import_manual(path, profile_id=None, make=None, model=None, year=None, title=None, doc_type="fsm", storage_mode="auto", force=False)`**
   - Validates `doc_type` and `storage_mode` before touching disk or SQLite.
   - Ingests a local file, folder, or ZIP into `manuals.db` (and copies into `<vehicle_key>/sources/` when `storage_mode` resolves to `"copy"`).
   - Returns `{ "ok": true, "manual_id": int, "vehicle_key": str, "storage_mode": "copy"|"link", "deduplicated": bool, "page_count": int, "dtc_count": int, "diagram_page_count": int }`.
4. **`obd_list_manuals(profile_id=None, make=None, model=None, year=None, doc_type=None)`**
   - Lists stored manuals matching the filter (or all manuals when omitted), including doc type, page/DTC/diagram counts, storage mode, and `source_accessible: bool` for linked sources. Partial `(make, model, year)` filters apply SQL `AND` matching over whichever fields are provided (case-insensitive for `make`/`model`).
5. **`obd_search_manual(query=None, dtc=None, profile_id=None, manual_id=None, doc_type=None, limit=10)`**
   - Runs DTC index lookup (when `dtc` is set, ranking `match_kind="heading"` above `"body"`) and/or sanitized FTS5 `bm25` search (when `query` is set, tagging `match_kind="fts"`).
   - Returns `{ "results": [{ "manual_id", "title", "doc_type", "page_number", "source_relpath", "file_page_number", "heading", "toc_path", "snippet", "is_diagram_candidate", "match_kind": "heading"|"body"|"fts" }], "count": int }`.
6. **`obd_get_manual_page(manual_id, page_number, include_neighbors=False)`**
   - Returns extracted Markdown for the requested page (`toc_path`, `heading`, `markdown_text`, `source_relpath`, `file_page_number`, `is_diagram_candidate`, `dtc_codes`). When `include_neighbors=True`, includes adjacent `page_number - 1` and `page_number + 1` summaries/excerpts.
7. **`obd_render_manual_page(manual_id, page_number, dpi=150, include_inline_image=True)`**
   - Renders the PDF page to a cached PNG and returns metadata (+ inline MCP `ImageContent` when `include_inline_image=True`). Returns `{ "ok": false, "source_missing": true, ... }` if a linked source file is unavailable, or a clear error for non-PDF pages or link-mode ZIP manuals.

### Integration with Existing Tools & Skills
- **`obd_vehicle_summary` (zero-network local addition, attached in `src/obd2_mcp/server.py`):**
  - Keeps `OBDClient` decoupled from the manual library; `server.py` attaches `summary["knowledge_base"]` after `OBDClient.vehicle_summary()` returns (and **before** `_store.save_snapshot()` when `save_to_db=True` so historical snapshots capture what references existed at scan time).
  - Resolves matching manuals via `matched_profile["id"]` (when present) and matching `nhtsa_cache` row via `year|slug(make)|slug(model)` when the matched profile or cached vPIC decode supplies `(year, make, model)`.
  - `complaints_count` is `null` (not `0`) when `complaints_json IS NULL`:
    ```json
    "knowledge_base": {
      "local_manuals_count": 1,
      "local_manuals": [
        { "id": 1, "title": "2012 Chrysler 200 FSM", "doc_type": "fsm", "page_count": 4820 }
      ],
      "nhtsa_cache": {
        "cached": true,
        "recalls_count": 4,
        "tsbs_count": 171,
        "complaints_count": null,
        "fetched_at": 1798730000.0,
        "stale": false
      }
    }
    ```
- **`plugin/skills/obd2-diagnostics/SKILL.md`:** Update workflow to check `knowledge_base`, run `obd_search_manual(dtc=...)` for stored/pending DTCs, consult `obd_lookup_nhtsa` for recalls/TSBs/calibration updates, and call `obd_render_manual_page` when a result has `is_diagram_candidate: true`.
- **`plugin/skills/obd2-onboard-vehicle/SKILL.md`:** Optionally call masked-VIN vPIC decode during onboarding to pre-fill `make`, `model`, `years`, and `engine` (never transmitting a full 17-char VIN).

---

## 6. Clean-Room Vehicle Profile Schema Extensions

All additions to [`profiles/schema.json`](../../profiles/schema.json) are **optional and backward-compatible** under `schema_version: "1.0"`:

1. **`nominal_sensor_ranges`:** Object keyed by standard Mode `01` or profile `enhanced_pids` ID:
   ```json
   "nominal_sensor_ranges": {
     "type": "object",
     "additionalProperties": {
       "type": "object",
       "additionalProperties": false,
       "properties": {
         "koeo": { "$ref": "#/$defs/range_spec" },
         "warm_idle": { "$ref": "#/$defs/range_spec" },
         "cruise_2500": { "$ref": "#/$defs/range_spec" },
         "tolerance_pct": { "type": "number", "minimum": 0, "maximum": 100 },
         "conditions": { "type": "string" },
         "source": { "type": "string" }
       }
     }
   }
   ```
   where `#/$defs/range_spec` is:
   ```json
   {
     "type": "object",
     "additionalProperties": false,
     "properties": {
       "min": { "type": "number" },
       "max": { "type": "number" },
       "target": { "type": "number" },
       "unit": { "type": "string" },
       "notes": { "type": "string" }
     }
   }
   ```
   - **Merge semantics in `src/obd2_mcp/profiles.py` (`_merge_profiles()`):** Existing `_merge_dict_of_dicts()` is only one level deep, which would drop `min`/`unit` when a child overrides only `INTAKE_MAP.warm_idle.max`. Add a 2-level merge helper so regime objects (`koeo`, `warm_idle`, `cruise_2500`) merge field-by-field across parent → trait → child while scalar fields (`tolerance_pct`, `conditions`, `source`) use overlay-wins.

2. **`dtc_overrides.<CODE>` extensions:**
   - Add optional `enable_criteria` (`array[string]`) and `set_condition` (`string`) properties to `dtc_overrides.additionalProperties`.
   - Keep `description` required for standalone entries; note that child profiles overriding `dtc_overrides.<CODE>` currently supply `description` (relaxing `required` only if desired later in schema validation).
   - Update `describe_dtc_with_profile()` in `src/obd2_mcp/profiles.py` to propagate `enable_criteria` and `set_condition` alongside `description`, `common_causes`, `diagnostic_steps`, and `profile_source`.

3. **`bus_topology`:** Object keyed by physical/logical bus name (`hs_can`, `ms_can`, `ls_can`, `sw_can`, `lin`, `k_line`):
   ```json
   "bus_topology": {
     "type": "object",
     "propertyNames": {
       "enum": ["hs_can", "ms_can", "ls_can", "sw_can", "lin", "k_line"]
     },
     "additionalProperties": {
       "type": "object",
       "required": ["modules"],
       "additionalProperties": false,
       "properties": {
         "bitrate_kbps": { "type": "number", "exclusiveMinimum": 0, "maximum": 10000 },
         "obd_pins": {
           "type": "array",
           "items": { "type": "integer", "minimum": 1, "maximum": 16 }
         },
         "modules": {
           "type": "array",
           "items": { "type": "string", "minLength": 1 }
         },
         "notes": { "type": "string" }
       }
     }
   }
   ```
   - Merged per bus key in `_merge_profiles()` via `_merge_dict_of_dicts()`.

**Clean-room policy:** Profile JSON files committed to the repo may contain only concise, structured factual metadata (numbers, conditions, module lists)—never copied copyrighted paragraphs or diagrams. `scope="repo"` saves remain strictly gated by [`src/obd2_mcp/pii_guard.py`](../../src/obd2_mcp/pii_guard.py).

---

## 7. Security, Privacy, Copyright & Stdio Hygiene Invariants

- **Stdio hygiene:** Redirect `stdout` → `stderr` around all third-party PDF/HTML library calls in `server.py` / `manuals.py`; never emit non-JSON-RPC output to `stdout`.
- **VIN privacy:** Only `vin[:8] + "*" + vin[9:11]` may ever leave the machine for NHTSA vPIC. Full 17-character VINs are never sent over HTTP or stored in repo profiles.
- **TLS & SSRF:** Never disable TLS verification. TSB PDF downloads validate `urlsplit()` strictly (`scheme == "https"`, exact `hostname.lower() == "static.nhtsa.gov"`, no userinfo, `port in (None, 443)`) on the initial URL and every redirect hop, cap file size at `50 MB`, and verify `%PDF-` magic bytes.
- **Path & archive safety:** Enforce `resolve().is_relative_to(manuals_root.resolve())` on all stored paths/renders; walk folders with `followlinks=False` rejecting escaping symlinks; ZIP extraction enforces Zip-Slip path containment, rejects symlinks, cleans up link-mode temp dirs in `finally`, and caps entry count (`25,000`) and uncompressed size (`2 GB`).
- **SQLite integrity & FTS5 safety:** `PRAGMA foreign_keys = ON` and `PRAGMA busy_timeout = 5000` on every connection, parameterized queries everywhere, and dedicated FTS5 query sanitization for punctuation-heavy OBD tokens.
- **Copyright hygiene:** Repository never contains OEM service manuals, scraped archives, or extracted manual databases. All user-provided manuals stay strictly under `~/.local/share/obd2-mcp/manuals/`.
- **Read-only guarantee:** Zero OBD-II write commands or bidirectional operations are introduced by this spec.

---

## 8. Phased Implementation & Verification Plan

### Phase 1 — NHTSA Client & Masked-VIN vPIC
- Implement `src/obd2_mcp/nhtsa.py` (masked vPIC decoder, `byYmmt` + model-name fallback, URL encoding, SQLite caching with per-connection pragmas, offline fallback, calibration-update detection, complaint opt-in).
- Wire `obd_lookup_nhtsa` in `src/obd2_mcp/server.py`.
- Tests (`tests/test_nhtsa.py`): `mask_vin_for_vpic` validation (whitespace, forbidden chars, already-masked 11-char, never emits 17-char VINs or serial digits); mocked HTTP responses for vPIC, recalls, TSBs, complaints, canonical model fallback; cache TTL & offline fallback; filtering by DTC/component/query/engine.

### Phase 2 — Local Manual Library, TSB PDF Ingest & CLI
- Add optional `manuals` dependency group and `obd2-import-manual` script entry to `pyproject.toml`.
- Implement `src/obd2_mcp/manuals.py` and `src/obd2_mcp/manual_importer.py`.
- Verify exact `MCPServer` multi-content return helper for `ImageContent` against pinned `mcp>=1.2.0` before finalizing `obd_render_manual_page`.
- Wire `obd_fetch_nhtsa_tsb_pdf`, `obd_import_manual`, `obd_list_manuals`, `obd_search_manual`, `obd_get_manual_page`, and `obd_render_manual_page` in `src/obd2_mcp/server.py`.
- Tests (`tests/test_manuals.py`): synthetic PDF/HTML/Markdown/TXT/ZIP and multi-PDF folder ingestion (`file_page_number` mapping); diagram-candidate flagging; DTC `heading` vs `body` ranking and dedup; FTS5 punctuation queries (`P0456-00`, `O2/AF`); Zip-Slip & symlink rejection (ZIP and folder); SSRF redirect allowlist (`urlsplit` edge cases) & `%PDF-` magic-byte rejection; missing-extra actionable error path; missing linked source graceful degradation; PNG render caching & DPI clamping; link-mode ZIP render rejection & temp cleanup.

### Phase 3 — Profile Schema Extensions, Summary Integration & Skills
- Add optional `nominal_sensor_ranges` (`#/$defs/range_spec`), `dtc_overrides.*.enable_criteria`/`set_condition`, and `bus_topology` to `profiles/schema.json`.
- Update `_merge_profiles()` (2-level merge for `nominal_sensor_ranges`, dict-of-dicts merge for `bus_topology`) and `describe_dtc_with_profile()` in `src/obd2_mcp/profiles.py`.
- Attach strictly local `knowledge_base` summary field in `src/obd2_mcp/server.py:obd_vehicle_summary`.
- Update `plugin/skills/obd2-diagnostics/SKILL.md` and `plugin/skills/obd2-onboard-vehicle/SKILL.md`.
- Tests: schema validation, 2-level merge, and `describe_dtc_with_profile()` tests in `tests/test_profiles.py`; `obd_vehicle_summary` local `knowledge_base` test (including `complaints_count: null`); full `uv run pytest -v` and `python3 scripts/check-pii.py --all`.
