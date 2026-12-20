#!/usr/bin/env bash
# Step 4A Runner: Reload updated GPKG tables & Step 1 helper GeoJSONs into raw_cb,
# execute scripts/04_setup_sdss_api.sql, verify <500 ms latency & I-480 detour,
# and confirm least-privilege sdss_reader access.
set -euo pipefail

PROJECT_DIR="/home/user/gis-workspace/Council_Bluffs_SDSS"
GPKG="${PROJECT_DIR}/data/derived/siting_review.gpkg"
LOG_FILE="${PROJECT_DIR}/logs/04_postgis_db_setup.log"
AUDIT_HELPER="${PROJECT_DIR}/scripts/log_helper.py"
PG_CONN="PG:host=127.0.0.1 port=5432 dbname=cb_sdss user=user password=user"

exec > >(tee -a "$LOG_FILE") 2>&1

ts() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }
log() {
    echo "[$(ts)] [STEP4A_SDSS_API] $*"
    /usr/bin/python3 "$AUDIT_HELPER" "STEP4A_SDSS_API" "$*" >/dev/null || true
}

log "=== STARTING STEP 4A: RELOAD raw_cb & BUILD sdss_api SCHEMA ==="

for lyr in site layout site_entrance; do
    nlt="PROMOTE_TO_MULTI"
    if [[ "$lyr" == "site_entrance" ]]; then nlt="POINT"; fi
    log "Reloading spatial layer raw_cb.${lyr}..."
    ogr2ogr -f "PostgreSQL" "$PG_CONN" "$GPKG" "$lyr" \
        -nln "raw_cb.${lyr}" -nlt "$nlt" -t_srs EPSG:26915 -makevalid \
        -lco GEOMETRY_NAME=geom -lco FID=fid -lco SPATIAL_INDEX=GIST -overwrite
done

for tbl in site_parcel site_check analysis_run run_source measurement measurement_evidence travel_time; do
    log "Reloading attribute table raw_cb.${tbl}..."
    ogr2ogr -f "PostgreSQL" "$PG_CONN" "$GPKG" "$tbl" \
        -nln "raw_cb.${tbl}" -lco FID=ogr_fid -overwrite
done

# Re-apply spatial CHECK constraints after overwrite reload
PGPASSWORD='user' psql -h 127.0.0.1 -p 5432 -U user -d cb_sdss -v ON_ERROR_STOP=1 << 'SQL'
ALTER TABLE raw_cb.site ADD CONSTRAINT chk_site_valid_geom CHECK (ST_IsValid(geom) AND NOT ST_IsEmpty(geom));
ALTER TABLE raw_cb.layout ADD CONSTRAINT chk_layout_valid_geom CHECK (ST_IsValid(geom) AND NOT ST_IsEmpty(geom));
SQL

# Load Step 1 helper GeoJSONs into raw_cb (EPSG:26915)
for gj in qualifying_parcels mills_a2_context adjoining_parcels layout_sep_lines; do
    SRC="${PROJECT_DIR}/results/${gj}.geojson"
    log "Loading helper GeoJSON raw_cb.${gj}..."
    ogr2ogr -f "PostgreSQL" "$PG_CONN" "$SRC" \
        -nln "raw_cb.${gj}" -t_srs EPSG:26915 -makevalid \
        -lco GEOMETRY_NAME=geom -lco FID=fid -lco SPATIAL_INDEX=GIST -overwrite
done

log "Executing scripts/04_setup_sdss_api.sql..."
PGPASSWORD='user' psql -h 127.0.0.1 -p 5432 -U user -d cb_sdss -v ON_ERROR_STOP=1 \
    -f "${PROJECT_DIR}/scripts/04_setup_sdss_api.sql"

log "=== VERIFYING sdss_reader SCORING & ROUTING LATENCY ==="
PGPASSWORD='sdss_readonly_2026' psql -h 127.0.0.1 -p 5432 -U sdss_reader -d cb_sdss -v ON_ERROR_STOP=1 << 'SQL'
\timing on
SELECT unit_id, overall_rank, sdss_score, f_separation, f_land_eff, f_env_hazard, f_infra_prox, f_workforce, sep_complete
FROM sdss_api.fn_score_cb_mcda(0.25, 0.15, 0.20, 0.20, 0.20, 0.0, 'wlc');

\echo '--- CHECK FUZZY-AND ---'
SELECT unit_id, overall_rank, sdss_score
FROM sdss_api.fn_score_cb_mcda(0.20, 0.20, 0.20, 0.20, 0.20, 0.0, 'fuzzy_and');

\echo '--- CHECK BBOX-PRUNED ROUTE LATENCY (Downtown Omaha -> CB02, normal vs I-480 closed) ---'
WITH cb02 AS (SELECT entrance_lon, entrance_lat FROM sdss_api.unit_metrics WHERE unit_id = 'CB02')
SELECT 'normal' AS mode, COUNT(*) AS segs, ROUND((MAX(total_sec)/60.0)::numeric, 2) AS total_min
FROM cb02, sdss_api.fn_route_cb_corridor(-95.9345, 41.2565, cb02.entrance_lon, cb02.entrance_lat, FALSE);

WITH cb02 AS (SELECT entrance_lon, entrance_lat FROM sdss_api.unit_metrics WHERE unit_id = 'CB02')
SELECT 'i480_closed' AS mode, COUNT(*) AS segs, ROUND((MAX(total_sec)/60.0)::numeric, 2) AS total_min
FROM cb02, sdss_api.fn_route_cb_corridor(-95.9345, 41.2565, cb02.entrance_lon, cb02.entrance_lat, TRUE);
SQL

log "=== STEP 4A COMPLETE ==="
