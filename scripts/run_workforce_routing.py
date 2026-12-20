#!/usr/bin/env python3
"""Step 3B: Compute directed inbound 30-minute workforce access via pgRouting
across the Omaha-Council Bluffs regional road graph (IA + NE).

- Verifies reversed-graph inbound algebra against forward pgr_dijkstra on a real trip.
- Includes origin and entrance connector times (25 km/h straight-line to nearest graph vertex).
- Computes ACS 2020-2024 C24030 construction workers & official 90% MOEs.
- Runs ±15% speed sensitivity (25.5 / 30.0 / 34.5 min cutoffs) and edge-of-extract checks.
- Writes travel_time + workers_30min into siting_review.gpkg (run_id = 3) and
  materializes sdss_api.mv_site_isochrones_30min in PostGIS cb_sdss.
"""
from __future__ import annotations

import json
import math
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import geopandas as gpd
import psycopg2
from shapely import wkb

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
import log_helper as lh  # noqa: E402

STAGE = "STEP3B_PGROUTING_WORKFORCE"
STAGE_LOG = "03_pgrouting_workforce.log"

GPKG_PATH = PROJECT_DIR / "data" / "derived" / "siting_review.gpkg"
RESULTS_DIR = PROJECT_DIR / "results"
CONN_SPEED_MPS = 25000.0 / 3600.0  # 25 km/h = 6.9444 m/s
MAX_CUTOFF_MIN = 34.5  # +15% faster speed sensitivity ceiling
BASE_CUTOFF_MIN = 30.0
SLOW_CUTOFF_MIN = 25.5  # -15% slower traffic sensitivity floor

REV_SQL = (
    "SELECT gid AS id, target AS source, source AS target, "
    "cost_s AS cost, reverse_cost_s AS reverse_cost "
    "FROM routing.ways WHERE cost_s >= 0 OR reverse_cost_s >= 0"
)
FWD_SQL = (
    "SELECT gid AS id, source, target, "
    "cost_s AS cost, reverse_cost_s AS reverse_cost "
    "FROM routing.ways WHERE cost_s >= 0 OR reverse_cost_s >= 0"
)


def log(msg: str) -> None:
    lh.log_master(STAGE, msg, PROJECT_DIR)
    lh.log_stage(STAGE_LOG, msg, PROJECT_DIR)


