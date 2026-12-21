#!/usr/bin/env python3
"""Council Bluffs Data Center Siting SDSS - Lightweight PostGIS/pgRouting Middleware (Flask).

Connects strictly as the least-privilege read-only role `sdss_reader` with bound `%s`
parameters, per-request connections (try/finally), statement_timeout, and CORS enabled on /api/*.
"""
from __future__ import annotations

import os
import psycopg2
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOCS_DIR = os.path.join(BASE_DIR, "docs")

app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": "*"}})


def get_db_conn():
    return psycopg2.connect(
        host=os.getenv("PGHOST", "127.0.0.1"),
        port=int(os.getenv("PGPORT", "5432")),
        dbname=os.getenv("PGDATABASE", "cb_sdss"),
        user=os.getenv("PGUSER", "sdss_reader"),
        # Local OSGeo-Live classroom read-only role; override via PGPASSWORD in production
        password=os.getenv("PGPASSWORD", "sdss_readonly_2026"),
        options="-c statement_timeout=8000",
    )


@app.route("/", methods=["GET"])
def serve_index():
    return send_from_directory(DOCS_DIR, "index.html")


@app.route("/data/<path:filename>", methods=["GET"])
def serve_static_data(filename):
    return send_from_directory(os.path.join(DOCS_DIR, "data"), filename)


@app.route("/api/health", methods=["GET"])
def api_health():
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_user, current_database();")
            db_user, db_name = cur.fetchone()
            return jsonify({
                "status": "ok",
                "mode": "live_flask",
                "user": db_user,
                "db": db_name,
            }), 200
    except psycopg2.Error as exc:
        app.logger.error("Health check DB error: %s", exc)
        return jsonify({"status": "error", "error": "Database unavailable"}), 500
    finally:
        conn.close()


SCORE_SQL = """
SELECT jsonb_build_object(
    'type', 'FeatureCollection',
    'features', COALESCE(jsonb_agg(
        jsonb_build_object(
            'type', 'Feature',
            'geometry', ST_AsGeoJSON(geom_wgs84, 5)::jsonb,
            'properties', jsonb_build_object(
                'unit_id', unit_id,
                'unit_name', unit_name,
                'county_name', county_name,
                'county_fips', county_fips,
                'taxpin', taxpin,
                'zoning_code', zoning_code,
                'propclass', propclass,
                'parcel_acres', parcel_acres,
                'zoned_acres', zoned_acres,
                'net_acres', net_acres,
                'slope_mean_pct', slope_mean_pct,
                'slope_30m_pct', slope_30m_pct,
                'sfha_ac', sfha_ac,
                'flood_gap_ac', flood_gap_ac,
                'wet_ac', wet_ac,
                'pad_ac', pad_ac,
                'res500', res500,
                'res1000', res1000,
                'street_dist_m', street_dist_m,
                'tx_dist_m', tx_dist_m,
                'tx_volt_kv', tx_volt_kv,
                'tx_status', tx_status,
                'baseline_sep_m', baseline_sep_m,
                'wider_sep_m', wider_sep_m,
                'sep_gain_m', sep_gain_m,
                'baseline_land_ac', baseline_land_ac,
                'wider_land_ac', wider_land_ac,
                'added_land_ac', added_land_ac,
                'sep_complete', sep_complete,
                'workers_30min', workers_30min,
                'moe90_30min', moe90_30min,
                'tracts_30min', tracts_30min,
                'ne_tracts_30min', ne_tracts_30min,
                'workers_slow', workers_slow,
                'workers_fast', workers_fast,
                'utility_power', utility_power,
                'utility_water', utility_water,
                'utility_sewer', utility_sewer,
                'f_separation', f_separation,
                'f_land_eff', f_land_eff,
                'f_env_hazard', f_env_hazard,
                'f_infra_prox', f_infra_prox,
                'f_workforce', f_workforce,
                'sdss_score', sdss_score,
                'overall_rank', overall_rank,
                'county_rank', county_rank,
                'entrance_lon', entrance_lon,
                'entrance_lat', entrance_lat
            )
        ) ORDER BY overall_rank ASC, unit_id ASC
    ), '[]'::jsonb)
)
FROM sdss_api.fn_score_cb_mcda(%s, %s, %s, %s, %s, %s, %s);
"""


@app.route("/api/score", methods=["GET"])
def api_score():
    method = request.args.get("method", "wlc").strip().lower()
    if method not in ("wlc", "fuzzy_and", "fuzzy_gamma"):
        return jsonify({"error": "method must be 'wlc', 'fuzzy_and', or 'fuzzy_gamma'."}), 400
    try:
        w_sep = float(request.args.get("w_sep", 0.25))
        w_land = float(request.args.get("w_land", 0.15))
        w_env = float(request.args.get("w_env", 0.20))
        w_infra = float(request.args.get("w_infra", 0.20))
        w_work = float(request.args.get("w_work", 0.20))
        min_s = float(request.args.get("min_score", 0.00))
    except ValueError:
        return jsonify({"error": "All weight and min_score parameters must be numeric."}), 400

    weights = (w_sep, w_land, w_env, w_infra, w_work)
    if any(w < 0.0 or w > 1.0 for w in weights) or not (0.0 <= min_s <= 1.0):
        return jsonify({"error": "Weights and min_score must lie within [0.0, 1.0]."}), 400
    if method == "wlc" and abs(sum(weights) - 1.0) > 0.005:
        return jsonify({"error": f"WLC weights must sum to 1.0 (got {sum(weights):.4f})."}), 400

    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(SCORE_SQL, (w_sep, w_land, w_env, w_infra, w_work, min_s, method))
            return jsonify(cur.fetchone()[0]), 200
    except psycopg2.Error as exc:
        app.logger.error("Score query error: %s", exc)
        return jsonify({"error": "Spatial scoring query failed."}), 500
    finally:
        conn.close()


