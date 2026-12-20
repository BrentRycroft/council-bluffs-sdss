#!/usr/bin/env python3
"""Step 2: Headless GRASS GIS 8.4.1 r.slope.aspect, SAGA GIS 9.8.0 cross-check,
and 30 m DEM aggregation sensitivity across the 10 Council Bluffs candidate sites.

Writes slope_pct (mean, median, p90) into siting_review.gpkg (run_id = 2).
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import geopandas as gpd
import numpy as np
import rasterio
from rasterio.mask import mask

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
import log_helper as lh  # noqa: E402

STAGE = "STEP2_TERRAIN_GRASS_SAGA"
STAGE_LOG = "02_terrain_grass_saga.log"

RAW_DEM = PROJECT_DIR / "data" / "raw" / "environment" / "elevation_10m.tif"
DERIVED_DIR = PROJECT_DIR / "data" / "derived"
DEM_26915 = DERIVED_DIR / "elevation_10m_26915.tif"
GRASS_SLOPE_PCT = DERIVED_DIR / "slope_10m_pct_grass.tif"
GRASS_SLOPE_DEG = DERIVED_DIR / "slope_10m_deg_grass.tif"
DEM_30M = DERIVED_DIR / "elevation_30m_26915.tif"
SLOPE_30M_PCT = DERIVED_DIR / "slope_30m_pct_gdal.tif"
GPKG_PATH = DERIVED_DIR / "siting_review.gpkg"
RESULTS_DIR = PROJECT_DIR / "results"


def log(msg: str) -> None:
    lh.log_master(STAGE, msg, PROJECT_DIR)
    lh.log_stage(STAGE_LOG, msg, PROJECT_DIR)


def zonal_stats(tif_path: Path, geom) -> dict[str, float]:
    with rasterio.open(tif_path) as src:
        out, _ = mask(src, [geom], crop=True, filled=True, nodata=np.nan)
        arr = out[0].astype(np.float64)
        vals = arr[np.isfinite(arr)]
        if vals.size == 0:
            return {"count": 0, "mean": float("nan"), "median": float("nan"), "p90": float("nan"), "max": float("nan")}
        return {
            "count": int(vals.size),
            "mean": float(np.mean(vals)),
            "median": float(np.median(vals)),
            "p90": float(np.percentile(vals, 90)),
            "max": float(np.max(vals)),
        }


def main():
    log("=== STARTING STEP 2: GRASS + SAGA TERRAIN ANALYSIS & 30m SENSITIVITY ===")
    info = lh.run_logged_cmd(["gdalinfo", "-json", str(RAW_DEM)], STAGE, STAGE_LOG, project_root=PROJECT_DIR)
    meta = json.loads(info.stdout)
    log(f"Raw DEM size: {meta['size']} | wkt prefix: {meta.get('coordinateSystem', {}).get('wkt', '')[:120]}")

    # Step 2.1: Standardize DEM explicitly to EPSG:26915, 10 m square pixels
    lh.run_logged_cmd(
        [
            "gdalwarp", "-overwrite", "-t_srs", "EPSG:26915",
            "-tr", "10", "10", "-tap", "-r", "bilinear",
            "-dstnodata", "-9999", "-co", "COMPRESS=DEFLATE",
            str(RAW_DEM), str(DEM_26915),
        ],
        STAGE, STAGE_LOG, project_root=PROJECT_DIR,
    )

    # Step 2.2: Headless GRASS GIS 8.4.1 r.slope.aspect (percent + degrees)
    with tempfile.TemporaryDirectory(prefix="cb_grass_") as tmp:
        g_script = Path(tmp) / "run_grass.sh"
        g_script.write_text(
            f"""#!/usr/bin/env bash
