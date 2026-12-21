#!/usr/bin/env python3
"""Step 6A: Build Council_Bluffs_Final_SDSS.qgz with relative paths via PyQGIS (offscreen),
apply CB_Sites_Suitability.qml, verify 0 broken layers, and confirm .model3 loads cleanly.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsFillSymbol,
    QgsLineSymbol,
    QgsMarkerSymbol,
    QgsProcessingModelAlgorithm,
    QgsProject,
    QgsRasterLayer,
    QgsSingleSymbolRenderer,
    QgsVectorLayer,
)

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
import log_helper as lh  # noqa: E402

STAGE = "STEP6_QGIS_PROJECT"
STAGE_LOG = "08_qgis_and_figures.log"

GPKG = PROJECT_DIR / "data" / "derived" / "siting_review.gpkg"
NAIP = PROJECT_DIR / "data" / "derived" / "naip_2025_council_bluffs.tif"
SLOPE10 = PROJECT_DIR / "data" / "derived" / "slope_10m_pct_grass.tif"
QML_SITES = PROJECT_DIR / "models" / "CB_Sites_Suitability.qml"
MODEL3 = PROJECT_DIR / "models" / "Council_Bluffs_SDSS_Screening_WLC.model3"
SITES_SCORED_JSON = PROJECT_DIR / "results" / "live_api_scores" / "balanced.json"
QUAL_GJ = PROJECT_DIR / "results" / "qualifying_parcels.geojson"
MILLS_A2_GJ = PROJECT_DIR / "results" / "mills_a2_context.geojson"
ADJ_GJ = PROJECT_DIR / "results" / "adjoining_parcels.geojson"
SEP_GJ = PROJECT_DIR / "results" / "layout_sep_lines.geojson"
OUT_QGZ = PROJECT_DIR / "results" / "Council_Bluffs_Final_SDSS.qgz"


def log(msg: str) -> None:
    lh.log_master(STAGE, msg, PROJECT_DIR)
    lh.log_stage(STAGE_LOG, msg, PROJECT_DIR)


def style_fill(lyr: QgsVectorLayer, fill: str, stroke: str, width: str = "0.4", style: str = "solid"):
    sym = QgsFillSymbol.createSimple({
        "color": fill,
        "outline_color": stroke,
        "outline_width": width,
        "outline_style": style,
    })
    lyr.setRenderer(QgsSingleSymbolRenderer(sym))


def style_line(lyr: QgsVectorLayer, color: str, width: str = "0.6", style: str = "solid"):
    sym = QgsLineSymbol.createSimple({"line_color": color, "line_width": width, "line_style": style})
    lyr.setRenderer(QgsSingleSymbolRenderer(sym))


def main():
    log("=== BUILDING Council_Bluffs_Final_SDSS.qgz VIA PYQGIS ===")
    qgs = QgsApplication([], False)
    qgs.initQgis()
    try:
        proj = QgsProject.instance()
        proj.clear()
        proj.setCrs(QgsCoordinateReferenceSystem("EPSG:26915"))
        proj.setTitle("Council Bluffs Data Center Siting SDSS (Final)")
        proj.writeEntry("Paths", "/Absolute", False)

        # Save project path early so relative path resolution works nicely
        layers_info = []

        def add_vec(uri: str, name: str, provider: str = "ogr"):
            vl = QgsVectorLayer(uri, name, provider)
            if not vl.isValid():
                raise RuntimeError(f"Broken vector layer: {name} ({uri})")
            proj.addMapLayer(vl)
            layers_info.append({"name": name, "features": vl.featureCount(), "crs": vl.crs().authid(), "valid": vl.isValid()})
            return vl

        def add_ras(path: Path, name: str):
            rl = QgsRasterLayer(str(path), name, "gdal")
            if not rl.isValid():
                raise RuntimeError(f"Broken raster layer: {name} ({path})")
            proj.addMapLayer(rl)
            layers_info.append({"name": name, "width": rl.width(), "height": rl.height(), "crs": rl.crs().authid(), "valid": rl.isValid()})
            return rl

        # Top-down draw order added bottom-up? QGIS displays top added first in legend tree
        # Add scored sites first (top of layer tree)
        if SITES_SCORED_JSON.exists():
            vl_sites = add_vec(str(SITES_SCORED_JSON), "Shortlisted Sites - WLC Score (CB01-CB10)")
            msg, ok = vl_sites.loadNamedStyle(str(QML_SITES))
            log(f"Applied CB_Sites_Suitability.qml -> ok={ok} ({msg})")
            vl_sites.triggerRepaint()
        else:
            vl_sites = add_vec(f"{GPKG}|layername=site", "Shortlisted Sites (CB01-CB10)")
            style_fill(vl_sites, "43,140,190,150", "20,54,93,255", "0.7")

        vl_ent = add_vec(f"{GPKG}|layername=site_entrance", "Verified Site Entrances")
        vl_ent.setRenderer(QgsSingleSymbolRenderer(QgsMarkerSymbol.createSimple({"name": "circle", "color": "250,204,21,255", "outline_color": "20,54,93,255", "size": "2.6"})))

        vl_sep = add_vec(str(SEP_GJ), "Nearest-Residence Separation Lines")
        style_line(vl_sep, "194,65,12,255", "0.6", "dash")

        vl_lay = add_vec(f"{GPKG}|layername=layout", "Hypothetical 10.0 ac Layouts (Baseline/Wider)")
        style_fill(vl_lay, "15,118,110,95", "20,54,93,255", "0.6")

        vl_adj = add_vec(str(ADJ_GJ), "Adjoining Acquisition Parcels (CB09)")
        style_fill(vl_adj, "251,146,60,85", "194,65,12,255", "0.6", "dash")

        vl_a2 = add_vec(str(MILLS_A2_GJ), "Mills Co. A-2 Context (Rezoning Required)")
        style_fill(vl_a2, "253,230,138,110", "180,83,9,255", "0.5", "dash")

        vl_qual = add_vec(str(QUAL_GJ), "Qualifying >=15 ac P-I/I-2 Parcels")
        style_fill(vl_qual, "203,213,225,115", "71,85,105,255", "0.35")

        vl_tx = add_vec(f"{GPKG}|layername=transmission_line", "Transmission Lines (2024 Archive)")
        style_line(vl_tx, "124,58,237,220", "0.55")

        vl_cb = add_vec(f"{GPKG}|layername=city_boundary", "Council Bluffs City Limit (Iowa DOT)")
        style_fill(vl_cb, "0,0,0,0", "20,54,93,255", "0.9", "dash")

        vl_cnty = add_vec(f"{GPKG}|layername=county_boundary", "County Boundaries (19155 & 19129)")
        style_fill(vl_cnty, "0,0,0,0", "100,116,139,255", "0.5", "dot")

        vl_fld = add_vec(f"{GPKG}|layername=flood_zone", "FEMA Flood Hazard Zones")
        style_fill(vl_fld, "56,189,248,60", "3,105,161,120", "0.2")
        proj.layerTreeRoot().findLayer(vl_fld.id()).setItemVisibilityChecked(False)

        vl_wet = add_vec(f"{GPKG}|layername=wetland", "USFWS NWI Wetlands (1982/2005)")
        style_fill(vl_wet, "20,184,166,70", "15,118,110,130", "0.2")
        proj.layerTreeRoot().findLayer(vl_wet.id()).setItemVisibilityChecked(False)

        vl_pad = add_vec(f"{GPKG}|layername=protected_area", "USGS PAD-US Protected Lands")
        style_fill(vl_pad, "74,222,128,60", "22,163,74,140", "0.25")
        proj.layerTreeRoot().findLayer(vl_pad.id()).setItemVisibilityChecked(False)

        if SLOPE10.exists():
            rl_slp = add_ras(SLOPE10, "GRASS 10 m Percent Slope")
            proj.layerTreeRoot().findLayer(rl_slp.id()).setItemVisibilityChecked(False)

        if NAIP.exists():
            add_ras(NAIP, "2025 NAIP Aerial Imagery (0.6 m)")

        ok_save = proj.write(str(OUT_QGZ))
        if not ok_save:
            raise RuntimeError(f"Failed writing {OUT_QGZ}")
        log(f"Saved {OUT_QGZ.name} ({OUT_QGZ.stat().st_size / 1024:.1f} KB) with {len(layers_info)} valid layers.")

        # Re-open project to verify 0 broken layers on disk
        proj2 = QgsProject.instance()
        proj2.clear()
        assert proj2.read(str(OUT_QGZ)), "Failed re-reading saved .qgz"
        broken = [l.name() for l in proj2.mapLayers().values() if not l.isValid()]
        log(f"Re-read verification: total_layers={len(proj2.mapLayers())}, broken={len(broken)}")
        if broken:
            raise RuntimeError(f"Broken layers after re-read: {broken}")

        # Verify .model3 loads cleanly in QgsProcessingModelAlgorithm
        mdl = QgsProcessingModelAlgorithm()
        mdl_ok = mdl.fromFile(str(MODEL3))
        log(f"Graphical Modeler check ({MODEL3.name}): loaded={mdl_ok}, name='{mdl.displayName()}', params={len(mdl.parameterDefinitions())}, children={len(mdl.childAlgorithms())}")
        if not mdl_ok:
            raise RuntimeError(f"Failed loading {MODEL3}")

        summary = {
            "qgz_path": str(OUT_QGZ.relative_to(PROJECT_DIR)),
            "qgz_kb": round(OUT_QGZ.stat().st_size / 1024.0, 1),
            "layer_count": len(layers_info),
            "broken_layers": 0,
            "model3_loaded": mdl_ok,
            "model3_name": mdl.displayName(),
            "model3_params": len(mdl.parameterDefinitions()),
            "model3_children": len(mdl.childAlgorithms()),
            "qml_applied": bool(ok) if SITES_SCORED_JSON.exists() else False,
            "layers": layers_info,
        }
        (PROJECT_DIR / "results" / "qgis_project_audit.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        lh.update_audit("step6_qgis_project", {
            "layer_count": len(layers_info), "broken_layers": 0, "model3_loaded": mdl_ok, "qml_applied": summary["qml_applied"]
        }, PROJECT_DIR)
        log("=== STEP 6A QGIS PROJECT COMPLETE ===")
    finally:
        qgs.exitQgis()


if __name__ == "__main__":
    main()