def main():
    log("=== STARTING STEP 3B: INBOUND 30-MIN PGROUTING WORKFORCE ANALYSIS ===")

    conn = psycopg2.connect(host="127.0.0.1", port=5432, dbname="cb_sdss", user="user", password="user")
    conn.autocommit = False

    # Inspect bridge names in routing.ways so we pick the exact river crossing street names
    with conn.cursor() as cur:
        cur.execute("""
            SELECT name, COUNT(*), ROUND(SUM(length_m)::numeric, 0)
            FROM routing.ways
            WHERE name ILIKE '%I 480%' OR name ILIKE '%I-480%' OR name ILIKE '%I 80%'
               OR name ILIKE '%I-80%' OR name ILIKE '%I 680%' OR name ILIKE '%Veterans Memorial%'
               OR name ILIKE '%Ford%' OR name ILIKE '%Bridge%'
            GROUP BY name
            ORDER BY COUNT(*) DESC
            LIMIT 25;
        """)
        bridge_names = cur.fetchall()
        log("Bridge/Interstate edge name inventory in routing.ways:")
        for b in bridge_names:
            log(f"  {b[0]!r:40s} segs={b[1]:4d} len_m={b[2]}")

        # Quick check of routing graph bounds in EPSG:4326
        cur.execute("""
            SELECT ST_XMin(ext), ST_YMin(ext), ST_XMax(ext), ST_YMax(ext)
            FROM (SELECT ST_Extent(the_geom) AS ext FROM routing.ways_vertices_pgr) q;
        """)
        g_xmin, g_ymin, g_xmax, g_ymax = cur.fetchone()
        log(f"routing.ways_vertices_pgr extent (4326): [{g_xmin:.4f}, {g_ymin:.4f}, {g_xmax:.4f}, {g_ymax:.4f}]")

    # Load sites, entrances, tracts, and ACS from GPKG
    with closing(sqlite3.connect(GPKG_PATH)) as db:
        entrances = db.execute("SELECT entrance_id, site_id, label FROM site_entrance ORDER BY site_id").fetchall()
        sites = db.execute("SELECT site_id, name FROM site ORDER BY site_id").fetchall()
        site_code_map = {sid: name.split(" - ")[0] for sid, name in sites}
        acs_rows = db.execute(
            "SELECT GEOID, county, C24030_E006, C24030_M006, C24030_E033, C24030_M033 FROM acs_construction"
        ).fetchall()
        acs_map = {r[0]: {"county": r[1], "e006": r[2] or 0, "m006": r[3] or 0, "e033": r[4] or 0, "m033": r[5] or 0} for r in acs_rows}

    ent_gdf = gpd.read_file(GPKG_PATH, layer="site_entrance", fid_as_index=True).sort_index()
    ent_4326 = ent_gdf.to_crs("EPSG:4326")
    tracts_gdf = gpd.read_file(GPKG_PATH, layer="tract")
    # Convert internal points from text INTPTLON/INTPTLAT (WGS84)
    tract_pts = []
    for _, r in tracts_gdf.iterrows():
        lon = float(r["INTPTLON"])
        lat = float(r["INTPTLAT"])
        tract_pts.append((str(r["GEOID"]), str(r["STATE"]), str(r["COUNTY"]), str(r["NAME"]), lon, lat))

    # Snap all 266 tract origins to nearest routable vertex (use EPSG:26915 distance via ST_Transform!)
    log("Snapping 266 Census tract internal points to nearest routing vertex...")
    origin_snaps = {}
    outside_osm_box = []
    with conn.cursor() as cur:
        for geoid, st, cnty, nm, lon, lat in tract_pts:
            in_box = (g_xmin <= lon <= g_xmax) and (g_ymin <= lat <= g_ymax)
            if not in_box:
                outside_osm_box.append(geoid)
            cur.execute("""
                SELECT id,
                       ST_Distance(
                           ST_Transform(the_geom, 26915),
                           ST_Transform(ST_SetSRID(ST_MakePoint(%s, %s), 4326), 26915)
                       ) AS dist_m
                FROM routing.ways_vertices_pgr
                ORDER BY the_geom <-> ST_SetSRID(ST_MakePoint(%s, %s), 4326)
                LIMIT 1;
            """, (lon, lat, lon, lat))
            vid, dist_m = cur.fetchone()
            origin_snaps[geoid] = {
                "vid": int(vid), "dist_m": float(dist_m),
                "conn_min": float(dist_m) / CONN_SPEED_MPS / 60.0,
                "lon": lon, "lat": lat, "state": st, "county": cnty, "in_box": in_box,
            }
    log(f"Tract origins outside OSM vertex bbox: {len(outside_osm_box)} -> {outside_osm_box}")

    # Snap all 10 site entrances
    ent_snaps = {}
    with conn.cursor() as cur:
        for eid, sid, lbl in entrances:
            pt = ent_4326.loc[eid].geometry
            lon, lat = float(pt.x), float(pt.y)
            cur.execute("""
                SELECT id,
                       ST_Distance(
                           ST_Transform(the_geom, 26915),
                           ST_Transform(ST_SetSRID(ST_MakePoint(%s, %s), 4326), 26915)
                       ) AS dist_m
                FROM routing.ways_vertices_pgr
                ORDER BY the_geom <-> ST_SetSRID(ST_MakePoint(%s, %s), 4326)
                LIMIT 1;
            """, (lon, lat, lon, lat))
            vid, dist_m = cur.fetchone()
            ent_snaps[eid] = {
                "site_id": sid, "code": site_code_map[sid], "label": lbl,
                "vid": int(vid), "dist_m": float(dist_m),
                "conn_min": float(dist_m) / CONN_SPEED_MPS / 60.0,
                "lon": lon, "lat": lat,
            }
            log(f"SNAP ENTRANCE {site_code_map[sid]}: vid={vid}, dist={dist_m:.1f} m, conn={ent_snaps[eid]['conn_min']:.2f} min")

    # Verify inbound reversed-graph algebra against forward pgr_dijkstra on a real Omaha->CB02 cross-river trip!
    test_omaha_geoid = "31055003000"  # Douglas County tract 30 (644 construction workers)
    test_o_vid = origin_snaps[test_omaha_geoid]["vid"]
    test_d_vid = ent_snaps[2]["vid"]  # CB02 College Rd
    with conn.cursor() as cur:
        cur.execute("""
            SELECT ROUND(MAX(agg_cost)::numeric, 3), COUNT(*)-1
            FROM pgr_dijkstra(%s, %s, %s, directed := true);
        """, (FWD_SQL, test_o_vid, test_d_vid))
        fwd_sec, fwd_segs = cur.fetchone()
        cur.execute("""
            SELECT ROUND(agg_cost::numeric, 3)
            FROM pgr_drivingDistance(%s, %s, %s, directed := true)
            WHERE node = %s;
        """, (REV_SQL, test_d_vid, 7200.0, test_o_vid))
        rev_row = cur.fetchone()
        rev_sec = rev_row[0] if rev_row else None
    log(f"ALGEBRA VERIFICATION (Tract {test_omaha_geoid} Omaha -> CB02 College Rd): fwd_dijkstra={fwd_sec}s ({fwd_segs} segs) | rev_drivingDistance={rev_sec}s")
    if fwd_sec is None or rev_sec is None or abs(float(fwd_sec) - float(rev_sec)) > 0.05:
        raise RuntimeError(f"Inbound reversed-graph check failed! fwd={fwd_sec}, rev={rev_sec}")

    # Create isochrones table in sdss_api
    with conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS sdss_api.site_isochrones_30min CASCADE;")
        cur.execute("""
            CREATE TABLE sdss_api.site_isochrones_30min (
                site_code TEXT PRIMARY KEY,
                site_id INTEGER NOT NULL,
                reachable_nodes INTEGER NOT NULL,
                reachable_tracts_30min INTEGER NOT NULL,
                ne_tracts_30min INTEGER NOT NULL,
                workers_30min INTEGER NOT NULL,
                moe90_30min DOUBLE PRECISION NOT NULL,
                area_sq_mi DOUBLE PRECISION NOT NULL,
                geom geometry(MultiPolygon, 4326) NOT NULL
            );
            CREATE INDEX idx_iso30_geom ON sdss_api.site_isochrones_30min USING GIST (geom);
        """)
    conn.commit()

    # Run inbound pgr_drivingDistance ONCE per unique entrance vertex up to MAX_CUTOFF_MIN (34.5 min = 2070 s)
    # Cache node_sec + 30-min concave hull by d_vid (e.g., CB05 and CB09 share vid=76322).
    # Grid-snap distinct vertices to 0.004 deg (~330m x 440m) before ST_ConcaveHull so hull takes <1s instead of 9+ min.
    log("=== CLEAN OPTIMIZED RUN: 1x pgr_drivingDistance per unique vertex + ST_SnapToGrid(0.004) concave hull ===")
    dd_cache = {}
    hull_cache = {}
    workforce_results = []
    travel_inserts = []
    site_worker_meas = []
    with conn.cursor() as cur:
        for eid, es in ent_snaps.items():
            sid = es["site_id"]
            code = es["code"]
            d_vid = es["vid"]
            if d_vid not in dd_cache:
                cur.execute("""
                    SELECT node, agg_cost
                    FROM pgr_drivingDistance(%s, %s, %s, directed := true);
                """, (REV_SQL, d_vid, MAX_CUTOFF_MIN * 60.0))
                node_sec = {int(n): float(c) for n, c in cur.fetchall()}
                dd_cache[d_vid] = node_sec
                nodes_30 = [n for n, c in node_sec.items() if c <= 1800.0]
                cur.execute("""
                    WITH pts AS (
                        SELECT DISTINCT ON (ST_SnapToGrid(v.the_geom, 0.004)) v.the_geom
                        FROM routing.ways_vertices_pgr AS v
                        WHERE v.id = ANY(%s)
                    ),
                    hull AS (
                        SELECT COUNT(*) AS n_pts,
                               ST_Multi(ST_MakeValid(ST_ConcaveHull(ST_Collect(the_geom), 0.25))) AS g
                        FROM pts
                    )
                    SELECT n_pts,
                           ST_Area(ST_Transform(g, 26915)) / 2589988.110336 AS area_sq_mi,
                           ST_AsEWKB(g) AS g_wkb
                    FROM hull;
                """, (nodes_30,))
                n_pts, area_sq_mi, g_wkb = cur.fetchone()
                hull_cache[d_vid] = (len(nodes_30), int(n_pts), float(area_sq_mi), g_wkb)
                log(f"  computed d_vid={d_vid}: {len(nodes_30):,} nodes <=30m -> {n_pts:,} grid-snapped pts -> {area_sq_mi:.2f} sq mi")
            else:
                log(f"  reused cached d_vid={d_vid} for {code}")

            node_sec = dd_cache[d_vid]
            n_nodes_30, _n_pts, area_sq_mi, g_wkb = hull_cache[d_vid]
            cur.execute("""
                INSERT INTO sdss_api.site_isochrones_30min
                    (site_code, site_id, reachable_nodes, reachable_tracts_30min, ne_tracts_30min,
                     workers_30min, moe90_30min, area_sq_mi, geom)
                VALUES (%s, %s, %s, 0, 0, 0, 0.0, %s, ST_GeomFromEWKB(%s));
            """, (code, sid, n_nodes_30, area_sq_mi, g_wkb))

            # Compute tract-level travel times & ACS totals for 25.5 / 30.0 / 34.5 min
            counts = {k: {"tracts": 0, "ne_tracts": 0, "workers": 0, "moe_sq": 0.0} for k in ("slow_25_5", "base_30_0", "fast_34_5")}
            edge_hits_30 = 0

            for geoid, osnap in origin_snaps.items():
                o_vid = osnap["vid"]
                if o_vid in node_sec:
                    net_min = node_sec[o_vid] / 60.0
                    tot_min = osnap["conn_min"] + net_min + es["conn_min"]
                    status = "routed" if osnap["in_box"] else "incomplete"
                    note = "" if osnap["in_box"] else "Origin outside OSM road-selection box; routed from nearest edge vertex."
                    travel_inserts.append((
                        3, eid, geoid, status,
                        round(osnap["conn_min"], 4), round(net_min, 4), round(es["conn_min"], 4),
                        osnap["lon"], osnap["lat"], note if note else None,
                    ))
                    acs = acs_map[geoid]
                    w_tot = acs["e006"] + acs["e033"]
                    m_sq = acs["m006"] ** 2 + acs["m033"] ** 2
                    for key, lim in (("slow_25_5", SLOW_CUTOFF_MIN), ("base_30_0", BASE_CUTOFF_MIN), ("fast_34_5", MAX_CUTOFF_MIN)):
                        if tot_min <= lim:
                            counts[key]["tracts"] += 1
                            if osnap["state"] == "31":
                                counts[key]["ne_tracts"] += 1
                            counts[key]["workers"] += w_tot
                            counts[key]["moe_sq"] += m_sq
                    if tot_min <= BASE_CUTOFF_MIN and not osnap["in_box"]:
                        edge_hits_30 += 1
                else:
                    travel_inserts.append((
                        3, eid, geoid, "unreachable",
                        None, None, None,
                        osnap["lon"], osnap["lat"], f"Not reachable inbound within {MAX_CUTOFF_MIN} min network ceiling.",
                    ))

            moe_base = math.sqrt(counts["base_30_0"]["moe_sq"])
            moe_slow = math.sqrt(counts["slow_25_5"]["moe_sq"])
            moe_fast = math.sqrt(counts["fast_34_5"]["moe_sq"])

            cur.execute("""
                UPDATE sdss_api.site_isochrones_30min
                SET reachable_tracts_30min = %s,
                    ne_tracts_30min = %s,
                    workers_30min = %s,
                    moe90_30min = %s
                WHERE site_code = %s;
            """, (counts["base_30_0"]["tracts"], counts["base_30_0"]["ne_tracts"], counts["base_30_0"]["workers"], moe_base, code))

            # Store edge-sensitivity note
            note = (
                f"Inbound pgRouting 3.8.0 (directed:=true reversed graph) across IA/NE; "
                f"{counts['base_30_0']['tracts']}/266 tracts ({counts['base_30_0']['ne_tracts']} NE) within 30.0 min incl. 25 km/h connectors. "
                f"Outside-box tracts reached={edge_hits_30}. Sensitivity: -15% speed={counts['slow_25_5']['workers']} (±{round(moe_slow)}), +15% speed={counts['fast_34_5']['workers']} (±{round(moe_fast)})."
            )
            site_worker_meas.append((sid, counts["base_30_0"]["workers"], moe_base, note, counts["slow_25_5"]["workers"], moe_slow, counts["fast_34_5"]["workers"], moe_fast))
            rec = {
                "site_id": sid, "code": code, "entrance_vid": d_vid,
                "entrance_conn_min": round(es["conn_min"], 2),
                "nodes_30min": int(n_nodes_30), "area_sq_mi": round(float(area_sq_mi), 2),
                "tracts_30min": counts["base_30_0"]["tracts"], "ne_tracts_30min": counts["base_30_0"]["ne_tracts"],
                "workers_30min": counts["base_30_0"]["workers"], "moe90_30min": round(moe_base, 1),
                "workers_25_5min": counts["slow_25_5"]["workers"], "moe90_25_5min": round(moe_slow, 1),
                "workers_34_5min": counts["fast_34_5"]["workers"], "moe90_34_5min": round(moe_fast, 1),
                "outside_box_tracts_reached_30": edge_hits_30,
            }
            workforce_results.append(rec)
            log(f"WORKFORCE {code}: {rec['workers_30min']:,} ±{rec['moe90_30min']:,.0f} ({rec['tracts_30min']} tracts, {rec['ne_tracts_30min']} NE, {rec['area_sq_mi']} sq mi) | -15%: {rec['workers_25_5min']:,} | +15%: {rec['workers_34_5min']:,}")

        cur.execute("GRANT SELECT ON sdss_api.site_isochrones_30min TO sdss_reader;")
    conn.commit()
    conn.close()

    # Write travel_time & workers_30min into siting_review.gpkg (run_id = 3)
    with closing(sqlite3.connect(GPKG_PATH)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute(
            "INSERT INTO analysis_run (run_id, name, method, parameters) VALUES (3, ?, ?, ?)",
            (
                "step3_pgrouting_inbound_30min_workforce",
                "pgRouting 3.8.0 directed inbound pgr_drivingDistance over reversed OSM motorcar graph + 25 km/h straight-line connectors + ACS C24030 90% MOE",
                json.dumps({
                    "connector_kmh": 25.0, "base_cutoff_min": BASE_CUTOFF_MIN,
                    "slow_cutoff_min": SLOW_CUTOFF_MIN, "fast_cutoff_min": MAX_CUTOFF_MIN,
                    "algebra_verified_fwd_sec": float(fwd_sec), "algebra_verified_rev_sec": float(rev_sec),
                    "tracts_outside_osm_box": outside_osm_box,
                }),
            ),
        )
        db.execute("INSERT INTO run_source (run_id, dataset_id) VALUES (3, 'roads_osm')")
        db.execute("INSERT INTO run_source (run_id, dataset_id) VALUES (3, 'tracts_2024')")
        db.execute("INSERT INTO run_source (run_id, dataset_id) VALUES (3, 'construction_workers')")

        db.executemany(
            """INSERT INTO travel_time
               (run_id, entrance_id, GEOID, status, origin_connector_min, network_min, entrance_connector_min, origin_lon, origin_lat, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            travel_inserts,
        )
        for sid, w30, m30, note, wslow, mslow, wfast, mfast in site_worker_meas:
            db.execute(
                """INSERT INTO measurement
                   (run_id, input_dataset_id, scope, metric_id, site_id, layout_id, detail, value, status, vintage, note, moe90)
                   VALUES (3, 'construction_workers', 'site', 'workers_30min', ?, NULL, '', ?, 'measured', '2020-2024 ACS 5yr / 2026-11-07 OSM', ?, ?)""",
                (sid, float(w30), note, float(round(m30, 2))),
            )
            db.execute(
                """INSERT INTO measurement
                   (run_id, input_dataset_id, scope, metric_id, site_id, layout_id, detail, value, status, vintage, note, moe90)
                   VALUES (3, 'construction_workers', 'site', 'workers_30min', ?, NULL, 'sensitivity_minus15pct', ?, 'measured', '2020-2024 ACS 5yr / 2026-11-07 OSM', 'Slower-traffic (-15% speed, 25.5 min equivalent cutoff).', ?)""",
                (sid, float(wslow), float(round(mslow, 2))),
            )
            db.execute(
                """INSERT INTO measurement
                   (run_id, input_dataset_id, scope, metric_id, site_id, layout_id, detail, value, status, vintage, note, moe90)
                   VALUES (3, 'construction_workers', 'site', 'workers_30min', ?, NULL, 'sensitivity_plus15pct', ?, 'measured', '2020-2024 ACS 5yr / 2026-11-07 OSM', 'Faster free-flow (+15% speed, 34.5 min equivalent cutoff).', ?)""",
                (sid, float(wfast), float(round(mfast, 2))),
            )

        fks = db.execute("PRAGMA foreign_key_check").fetchall()
        ic = db.execute("PRAGMA integrity_check").fetchall()
        if fks or ic != [("ok",)]:
            raise RuntimeError(f"GPKG integrity check failed: FK={fks}, IC={ic}")

    # Also save reachable tracts summary per site as JSON for web/maps
    out_json = RESULTS_DIR / "workforce_sensitivity.json"
    out_json.write_text(json.dumps({
        "bridge_edge_names": [[b[0], b[1], float(b[2])] for b in bridge_names],
        "osm_graph_extent_4326": [g_xmin, g_ymin, g_xmax, g_ymax],
        "algebra_check": {"geoid": test_omaha_geoid, "dest": "CB02", "fwd_dijkstra_sec": float(fwd_sec), "rev_drivingDistance_sec": float(rev_sec), "fwd_segs": int(fwd_segs)},
        "tracts_outside_osm_box": outside_osm_box,
        "sites": workforce_results,
        "gpkg_sha256_after_step3": lh.sha256_file(GPKG_PATH),
    }, indent=2), encoding="utf-8")

    lh.update_audit("step3_pgrouting_workforce", {
        "algebra_verified": True,
        "fwd_sec": float(fwd_sec),
        "rev_sec": float(rev_sec),
        "workers_30min_range": [
            min(x["workers_30min"] for x in workforce_results),
            max(x["workers_30min"] for x in workforce_results),
        ],
        "ne_tracts_reached_range": [
            min(x["ne_tracts_30min"] for x in workforce_results),
            max(x["ne_tracts_30min"] for x in workforce_results),
        ],
        "travel_time_rows": len(travel_inserts),
        "gpkg_sha256": lh.sha256_file(GPKG_PATH),
    }, PROJECT_DIR)
    log("=== STEP 3B COMPLETE ===")


if __name__ == "__main__":
    main()