@app.route("/api/layouts", methods=["GET"])
def api_layouts():
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT jsonb_build_object(
                    'type', 'FeatureCollection',
                    'features', COALESCE(jsonb_agg(
                        jsonb_build_object(
                            'type', 'Feature',
                            'geometry', ST_AsGeoJSON(geom_wgs84, 5)::jsonb,
                            'properties', jsonb_build_object(
                                'unit_id', unit_id,
                                'feature_kind', feature_kind,
                                'label', label,
                                'sep_m', sep_m,
                                'land_ac', land_ac,
                                'detail', detail
                            )
                        )
                    ), '[]'::jsonb)
                )
                FROM sdss_api.v_layout_features_wgs84;
            """)
            return jsonify(cur.fetchone()[0]), 200
    except psycopg2.Error as exc:
        app.logger.error("Layouts query error: %s", exc)
        return jsonify({"error": "Layout query failed."}), 500
    finally:
        conn.close()


@app.route("/api/context", methods=["GET"])
def api_context():
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT jsonb_build_object(
                    'type', 'FeatureCollection',
                    'features', COALESCE(jsonb_agg(
                        jsonb_build_object(
                            'type', 'Feature',
                            'geometry', ST_AsGeoJSON(geom_wgs84, 5)::jsonb,
                            'properties', jsonb_build_object(
                                'layer', layer_name,
                                'label', label,
                                'note', note
                            )
                        )
                    ), '[]'::jsonb)
                )
                FROM sdss_api.v_context_layers_wgs84;
            """)
            return jsonify(cur.fetchone()[0]), 200
    except psycopg2.Error as exc:
        app.logger.error("Context query error: %s", exc)
        return jsonify({"error": "Context query failed."}), 500
    finally:
        conn.close()


@app.route("/api/isochrone/<site_code>", methods=["GET"])
def api_isochrone(site_code: str):
    sc = site_code.strip().upper()
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT jsonb_build_object(
                    'type', 'Feature',
                    'geometry', ST_AsGeoJSON(ST_SimplifyPreserveTopology(geom, 0.0005), 5)::jsonb,
                    'properties', jsonb_build_object(
                        'site_code', site_code,
                        'nodes', reachable_nodes,
                        'tracts_30min', reachable_tracts_30min,
                        'ne_tracts_30min', ne_tracts_30min,
                        'workers_30min', workers_30min,
                        'moe90_30min', ROUND(moe90_30min::numeric, 0),
                        'area_sq_mi', ROUND(area_sq_mi::numeric, 1)
                    )
                )
                FROM sdss_api.site_isochrones_30min
                WHERE site_code = %s;
            """, (sc,))
            row = cur.fetchone()
            if not row or not row[0]:
                return jsonify({"error": f"Unknown site_code '{sc}'"}), 404
            return jsonify(row[0]), 200
    except psycopg2.Error as exc:
        app.logger.error("Isochrone query error: %s", exc)
        return jsonify({"error": "Isochrone query failed."}), 500
    finally:
        conn.close()


ROUTE_SQL = """
SELECT
    COUNT(*) AS segments,
    COALESCE(MAX(total_sec), 0) AS total_sec,
    COALESCE(ARRAY_AGG(DISTINCT street_name), ARRAY[]::TEXT[]) AS streets,
    jsonb_build_object(
        'type', 'FeatureCollection',
        'features', COALESCE(jsonb_agg(
            jsonb_build_object(
                'type', 'Feature',
                'geometry', ST_AsGeoJSON(geom, 5)::jsonb,
                'properties', jsonb_build_object(
                    'seq', seq,
                    'street', street_name,
                    'seg_sec', seg_sec,
                    'total_sec', total_sec
                )
            ) ORDER BY seq
        ), '[]'::jsonb)
    ) AS geojson
FROM sdss_api.fn_route_cb_corridor(%s, %s, %s, %s, %s);
"""


@app.route("/api/route", methods=["GET"])
def api_route():
    try:
        lon1 = float(request.args.get("lon1", -95.9345))
        lat1 = float(request.args.get("lat1", 41.2565))
        lon2 = float(request.args.get("lon2", -95.8140))
        lat2 = float(request.args.get("lat2", 41.1585))
    except ValueError:
        return jsonify({"error": "Route coordinates must be numeric."}), 400

    for lon, lat in ((lon1, lat1), (lon2, lat2)):
        if not (-96.55 <= lon <= -95.20 and 40.75 <= lat <= 41.80):
            return jsonify({"error": "Coordinates fall outside the Omaha-Council Bluffs street graph."}), 400

    close_bridge = request.args.get("close_bridge", "false").strip().lower() in ("true", "1", "yes")

    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(ROUTE_SQL, (lon1, lat1, lon2, lat2, close_bridge))
            segs, total_sec, streets, gj = cur.fetchone()
            return jsonify({
                "segments": int(segs),
                "total_sec": float(total_sec),
                "total_min": round(float(total_sec) / 60.0, 2),
                "close_bridge": close_bridge,
                "streets": [s for s in streets if s][:10],
                "geojson": gj,
            }), 200
    except psycopg2.Error as exc:
        app.logger.error("Routing query error: %s", exc)
        return jsonify({"error": "Routing query failed."}), 500
    finally:
        conn.close()


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
