#!/usr/bin/env python3
"""PostGIS -> GitHub Pages Static Export Bridge for Council Bluffs SDSS.

Exports pruned 5-decimal EPSG:4326 GeoJSON/JSON snapshots strictly as read-only
`sdss_reader` into web/docs/data/ so the frontend works identically with zero backend.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import psycopg2

WEB_DIR = Path(__file__).resolve().parent
DATA_DIR = WEB_DIR / "docs" / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
PROJECT_DIR = WEB_DIR.parent
sys.path.insert(0, str(PROJECT_DIR / "scripts"))
import log_helper as lh  # noqa: E402

STAGE = "STEP5_STATIC_EXPORT"
STAGE_LOG = "07_static_export_parity.log"

ORIGINS = {
    "downtown_omaha": ("Downtown Omaha, NE", -95.9345, 41.2565),
    "south_omaha": ("South Omaha, NE", -95.9460, 41.2090),
    "bellevue": ("Bellevue, NE", -95.8908, 41.1544),
    "west_omaha": ("West Omaha, NE", -96.1050, 41.2580),
}


def log(msg: str) -> None:
    lh.log_master(STAGE, msg, PROJECT_DIR)
    lh.log_stage(STAGE_LOG, msg, PROJECT_DIR)


def write_json(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, separators=(",", ":")), encoding="utf-8")
    log(f"Exported {path.name:28s} -> {path.stat().st_size / 1024:7.1f} KB")


def main():
    conn = psycopg2.connect(
        host=os.getenv("PGHOST", "127.0.0.1"),
        port=int(os.getenv("PGPORT", "5432")),
        dbname=os.getenv("PGDATABASE", "cb_sdss"),
        user=os.getenv("PGUSER", "sdss_reader"),
        # Local OSGeo-Live classroom read-only role; override via PGPASSWORD in production
        password=os.getenv("PGPASSWORD", "sdss_readonly_2026"),
    )
    try:
        with conn.cursor() as cur:
            # 1. Base site GeoJSON with 6-decimal sub-scores for exact 4-decimal client parity
            cur.execute("""
                SELECT jsonb_build_object(
                    'type', 'FeatureCollection',
                    'features', COALESCE(jsonb_agg(
                        jsonb_build_object(
                            'type', 'Feature',
                            'geometry', ST_AsGeoJSON(ST_Multi(ST_Transform(ST_SimplifyPreserveTopology(u.geom, 2), 4326)), 5)::jsonb,
                            'properties', jsonb_build_object(
                                'unit_id', u.unit_id,
                                'unit_name', u.unit_name,
                                'county_name', u.county_name,
                                'county_fips', u.county_fips,
                                'taxpin', u.taxpin,
                                'zoning_code', u.zoning_code,
                                'propclass', u.propclass,
                                'parcel_acres', u.parcel_acres,
                                'zoned_acres', u.zoned_acres,
                                'net_acres', u.net_acres,
                                'slope_mean_pct', m.slope_mean_pct,
                                'slope_30m_pct', m.slope_30m_pct,
                                'sfha_ac', m.sfha_ac,
                                'flood_gap_ac', m.flood_gap_ac,
                                'wet_ac', m.wet_ac,
                                'pad_ac', m.pad_ac,
                                'res500', m.res500,
                                'res1000', m.res1000,
                                'street_dist_m', m.street_dist_m,
                                'tx_dist_m', m.tx_dist_m,
                                'tx_volt_kv', m.tx_volt_kv,
                                'tx_status', m.tx_status,
                                'baseline_sep_m', m.baseline_sep_m,
                                'wider_sep_m', m.wider_sep_m,
                                'sep_gain_m', m.sep_gain_m,
                                'baseline_land_ac', m.baseline_land_ac,
                                'wider_land_ac', m.wider_land_ac,
                                'added_land_ac', m.added_land_ac,
                                'sep_complete', m.sep_complete,
                                'workers_30min', m.workers_30min,
                                'moe90_30min', m.moe90_30min,
                                'tracts_30min', m.tracts_30min,
                                'ne_tracts_30min', m.ne_tracts_30min,
                                'workers_slow', m.workers_slow,
                                'workers_fast', m.workers_fast,
                                'utility_power', c.utility_power_status,
                                'utility_water', c.utility_water_status,
                                'utility_sewer', c.utility_sewer_status,
                                'f_separation', ROUND(m.f_separation::numeric, 6),
                                'f_land_eff', ROUND(m.f_land_eff::numeric, 6),
                                'f_env_hazard', ROUND(m.f_env_hazard::numeric, 6),
                                'f_infra_prox', ROUND(m.f_infra_prox::numeric, 6),
                                'f_workforce', ROUND(m.f_workforce::numeric, 6),
                                'entrance_lon', m.entrance_lon,
                                'entrance_lat', m.entrance_lat
                            )
                        ) ORDER BY u.unit_id ASC
                    ), '[]'::jsonb)
                )
                FROM sdss_api.spatial_units u
                JOIN sdss_api.unit_metrics m USING (unit_id)
                JOIN sdss_api.feasibility_constraints c USING (unit_id);
            """)
            base_fc = cur.fetchone()[0]
            write_json(DATA_DIR / "cb_sites_base.geojson", base_fc)

            # 2. Layouts (baseline, wider, adjoining parcels, nearest-res connector lines)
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
            write_json(DATA_DIR / "cb_layouts.geojson", cur.fetchone()[0])

            # 3. Context layers (city boundary, Mills boundary, Mills A-2 context, qualifying parcels)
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
            write_json(DATA_DIR / "cb_context.geojson", cur.fetchone()[0])

            # 4. 30-min isochrones bundle keyed by unit_id
            cur.execute("""
                SELECT jsonb_object_agg(
                    site_code,
                    jsonb_build_object(
                        'type', 'Feature',
                        'geometry', ST_AsGeoJSON(ST_SimplifyPreserveTopology(geom, 0.0008), 5)::jsonb,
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
                )
                FROM sdss_api.site_isochrones_30min;
            """)
            write_json(DATA_DIR / "cb_isochrones.json", cur.fetchone()[0])

            # 5. Pre-computed Omaha->Site routes (normal + I-480 bridge closed) for representative origins & sites
            # Export Downtown Omaha -> ALL 10 sites + other 3 origins -> CB01, CB02, CB04 & CB09 (keeps static JSON lean)
            routes = {}
            pairs = []
            for f in base_fc["features"]:
                p = f["properties"]
                uid = p["unit_id"]
                pairs.append(("downtown_omaha", uid, p["entrance_lon"], p["entrance_lat"]))
                if uid in ("CB01", "CB02", "CB04", "CB09"):
                    for ok in ("south_omaha", "bellevue", "west_omaha"):
                        pairs.append((ok, uid, p["entrance_lon"], p["entrance_lat"]))

            for ok, uid, dlon, dlat in pairs:
                _, olon, olat = ORIGINS[ok]
                for close_b in (False, True):
                    cur.execute("""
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
                                            'seq', seq, 'street', street_name, 'total_sec', total_sec
                                        )
                                    ) ORDER BY seq
                                ), '[]'::jsonb)
                            )
                        FROM sdss_api.fn_route_cb_corridor(%s, %s, %s, %s, %s);
                    """, (olon, olat, dlon, dlat, close_b))
                    segs, tsec, streets, gj = cur.fetchone()
                    routes[f"{ok}_{uid}_{str(close_b).lower()}"] = {
                        "segments": int(segs),
                        "total_sec": float(tsec),
                        "total_min": round(float(tsec) / 60.0, 2),
                        "close_bridge": close_b,
                        "streets": [s for s in streets if s][:10],
                        "geojson": gj,
                    }
            write_json(DATA_DIR / "cb_routes_scenarios.json", routes)

        total_kb = sum(p.stat().st_size for p in DATA_DIR.glob("*") if p.is_file()) / 1024.0
        log(f"TOTAL STATIC BUNDLE SIZE: {total_kb:.1f} KB")
        lh.update_audit("step5_static_bundle_kb", round(total_kb, 1), PROJECT_DIR)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
