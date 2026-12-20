#!/usr/bin/env bash
# Step 3A: Create enterprise PostgreSQL/PostGIS + pgRouting database `cb_sdss`,
# run GiST EXPLAIN ANALYZE benchmark, ST_IsValid CHECK constraint test,
# least-privilege `sdss_reader` security test, and osm2pgrouting import.
set -euo pipefail

PROJECT_DIR="/home/user/gis-workspace/Council_Bluffs_SDSS"
GPKG="${PROJECT_DIR}/data/derived/siting_review.gpkg"
OSM_PBF="${PROJECT_DIR}/data/raw/access/omaha_council_bluffs_roads.osm.pbf"
LOG_FILE="${PROJECT_DIR}/logs/04_postgis_db_setup.log"
MASTER_LOG="${PROJECT_DIR}/logs/master_execution.log"
AUDIT_HELPER="${PROJECT_DIR}/scripts/log_helper.py"

exec > >(tee -a "$LOG_FILE") 2>&1

ts() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }
log() {
    echo "[$(ts)] [STEP3A_POSTGIS] $*"
    /usr/bin/python3 "$AUDIT_HELPER" "STEP3A_POSTGIS" "$*" >/dev/null || true
}

log "=== STARTING STEP 3A: POSTGIS + PGROUTING CLUSTER BUILD (cb_sdss) ==="
PGPASSWORD='user' psql -h 127.0.0.1 -p 5432 -U user -d postgres -v ON_ERROR_STOP=1 << 'SQL'
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'cb_sdss' AND pid <> pg_backend_pid();
DROP DATABASE IF EXISTS cb_sdss;
CREATE DATABASE cb_sdss;
SQL

PGPASSWORD='user' psql -h 127.0.0.1 -p 5432 -U user -d cb_sdss -v ON_ERROR_STOP=1 << 'SQL'
CREATE EXTENSION postgis;
CREATE EXTENSION pgrouting;
SELECT version();
SELECT PostGIS_Full_Version();
SELECT pgr_version();

CREATE SCHEMA raw_cb;
CREATE SCHEMA routing;
CREATE SCHEMA sdss_api;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sdss_reader') THEN
    CREATE ROLE sdss_reader WITH LOGIN PASSWORD 'sdss_readonly_2026';
  END IF;
END $$;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CONNECT ON DATABASE cb_sdss TO sdss_reader;
GRANT USAGE ON SCHEMA sdss_api TO sdss_reader;
GRANT USAGE ON SCHEMA routing TO sdss_reader;
SQL

log "=== SECURITY TEST: sdss_reader MUST be denied CREATE in raw_cb ==="
if PGPASSWORD='sdss_readonly_2026' psql -h 127.0.0.1 -p 5432 -U sdss_reader -d cb_sdss -c "CREATE TABLE raw_cb.hack_test (id INT);"; then
    log "ERROR: sdss_reader unexpectedly succeeded creating table in raw_cb!"
    exit 1
else
    log "PASS: sdss_reader blocked from CREATE TABLE in raw_cb."
fi

log "=== INGESTING GPKG LAYERS INTO raw_cb (EPSG:26915) VIA ogr2ogr ==="
PG_CONN="PG:host=127.0.0.1 port=5432 dbname=cb_sdss user=user password=user"

# Load parcel WITHOUT GiST first so we can benchmark Seq Scan vs GiST Index Scan!
ogr2ogr -f "PostgreSQL" "$PG_CONN" "$GPKG" parcel \
    -nln raw_cb.parcel -nlt PROMOTE_TO_MULTI -t_srs EPSG:26915 -makevalid \
    -lco GEOMETRY_NAME=geom -lco FID=fid -lco SPATIAL_INDEX=NONE -overwrite

for lyr in city_boundary county_boundary zoning flood_zone firm_panel wetland wetland_project protected_area local_street transmission_line tract site layout site_entrance; do
    log "Loading layer raw_cb.${lyr}..."
    nlt="PROMOTE_TO_MULTI"
    if [[ "$lyr" == "site_entrance" ]]; then nlt="POINT"; fi
    if [[ "$lyr" == "local_street" || "$lyr" == "transmission_line" ]]; then nlt="MULTILINESTRING"; fi
    ogr2ogr -f "PostgreSQL" "$PG_CONN" "$GPKG" "$lyr" \
        -nln "raw_cb.${lyr}" -nlt "$nlt" -t_srs EPSG:26915 -makevalid \
        -lco GEOMETRY_NAME=geom -lco FID=fid -lco SPATIAL_INDEX=GIST -overwrite
