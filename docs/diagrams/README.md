# Architecture & Workflow Diagrams (draw.io)

These diagrams are stored as **`.drawio.svg`** files — valid standalone SVGs that render directly in GitHub Markdown while embedding the full editable draw.io `<mxfile>` XML in the root `<svg content="...">` attribute.

| Diagram | Description | Linked Documentation |
|---|---|---|
| [`system-architecture.drawio.svg`](system-architecture.drawio.svg) | End-to-end architecture: MCP client, `obd2_mcp.server`, `OBDClient`, ISO-TP/PID decoders, layered profiles, PII guard, SQLite store, and all 5 transports | [`README.md`](../../README.md) · [`docs/specs/architecture.md`](../specs/architecture.md) |
| [`profile-inheritance-and-matching.drawio.svg`](profile-inheritance-and-matching.drawio.svg) | Three-layer inheritance (`traits/` → `makes/` → donor-year vehicles), merge rules, VIN year + protocol matching, `match_confidence` tiers, and `verified_cal_ids` gating | [`README.md`](../../README.md) · [`docs/specs/vehicle-profiles-spec.md`](../specs/vehicle-profiles-spec.md) |
| [`diagnostic-and-watch-workflow.drawio.svg`](diagnostic-and-watch-workflow.drawio.svg) | Auto-transport resolution & adapter init, dashcam rolling watch & auto-stall capture, read-only onboarding workflow, and active safety boundaries | [`README.md`](../../README.md) · [`docs/specs/enhanced-diagnostics-spec.md`](../specs/enhanced-diagnostics-spec.md) |
| [`bidirectional-safety-architecture.drawio.svg`](bidirectional-safety-architecture.drawio.svg) | Planned v0.3 `ActuatorGuard` defense-in-depth contract: permanent exclusions, fail-closed interlocks, TesterPresent dead-man's switch, and 3-stage verification | [`docs/specs/bidirectional-safety-spec.md`](../specs/bidirectional-safety-spec.md) |
| [`service-manuals-and-nhtsa-architecture.drawio.svg`](service-manuals-and-nhtsa-architecture.drawio.svg) | Planned v0.6 read-only knowledge layer: masked-VIN NHTSA intelligence, BYO local manual library (`manuals.db` FTS5 + DTC index + PNG renders), and clean-room profile extensions | [`docs/specs/service-manuals-and-nhtsa-spec.md`](../specs/service-manuals-and-nhtsa-spec.md) |

## Editing
Open any `.drawio.svg` file directly in:
- [app.diagrams.net](https://app.diagrams.net/) (`File → Open from → Device`)
- **Draw.io Desktop**
- The **Draw.io Integration** VS Code / IDE extension

Save back to the same `.drawio.svg` filename so both the rendered preview and the embedded `<mxfile>` stay in sync.
