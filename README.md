# Council Bluffs Data Center Siting SDSS

Interactive, reproducible open-source Spatial Decision Support System (SDSS) evaluating a fixed hypothetical **50 MW, 10.0 ac, 15 m** data center (10 m analytical setback) across both **Pottawattamie County (`19155`)** and **Mills County (`19129`)** inside the Iowa DOT Council Bluffs municipal boundary.

- **Live Static Dashboard (GitHub Pages):** https://brentrycroft.github.io/council-bluffs-sdss/
- **Course:** GTECH 361/732 Spatial Decision Support Systems (Fall 2026)

## Dual-Mode Architecture

The exact same `docs/index.html` Leaflet.js frontend runs in two modes with verified 4-decimal parity (`0` rank diffs across all 9 presets):

1. **Live Mode (`localhost:5000` on OSGeo-Live 17):** Connects via Flask 3.0.2 (`sdss_reader` least-privilege read-only role) to PostgreSQL 16.14 / PostGIS 3.5.3 / pgRouting 3.8.0 (`cb_sdss`), executing dynamic WLC, Fuzzy-AND, Fuzzy-GAMMA, and bbox-pruned cross-river corridor routing with I-480 bridge closure detours.
2. **Static Mode (GitHub Pages):** Loads lean pruned EPSG:4326 JSON snapshots exported by `export_static.py` into `docs/data/` and evaluates identical client-side MCDA scoring and pre-computed routing scenarios with zero backend server.

## Repository Contents

- `docs/index.html` & `docs/data/` — Dual-mode Leaflet.js web dashboard & static GeoJSON/JSON snapshots
- `app.py` — Read-only Flask API (`sdss_reader`, bound `%s` parameters, `8s` `statement_timeout`, HTTP 400 validation)
- `export_static.py` — PostGIS → static JSON exporter
- `parity_check.js` — Automated Node.js 4-decimal parity check (PostGIS vs. client JS)
- `sql/04_setup_sdss_api.sql` — Standardized 5-entity `sdss_api` schema, materialized view, `fn_score_cb_mcda`, and bbox-pruned `fn_route_cb_corridor`
- `scripts/` — Full OSGeo-Live pipeline (screening/layouts, GRASS/SAGA/GDAL terrain, PostGIS/pgRouting build, DuckDB/GeoParquet bridge, QGIS project & 300-DPI figure scripts, audit harness)
- `models/` — QGIS Graphical Modeler `.model3` workflow and color-blind-safe `YlGnBu` `.qml` symbology
- `logs/AI_VERIFICATION_LOG.md` & `logs/verification_audit.json` — Mandatory Appendix A transparency log and machine-readable verification audit

## Guardrails & Honest Caveats

- Screening strictly honors adopted `P-I` and `I-2` zoning; **242.92 ac** of Mills County `A-2` land (Ordinance 6659) is mapped separately as rezoning-required context.
- `CB01` (Mills `I-2`) layout search exceeds the 500 m fringe download and is honestly flagged `incomplete` (`NULL` gain in `layout_comparison`).
- Power MW availability, cooling-water supply, and downstream sewer capacity remain explicitly **Unconfirmed** pending utility engineering letters.
- USFWS NWI wetlands rely on `1982` and `2005` imagery; ACS `C24030` workforce counts include official 90% MOEs.
- Every comparison retains an unscored **No-Development Reference** row (0 added footprint, 0 disturbance, 0 construction jobs).