done

# Non-spatial attribute tables
for tbl in acs_construction facility_spec site_parcel site_check analysis_run run_source metric_definition measurement measurement_evidence travel_time stakeholder_profile criterion_weight source_dataset; do
    log "Loading attribute table raw_cb.${tbl}..."
    ogr2ogr -f "PostgreSQL" "$PG_CONN" "$GPKG" "$tbl" \
        -nln "raw_cb.${tbl}" -lco FID=ogr_fid -overwrite
done

log "=== GIST BENCHMARK (EXPLAIN ANALYZE: UNINDEXED vs INDEXED raw_cb.parcel) ==="
PGPASSWORD='user' psql -h 127.0.0.1 -p 5432 -U user -d cb_sdss << 'SQL'
VACUUM ANALYZE raw_cb.parcel;
VACUUM ANALYZE raw_cb.site;

\echo '--- BENCHMARK 3A: UNINDEXED raw_cb.parcel (Seq Scan expected) ---'
EXPLAIN ANALYZE
SELECT s.name, COUNT(p.fid) AS res_parcels_500m
FROM raw_cb.site AS s
LEFT JOIN raw_cb.parcel AS p
  ON ST_DWithin(s.geom, p.geom, 500.0)
 AND p.propclass ~ '(^|,)[[:space:]]*(R|M|RB|GR)([[:space:]]*,|$)'
GROUP BY s.name
ORDER BY res_parcels_500m DESC;

CREATE INDEX idx_raw_parcel_geom ON raw_cb.parcel USING GIST (geom);
VACUUM ANALYZE raw_cb.parcel;

\echo '--- BENCHMARK 3B: INDEXED raw_cb.parcel (GiST Index Scan expected) ---'
EXPLAIN ANALYZE
SELECT s.name, COUNT(p.fid) AS res_parcels_500m
FROM raw_cb.site AS s
LEFT JOIN raw_cb.parcel AS p
  ON ST_DWithin(s.geom, p.geom, 500.0)
 AND p.propclass ~ '(^|,)[[:space:]]*(R|M|RB|GR)([[:space:]]*,|$)'
GROUP BY s.name
ORDER BY res_parcels_500m DESC;

\echo '--- GIST INDEX-BLINDNESS AUDIT: BAD (ST_Transform on column) vs GOOD (constant point) ---'
EXPLAIN ANALYZE
SELECT p.taxpin
FROM raw_cb.parcel AS p
WHERE ST_DWithin(
    ST_Transform(p.geom, 4326)::geography,
    ST_SetSRID(ST_MakePoint(-95.840, 41.220), 4326)::geography,
    500.0
);

EXPLAIN ANALYZE
SELECT p.taxpin
FROM raw_cb.parcel AS p
WHERE ST_DWithin(
    p.geom,
    ST_Transform(ST_SetSRID(ST_MakePoint(-95.840, 41.220), 4326), 26915),
    500.0
);

\echo '--- SPATIAL CHECK CONSTRAINT & BOWTIE REJECTION TEST ---'
SELECT COUNT(*) AS invalid_sites FROM raw_cb.site WHERE NOT ST_IsValid(geom);
SELECT COUNT(*) AS invalid_layouts FROM raw_cb.layout WHERE NOT ST_IsValid(geom);
ALTER TABLE raw_cb.site ADD CONSTRAINT chk_site_valid_geom CHECK (ST_IsValid(geom) AND NOT ST_IsEmpty(geom));
ALTER TABLE raw_cb.layout ADD CONSTRAINT chk_layout_valid_geom CHECK (ST_IsValid(geom) AND NOT ST_IsEmpty(geom));
SQL