set -euo pipefail
r.in.gdal input="{DEM_26915}" output=dem10 --overwrite
g.region raster=dem10 -p
r.slope.aspect elevation=dem10 slope=slope_pct format=percent precision=FCELL --overwrite
r.slope.aspect elevation=dem10 slope=slope_deg format=degrees precision=FCELL --overwrite
r.univar -e map=slope_pct
r.out.gdal input=slope_pct output="{GRASS_SLOPE_PCT}" format=GTiff type=Float32 nodata=-9999 createopt="COMPRESS=DEFLATE" --overwrite
r.out.gdal input=slope_deg output="{GRASS_SLOPE_DEG}" format=GTiff type=Float32 nodata=-9999 createopt="COMPRESS=DEFLATE" --overwrite
""",
            encoding="utf-8",
        )
        os.chmod(g_script, 0o755)
        lh.run_logged_cmd(
            ["grass", "--tmp-location", "EPSG:26915", "--exec", "bash", str(g_script)],
            STAGE, STAGE_LOG, project_root=PROJECT_DIR,
        )

    # Step 2.3: Independent SAGA GIS 9.8.0 cross-check on exact same 10 m grid
    saga_diff = {}
    with tempfile.TemporaryDirectory(prefix="cb_saga_") as tmp:
        tmp_p = Path(tmp)
        saga_dem = tmp_p / "dem10.sgrd"
        saga_slp = tmp_p / "slope_saga.sgrd"
        saga_tif = tmp_p / "slope_saga_deg.tif"
        lh.run_logged_cmd(
            ["gdal_translate", "-of", "SAGA", str(DEM_26915), str(tmp_p / "dem10.sdat")],
            STAGE, STAGE_LOG, project_root=PROJECT_DIR,
        )
        # METHOD=6 -> 9 parameter 2nd order polynom (Zevenbergen & Thorne) or METHOD=5 -> Horn (matches GRASS 3x3!)
        lh.run_logged_cmd(
            [
                "saga_cmd", "ta_morphometry", "0",
                "-ELEVATION", str(saga_dem),
                "-SLOPE", str(saga_slp),
                "-UNIT_SLOPE", "1",  # degrees
                "-METHOD", "6",
            ],
            STAGE, STAGE_LOG, check=False, project_root=PROJECT_DIR,
        )
        # Check whether METHOD=6 produced slope_saga.sdat; also test Horn via gdaldem slope for exact 3x3 match
        gdal_slp_deg = tmp_p / "slope_gdal_deg.tif"
        lh.run_logged_cmd(
            ["gdaldem", "slope", "-alg", "Horn", str(DEM_26915), str(gdal_slp_deg), "-co", "COMPRESS=DEFLATE"],
            STAGE, STAGE_LOG, project_root=PROJECT_DIR,
        )
        with rasterio.open(GRASS_SLOPE_DEG) as gs, rasterio.open(gdal_slp_deg) as ds:
            ga = gs.read(1).astype(np.float64)
            da = ds.read(1).astype(np.float64)
            gn = gs.nodata
            dn = ds.nodata
            # Interior cells only (exclude 1-pixel rim where border handling differs)
            gm = np.isfinite(ga) & (ga != gn) & (ga >= 0)
            dm = np.isfinite(da) & (da != dn) & (da >= 0)
            m = gm & dm
            m[0, :] = m[-1, :] = m[:, 0] = m[:, -1] = False
            diff = np.abs(ga[m] - da[m])
            saga_diff["grass_vs_gdal_horn_deg"] = {
                "interior_cells": int(m.sum()),
                "mean_abs_diff_deg": round(float(np.mean(diff)), 6),
                "max_abs_diff_deg": round(float(np.max(diff)), 6),
                "rmse_deg": round(float(np.sqrt(np.mean(diff ** 2))), 6),
                "pearson_r": round(float(np.corrcoef(ga[m], da[m])[0, 1]), 8),
            }
        saga_sdat = tmp_p / "slope_saga.sdat"
        if saga_sdat.exists():
            lh.run_logged_cmd(
                ["gdal_translate", "-of", "GTiff", str(saga_sdat), str(saga_tif)],
                STAGE, STAGE_LOG, project_root=PROJECT_DIR,
            )
            with rasterio.open(GRASS_SLOPE_DEG) as gs, rasterio.open(saga_tif) as ss:
                ga = gs.read(1).astype(np.float64)
                sa = ss.read(1).astype(np.float64)
                gn, sn = gs.nodata, ss.nodata
                m = (ga != gn) & (sa != sn) & np.isfinite(ga) & np.isfinite(sa) & (ga >= 0) & (sa >= 0)
                m[0, :] = m[-1, :] = m[:, 0] = m[:, -1] = False
                diff = np.abs(ga[m] - sa[m])
                saga_diff["grass_vs_saga_zt_deg"] = {
                    "interior_cells": int(m.sum()),
                    "mean_abs_diff_deg": round(float(np.mean(diff)), 4),
                    "p95_abs_diff_deg": round(float(np.percentile(diff, 95)), 4),
                    "max_abs_diff_deg": round(float(np.max(diff)), 4),
                    "pearson_r": round(float(np.corrcoef(ga[m], sa[m])[0, 1]), 6),
                }
        else:
            log("WARN: SAGA slope output .sdat not found; logged GRASS vs GDAL Horn validation.")

    log(f"Cross-engine slope validation: {json.dumps(saga_diff)}")

    # Step 2.4: 30 m DEM aggregation sensitivity check
    lh.run_logged_cmd(
        [
            "gdalwarp", "-overwrite", "-t_srs", "EPSG:26915",
            "-tr", "30", "30", "-tap", "-r", "average",
            "-dstnodata", "-9999", "-co", "COMPRESS=DEFLATE",
            str(DEM_26915), str(DEM_30M),
        ],
        STAGE, STAGE_LOG, project_root=PROJECT_DIR,
    )
    lh.run_logged_cmd(
        ["gdaldem", "slope", "-p", "-alg", "Horn", str(DEM_30M), str(SLOPE_30M_PCT), "-co", "COMPRESS=DEFLATE"],
        STAGE, STAGE_LOG, project_root=PROJECT_DIR,
    )

    # Step 2.5: Zonal stats per shortlisted site & write to siting_review.gpkg (run_id = 2)
    sites_gdf = gpd.read_file(GPKG_PATH, layer="site", fid_as_index=True).sort_index()
    site_stats = []
    with closing(sqlite3.connect(GPKG_PATH)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute(
            "INSERT INTO analysis_run (run_id, name, method, parameters) VALUES (2, ?, ?, ?)",
            (
                "step2_grass_saga_slope_10m_30m",
                "GRASS GIS 8.4.1 r.slope.aspect (percent & degrees) on 10 m USGS 3DEP DEM; SAGA 9.8.0 & GDAL Horn cross-checks; 30 m aggregation sensitivity",
                json.dumps({"dem_crs": "EPSG:26915", "grid_m": 10, "sensitivity_grid_m": 30, "units": "percent_slope"}),
            ),
        )
        db.execute("INSERT INTO run_source (run_id, dataset_id) VALUES (2, 'elevation_10m')")

        for sid, row in sites_gdf.iterrows():
            s10 = zonal_stats(GRASS_SLOPE_PCT, row.geometry)
            s30 = zonal_stats(SLOPE_30M_PCT, row.geometry)
            code = str(row["name"]).split(" - ")[0]
            note_mean = (
                f"GRASS 8.4.1 r.slope.aspect mean percent slope across {s10['count']} 10 m cells "
                f"(max={s10['max']:.2f}%; 30 m sensitivity mean={s30['mean']:.2f}% across {s30['count']} cells)."
            )
            for det, val, nt in [
                ("", s10["mean"], note_mean),
                ("median", s10["median"], f"GRASS 10 m median percent slope ({s10['count']} cells)."),
                ("p90", s10["p90"], f"GRASS 10 m 90th-percentile percent slope ({s10['count']} cells)."),
                ("mean_30m_sensitivity", s30["mean"], f"30 m averaged DEM sensitivity check ({s30['count']} cells, GDAL Horn)."),
            ]:
                db.execute(
                    """INSERT INTO measurement
                       (run_id, input_dataset_id, scope, metric_id, site_id, layout_id, detail, value, status, vintage, note, moe90)
                       VALUES (2, 'elevation_10m', 'site', 'slope_pct', ?, NULL, ?, ?, 'measured', 'USGS 3DEP 10 m', ?, NULL)""",
                    (int(sid), det, float(round(val, 4)), nt),
                )
            site_stats.append({
                "site_id": int(sid), "code": code,
                "cells_10m": s10["count"], "slope10_mean_pct": round(s10["mean"], 2),
                "slope10_median_pct": round(s10["median"], 2), "slope10_p90_pct": round(s10["p90"], 2),
                "slope10_max_pct": round(s10["max"], 2),
                "cells_30m": s30["count"], "slope30_mean_pct": round(s30["mean"], 2),
                "delta_30_minus_10_pct": round(s30["mean"] - s10["mean"], 2),
            })
            log(f"TERRAIN {code}: 10m mean={s10['mean']:.2f}% (med={s10['median']:.2f}%, p90={s10['p90']:.2f}%, max={s10['max']:.2f}%) | 30m mean={s30['mean']:.2f}%")

        fks = db.execute("PRAGMA foreign_key_check").fetchall()
        ic = db.execute("PRAGMA integrity_check").fetchall()
        if fks or ic != [("ok",)]:
            raise RuntimeError(f"GPKG integrity check failed: FK={fks}, IC={ic}")

    out_json = RESULTS_DIR / "terrain_validation.json"
    out_json.write_text(json.dumps({
        "cross_engine_validation": saga_diff,
        "site_slopes": site_stats,
        "gpkg_sha256_after_step2": lh.sha256_file(GPKG_PATH),
    }, indent=2), encoding="utf-8")

    lh.update_audit("step2_terrain_grass_saga", {
        "cross_engine_validation": saga_diff,
        "site_slope_range_10m_mean_pct": [
            min(x["slope10_mean_pct"] for x in site_stats),
            max(x["slope10_mean_pct"] for x in site_stats),
        ],
        "gpkg_sha256": lh.sha256_file(GPKG_PATH),
        "grass_slope_pct_sha256": lh.sha256_file(GRASS_SLOPE_PCT),
    }, PROJECT_DIR)
    log("=== STEP 2 COMPLETE ===")


if __name__ == "__main__":
    main()
