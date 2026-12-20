#!/usr/bin/env python3
"""Step 4B: DuckDB <-> PostGIS bi-directional bridge & GeoParquet export.

- Mounts cb_sdss read-only as sdss_reader via DuckDB postgres extension.
- Calls sdss_api.fn_score_cb_mcda() server-side and writes compressed GeoParquet.
- Compares disk footprint: GeoJSON vs. GeoPackage vs. GeoParquet.
- Benchmarks GeoPandas vs. DuckDB spatial join + verifies RTREE_INDEX_SCAN & always_xy := true.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import duckdb
import geopandas as gpd

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
import log_helper as lh  # noqa: E402

STAGE = "STEP4B_DUCKDB_GEOPARQUET"
STAGE_LOG = "05_duckdb_geoparquet.log"

GPKG_PATH = PROJECT_DIR / "data" / "derived" / "siting_review.gpkg"
PARQ_DIR = PROJECT_DIR / "data" / "derived" / "geoparquet"
PARQ_DIR.mkdir(parents=True, exist_ok=True)
RESULTS_DIR = PROJECT_DIR / "results"


def log(msg: str) -> None:
    lh.log_master(STAGE, msg, PROJECT_DIR)
    lh.log_stage(STAGE_LOG, msg, PROJECT_DIR)


def main():
    log("=== STARTING STEP 4B: DUCKDB <-> POSTGIS BRIDGE & GEOPARQUET BENCHMARK ===")
    con = duckdb.connect()
    con.execute("SET threads = 1; SET memory_limit = '1GB';")
    log(f"DuckDB version: {duckdb.__version__}")
    for ext in ("spatial", "postgres"):
        try:
            con.execute(f"LOAD {ext};")
            log(f"Loaded pre-installed DuckDB extension: {ext}")
        except Exception as e:
            log(f"DuckDB extension '{ext}' not cached locally ({e}); attempting INSTALL...")
            try:
                con.execute(f"INSTALL {ext}; LOAD {ext};")
                log(f"Installed & loaded DuckDB extension: {ext}")
            except Exception as e2:
                log(f"WARN: DuckDB extension '{ext}' unavailable offline: {e2}")

    # Check which extensions actually loaded
    exts = {r[0]: r[1] for r in con.execute("SELECT extension_name, loaded FROM duckdb_extensions();").fetchall()}
    has_spatial = exts.get("spatial", False)
    has_postgres = exts.get("postgres", False) or exts.get("postgres_scanner", False)
    log(f"Extension status: spatial={has_spatial}, postgres={has_postgres} (loaded={[k for k,v in exts.items() if v]})")

    metrics = {"duckdb_version": duckdb.__version__, "extensions_loaded": {"spatial": has_spatial, "postgres": has_postgres}}

    if has_spatial and has_postgres:
        con.execute("""
            ATTACH 'host=127.0.0.1 port=5432 dbname=cb_sdss user=sdss_reader password=sdss_readonly_2026'
            AS pg_cb (TYPE postgres, READ_ONLY);
        """)
        out_sites = PARQ_DIR / "cb_sites_mcda.parquet"
        con.execute(f"""
            COPY (
                SELECT unit_id, unit_name, county_name, zoning_code, net_acres,
                       sep_gain_m, added_land_ac, workers_30min, moe90_30min,
                       sdss_score, overall_rank,
                       ST_GeomFromWKB(geom_wkb) AS geometry
                FROM postgres_query(
                    'pg_cb',
                    'SELECT unit_id, unit_name, county_name, zoning_code, net_acres,
                            sep_gain_m, added_land_ac, workers_30min, moe90_30min,
                            sdss_score, overall_rank,
                            ST_AsBinary(geom_wgs84) AS geom_wkb
                     FROM sdss_api.fn_score_cb_mcda(0.25, 0.15, 0.20, 0.20, 0.20, 0.0, ''wlc'')'
                )
            ) TO '{out_sites}' (FORMAT PARQUET);
        """)
        chk = con.execute(f"SELECT COUNT(*), ROUND(AVG(sdss_score), 4) FROM read_parquet('{out_sites}');").fetchone()
        log(f"Exported PostGIS fn_score_cb_mcda -> {out_sites.name} ({out_sites.stat().st_size/1024:.1f} KB) | rows={chk[0]} | mean_score={chk[1]}")
        metrics["cb_sites_parquet"] = {"bytes": out_sites.stat().st_size, "rows": int(chk[0]), "mean_score": float(chk[1])}

        # Export qualifying parcels & full parcel layer for benchmark
        out_parc = PARQ_DIR / "cb_parcels.parquet"
        con.execute(f"""
            CREATE TABLE parcel_mem AS SELECT * FROM ST_Read('{GPKG_PATH}', layer='parcel');
            CREATE TABLE site_mem AS SELECT * FROM ST_Read('{GPKG_PATH}', layer='site');
            COPY parcel_mem TO '{out_parc}' (FORMAT PARQUET);
        """)
        con.execute("CREATE INDEX idx_parcel_rtree ON parcel_mem USING RTREE (geom);")
        plan_rows = con.execute("""
            EXPLAIN SELECT TAXPIN FROM parcel_mem
            WHERE ST_Intersects(geom, ST_MakeEnvelope(263000, 4559000, 264500, 4560500));
        """).fetchall()
        plan_txt = "\n".join(str(r[1]) for r in plan_rows)
        has_rtree = "RTREE_INDEX_SCAN" in plan_txt
        log(f"DuckDB R-Tree verification -> RTREE_INDEX_SCAN detected: {has_rtree}")
        metrics["duckdb_rtree_scan_detected"] = has_rtree

        # Benchmark GeoPandas vs DuckDB spatial join (sites x parcels within 500 m bbox approx / intersects)
        t0 = time.perf_counter()
        gpd_p = gpd.read_file(GPKG_PATH, layer="parcel")
        gpd_s = gpd.read_file(GPKG_PATH, layer="site")
        gpd_s_buf = gpd_s.copy()
        gpd_s_buf["geometry"] = gpd_s_buf.geometry.buffer(500.0)
        gpd_j = gpd.sjoin(gpd_s_buf[["name", "geometry"]], gpd_p[["TAXPIN", "geometry"]], predicate="intersects")
        gpd_cnt = gpd_j.groupby("name")["TAXPIN"].count()
        t_gpd = time.perf_counter() - t0

        t0 = time.perf_counter()
        duck_cnt = con.execute("""
            SELECT s.name, COUNT(p.TAXPIN) AS cnt
            FROM site_mem AS s
            LEFT JOIN parcel_mem AS p
              ON ST_Intersects(ST_Buffer(s.geom, 500.0), p.geom)
            GROUP BY s.name;
        """).fetchall()
        t_duck = time.perf_counter() - t0
        speedup = t_gpd / t_duck if t_duck > 0 else 0.0
        log(f"Benchmark GeoPandas={t_gpd:.3f}s | DuckDB+GeoParquet={t_duck:.3f}s | speedup={speedup:.2f}x")
        metrics["benchmark_site_parcel_500m"] = {
            "geopandas_sec": round(t_gpd, 3),
            "duckdb_parquet_sec": round(t_duck, 3),
            "speedup_x": round(speedup, 2),
            "gpd_pairs": int(gpd_cnt.sum()),
            "duck_pairs": int(sum(r[1] for r in duck_cnt)),
        }

        # Verify always_xy := true on Mills County CB01 center point
        pt_flip = con.execute("SELECT ST_AsText(ST_Transform(ST_Point(-95.840, 41.220), 'EPSG:4326', 'EPSG:26915'));").fetchone()[0]
        pt_ok = con.execute("SELECT ST_AsText(ST_Transform(ST_Point(-95.840, 41.220), 'EPSG:4326', 'EPSG:26915', always_xy := true));").fetchone()[0]
        log(f"DuckDB axis-order audit | omitted always_xy: {pt_flip} | with always_xy:=true: {pt_ok}")
        metrics["axis_order_audit"] = {"without_always_xy": pt_flip, "with_always_xy": pt_ok}

        # Storage footprint comparison (parcels)
        raw_p_bytes = (PROJECT_DIR / "data" / "raw" / "parcels.geojson").stat().st_size + (PROJECT_DIR / "data" / "raw" / "parcel_context.geojson").stat().st_size + (PROJECT_DIR / "data" / "raw" / "parcels_mills.geojson").stat().st_size + (PROJECT_DIR / "data" / "raw" / "parcel_context_mills.geojson").stat().st_size
        pq_p_bytes = out_parc.stat().st_size
        log(f"Storage comparison (all 26,208 parcels): Raw GeoJSON={raw_p_bytes/1024:.1f} KB vs GeoParquet={pq_p_bytes/1024:.1f} KB ({raw_p_bytes/pq_p_bytes:.1f}x smaller)")
        metrics["storage_comparison_parcels"] = {
            "raw_geojson_kb": round(raw_p_bytes / 1024, 1),
            "geoparquet_kb": round(pq_p_bytes / 1024, 1),
            "gpkg_total_kb": round(GPKG_PATH.stat().st_size / 1024, 1),
            "compression_ratio_vs_geojson": round(raw_p_bytes / pq_p_bytes, 2),
        }
    else:
        log("WARN: Skipping PostGIS-DuckDB extension bridge because required DuckDB extensions were unavailable.")

    con.close()
    (RESULTS_DIR / "duckdb_bridge_metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    lh.update_audit("step4b_duckdb_geoparquet", metrics, PROJECT_DIR)
    log("=== STEP 4B COMPLETE ===")


if __name__ == "__main__":
    main()