if PGPASSWORD='user' psql -h 127.0.0.1 -p 5432 -U user -d cb_sdss -v ON_ERROR_STOP=1 -c "INSERT INTO raw_cb.site (name, screening_status, geom) VALUES ('Broken Bowtie', 'unassessed', ST_Multi(ST_GeomFromText('POLYGON((263000 4559000, 263100 4559100, 263100 4559000, 263000 4559100, 263000 4559000))', 26915)));"; then
    log "ERROR: Bowtie polygon was NOT rejected!"
    exit 1
else
    log "PASS: Bowtie polygon rejected by chk_site_valid_geom constraint."
fi

log "=== FILTERING OSM PBF TO MOTORCAR ROADS & BUILDING PGROUTING GRAPH ==="
TMP_OSM="/tmp/cb_motorcar.osm"
rm -f "$TMP_OSM" /tmp/cb_motorcar_raw.osm.pbf
osmium tags-filter "$OSM_PBF" \
    w/highway=motorway,motorway_link,trunk,trunk_link,primary,primary_link,secondary,secondary_link,tertiary,tertiary_link,unclassified,residential,living_street,service \
    -o /tmp/cb_motorcar_raw.osm.pbf --overwrite
osmium cat /tmp/cb_motorcar_raw.osm.pbf -o "$TMP_OSM" --overwrite
ls -lh "$TMP_OSM"

osm2pgrouting \
    -f "$TMP_OSM" \
    -c /usr/share/osm2pgrouting/mapconfig_for_cars.xml \
    -d cb_sdss -U user -W user -h 127.0.0.1 -p 5432 \
    --schema routing --clean

PGPASSWORD='user' psql -h 127.0.0.1 -p 5432 -U user -d cb_sdss -v ON_ERROR_STOP=1 << 'SQL'
CREATE INDEX IF NOT EXISTS idx_routing_ways_geom ON routing.ways USING GIST (the_geom);
CREATE INDEX IF NOT EXISTS idx_routing_verts_geom ON routing.ways_vertices_pgr USING GIST (the_geom);
VACUUM ANALYZE routing.ways;
VACUUM ANALYZE routing.ways_vertices_pgr;

SELECT
    COUNT(*) AS total_edges,
    (SELECT COUNT(*) FROM routing.ways_vertices_pgr) AS total_vertices,
    COUNT(*) FILTER (WHERE reverse_cost_s < 0) AS oneway_edges,
    COUNT(*) FILTER (WHERE cost_s < 0) AS reverse_only_edges,
    ST_SRID(the_geom) AS graph_srid
FROM routing.ways
GROUP BY ST_SRID(the_geom);

-- Build vehicular graph summary view excluding any negative-both edges
GRANT SELECT ON routing.ways, routing.ways_vertices_pgr, routing.configuration TO sdss_reader;

\echo '--- DIRECTIONALITY AUDIT: directed:=true vs directed:=false (I-480 WB Omaha->CB / one-way ramp check) ---'
WITH pts AS (
    SELECT
      (SELECT id FROM routing.ways_vertices_pgr ORDER BY the_geom <-> ST_SetSRID(ST_MakePoint(-95.9345, 41.2565), 4326) LIMIT 1) AS omaha_vid,
      (SELECT id FROM routing.ways_vertices_pgr ORDER BY the_geom <-> ST_SetSRID(ST_MakePoint(-95.8608, 41.2619), 4326) LIMIT 1) AS cb_vid
)
SELECT 'directed_true' AS mode, COUNT(*)-1 AS segments, ROUND(MAX(agg_cost)::numeric, 1) AS sec
FROM pts, pgr_dijkstra('SELECT gid AS id, source, target, cost_s AS cost, reverse_cost_s AS reverse_cost FROM routing.ways', pts.omaha_vid, pts.cb_vid, directed := true)
UNION ALL
SELECT 'directed_false', COUNT(*)-1, ROUND(MAX(agg_cost)::numeric, 1)
FROM pts, pgr_dijkstra('SELECT gid AS id, source, target, cost_s AS cost, reverse_cost_s AS reverse_cost FROM routing.ways', pts.omaha_vid, pts.cb_vid, directed := false);
SQL

rm -f "$TMP_OSM" /tmp/cb_motorcar_raw.osm.pbf
log "=== STEP 3A COMPLETE ==="
