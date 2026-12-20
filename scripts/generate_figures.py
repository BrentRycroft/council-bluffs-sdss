#!/usr/bin/env python3
"""Step 6B: Generate 6 crisp 300-DPI publication figures for the Council Bluffs SDSS
Final Technical Report and 3-slide presentation (runs on OSGeo-Live VM with matplotlib/geopandas/rasterio).

Outputs -> output/figures/:
  fig01_study_area_locator.png
  fig02_screening_and_shortlist.png
  fig03_layout_tradeoff_insets.png
  fig04_workforce_30min_catchment.png
  fig05_scenario_sensitivity_charts.png
  fig06_system_architecture_er.png
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import geopandas as gpd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
from matplotlib.lines import Line2D
import numpy as np
import psycopg2
import rasterio
from rasterio.windows import from_bounds
from shapely.geometry import box

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
import log_helper as lh  # noqa: E402

STAGE = "STEP6_FIGURES"
STAGE_LOG = "08_qgis_and_figures.log"

GPKG = PROJECT_DIR / "data" / "derived" / "siting_review.gpkg"
NAIP = PROJECT_DIR / "data" / "derived" / "naip_2025_council_bluffs.tif"
RESULTS = PROJECT_DIR / "results"
FIG_DIR = PROJECT_DIR / "output" / "figures"
FIG_DIR.mkdir(parents=True, exist_ok=True)

NAVY = "#14365d"
TEAL = "#0f766e"
AMBER = "#b45309"
CORAL = "#c2410c"
SLATE = "#475569"
LIGHT = "#eef4f8"

plt.rcParams.update({
    "font.family": "DejaVu Sans",
    "font.size": 8.5,
    "axes.titlesize": 10.5,
    "axes.titleweight": "bold",
    "axes.edgecolor": "#cbd5e1",
    "figure.facecolor": "white",
})


def log(msg: str) -> None:
    lh.log_master(STAGE, msg, PROJECT_DIR)
    lh.log_stage(STAGE_LOG, msg, PROJECT_DIR)


def add_scale_bar_km(ax, x_frac=0.04, y_frac=0.05, km=2.0, text_color="#0f172a"):
    xlim = ax.get_xlim()
    ylim = ax.get_ylim()
    x0 = xlim[0] + (xlim[1] - xlim[0]) * x_frac
    y0 = ylim[0] + (ylim[1] - ylim[0]) * y_frac
    length = km * 1000.0
    h = (ylim[1] - ylim[0]) * 0.012
    ax.add_patch(mpatches.Rectangle((x0, y0), length, h, facecolor=text_color, edgecolor="white", linewidth=0.5, zorder=15))
    ax.text(x0 + length / 2, y0 + h * 1.9, f"{km:g} km", ha="center", va="bottom", fontsize=7, fontweight="bold",
            color=text_color, bbox=dict(boxstyle="round,pad=0.15", facecolor="white", edgecolor="none", alpha=0.8), zorder=16)


def add_north_arrow(ax, x_frac=0.94, y_frac=0.90):
    ax.annotate("N", xy=(x_frac, y_frac + 0.06), xytext=(x_frac, y_frac - 0.02),
                xycoords="axes fraction", ha="center", va="bottom", fontsize=8.5, fontweight="bold", color=NAVY,
                arrowprops=dict(arrowstyle="-|>", color=NAVY, lw=1.6), zorder=20)


def load_pg_scores():
    conn = psycopg2.connect(host="127.0.0.1", port=5432, dbname="cb_sdss", user="sdss_reader", password="sdss_readonly_2026")
    try:
        presets = {
            "Balanced": (0.25, 0.15, 0.20, 0.20, 0.20, "wlc"),
            "Developers": (0.05, 0.30, 0.10, 0.35, 0.20, "wlc"),
            "Residents": (0.55, 0.05, 0.20, 0.10, 0.10, "wlc"),
            "EJ Advocates": (0.45, 0.05, 0.35, 0.05, 0.10, "wlc"),
            "Utilities": (0.05, 0.10, 0.25, 0.50, 0.10, "wlc"),
            "Local Gov.": (0.20, 0.20, 0.25, 0.15, 0.20, "wlc"),
            "Workers & Unions": (0.10, 0.10, 0.10, 0.15, 0.55, "wlc"),
            "Fuzzy-AND": (0.20, 0.20, 0.20, 0.20, 0.20, "fuzzy_and"),
        }
        out = {}
        with conn.cursor() as cur:
            for lbl, params in presets.items():
                cur.execute(
                    "SELECT unit_id, sdss_score, overall_rank, county_name, workers_30min, moe90_30min, workers_slow, workers_fast, slope_mean_pct, slope_30m_pct, sep_gain_m, added_land_ac, sep_complete "
                    "FROM sdss_api.fn_score_cb_mcda(%s,%s,%s,%s,%s,0.0,%s) ORDER BY unit_id;",
                    params,
                )
                out[lbl] = cur.fetchall()
            # Fetch CB02 route normal vs I-480 closed for Figure 4
            cur.execute("SELECT entrance_lon, entrance_lat FROM sdss_api.unit_metrics WHERE unit_id='CB02';")
            dlon, dlat = cur.fetchone()
            cur.execute(
                "SELECT ST_AsEWKB(ST_LineMerge(ST_Collect(geom))) FROM sdss_api.fn_route_cb_corridor(-95.9345, 41.2565, %s, %s, FALSE);",
                (dlon, dlat),
            )
            r_norm_wkb = cur.fetchone()[0]
            cur.execute(
                "SELECT ST_AsEWKB(ST_LineMerge(ST_Collect(geom))) FROM sdss_api.fn_route_cb_corridor(-95.9345, 41.2565, %s, %s, TRUE);",
                (dlon, dlat),
            )
            r_det_wkb = cur.fetchone()[0]
            cur.execute("SELECT site_code, ST_AsEWKB(geom) FROM sdss_api.site_isochrones_30min WHERE site_code='CB01';")
            iso_cb01 = cur.fetchone()[1]
            cur.execute("SELECT site_code, ST_AsEWKB(geom) FROM sdss_api.site_isochrones_30min WHERE site_code='CB02';")
            iso_cb02 = cur.fetchone()[1]
        return out, r_norm_wkb, r_det_wkb, iso_cb01, iso_cb02
    finally:
        conn.close()


def fig01_locator(city, cnty, county_city, tracts, sites):
    fig, (ax_reg, ax_loc) = plt.subplots(1, 2, figsize=(11.2, 5.1), gridspec_kw={"width_ratios": [1.0, 1.18]})
    fig.subplots_adjust(wspace=0.14, left=0.04, right=0.98, top=0.82, bottom=0.12)

    # Left: Regional 8-county IA/NE context
    tracts_26915 = tracts.to_crs("EPSG:26915")
    ne_t = tracts_26915[tracts_26915["STATE"] == "31"]
    ia_t = tracts_26915[tracts_26915["STATE"] == "19"]
    ne_t.plot(ax=ax_reg, color="#e2e8f0", edgecolor="white", linewidth=0.25)
    ia_t.plot(ax=ax_reg, color="#dbeafe", edgecolor="white", linewidth=0.25)
    cnty.boundary.plot(ax=ax_reg, color=SLATE, linewidth=0.9, linestyle=":")
    city.plot(ax=ax_reg, color=TEAL, edgecolor=NAVY, linewidth=1.2, alpha=0.85, zorder=5)
    om_pt = gpd.GeoSeries(gpd.points_from_xy([-95.9345], [41.2565]), crs="EPSG:4326").to_crs("EPSG:26915").iloc[0]
    ax_reg.scatter([om_pt.x], [om_pt.y], s=42, color=CORAL, edgecolor="white", zorder=8)
    ax_reg.text(om_pt.x - 1800, om_pt.y + 1800, "Omaha, NE", fontsize=7.5, fontweight="bold", color=CORAL, ha="right")
    ax_reg.text(om_pt.x + 14000, om_pt.y + 6000, "IA", fontsize=9, fontweight="bold", color=NAVY)
    ax_reg.text(om_pt.x - 28000, om_pt.y + 8000, "NE", fontsize=9, fontweight="bold", color=SLATE)
    ax_reg.set_title("A. Regional 8-County Workforce Context (266 Tracts)")
    ax_reg.set_axis_off()
    add_scale_bar_km(ax_reg, km=15.0)
    add_north_arrow(ax_reg)

    # Right: Council Bluffs study area showing Pottawattamie vs Mills annexation
    xmin, ymin, xmax, ymax = city.total_bounds
    pad = 1200
    pott = cnty[cnty["dataset_id"] == "pottawattamie_county"]
    mills = cnty[cnty["dataset_id"] == "mills_county"]
    mills.plot(ax=ax_loc, color="#fef3c7", edgecolor=AMBER, linewidth=1.1, alpha=0.55)
    pott.plot(ax=ax_loc, color="#f1f5f9", edgecolor=SLATE, linewidth=0.9, alpha=0.65)
    county_city.boundary.plot(ax=ax_loc, color="#64748b", linewidth=1.0, linestyle=":", zorder=4)
    city.boundary.plot(ax=ax_loc, color=NAVY, linewidth=1.9, zorder=6)
    sites.plot(ax=ax_loc, color=TEAL, edgecolor=NAVY, linewidth=0.8, alpha=0.88, zorder=7)
    for _, r in sites.iterrows():
        c = r.geometry.centroid
        code = str(r["name"]).split(" - ")[0]
        off = (6, 4)
        if code == "CB09": off = (6, -9)
        elif code == "CB06": off = (11, -3)
        elif code == "CB07": off = (-26, 4)
        elif code == "CB05": off = (-28, 3)
        ax_loc.annotate(code, (c.x, c.y), xytext=off, textcoords="offset points", fontsize=6.4, fontweight="bold",
                        color=NAVY, bbox=dict(boxstyle="round,pad=0.12", facecolor="white", edgecolor="none", alpha=0.82), zorder=10)
    # Highlight Mills southern annexation box
    ax_loc.annotate("Mills Co. (19129)\nAnnexation (360.45 ac)\nCB01 I-2 + 242.9 ac A-2",
                    xy=(263100, 4560100), xytext=(266400, 4559800),
                    fontsize=6.8, fontweight="bold", color=AMBER,
                    bbox=dict(boxstyle="round,pad=0.25", facecolor="#fffbeb", edgecolor=AMBER, lw=0.8),
                    arrowprops=dict(arrowstyle="->", color=AMBER, lw=1.0), zorder=12)
    ax_loc.set_xlim(xmin - pad, xmax + pad + 1800)
    ax_loc.set_ylim(ymin - pad, ymax + pad)
    ax_loc.set_title("B. Iowa DOT City Limit and County Boundary Alignment")
    ax_loc.set_axis_off()
    add_scale_bar_km(ax_loc, km=2.0)
    add_north_arrow(ax_loc)

    handles = [
        mpatches.Patch(facecolor="#dbeafe", edgecolor=SLATE, label="Iowa Tracts / Pottawattamie (19155)"),
        mpatches.Patch(facecolor="#fef3c7", edgecolor=AMBER, label="Mills County Annexed Corridor (19129)"),
        Line2D([0], [0], color=NAVY, lw=1.9, label="Iowa DOT City Limit (Study Boundary)"),
        Line2D([0], [0], color="#64748b", lw=1.1, ls=":", label="County GIS Limit (Excludes Mills)"),
        mpatches.Patch(facecolor=TEAL, edgecolor=NAVY, label="Shortlisted Candidate Sites (CB01-CB10)"),
    ]
    fig.legend(handles=handles, loc="lower center", ncol=3, frameon=True, facecolor="white", edgecolor="#cbd5e1", fontsize=7.3, bbox_to_anchor=(0.5, 0.005))
    fig.suptitle("Council Bluffs Data Center Siting Study Area and Bi-County Extent (EPSG 26915)", fontsize=11.5, fontweight="bold", color=NAVY, y=0.97)
    out = FIG_DIR / "fig01_study_area_locator.png"
    fig.savefig(out, dpi=300, bbox_inches="tight", pad_inches=0.12)
    plt.close(fig)
    log(f"Saved {out.name} ({out.stat().st_size/1024:.0f} KB)")


def fig02_screening(city, qual, mills_a2, fld, wet, pad, tx, sites, scores_bal):
    fig, ax = plt.subplots(figsize=(10.2, 6.4))
    xmin, ymin, xmax, ymax = city.total_bounds
    city.plot(ax=ax, color="#f8fafc", edgecolor=NAVY, linewidth=1.6, zorder=2)
    wet.plot(ax=ax, color="#99f6e4", edgecolor="none", alpha=0.50, zorder=3)
    fld_sfha = fld[fld["FLD_ZONE"].isin(["A", "AE", "AH", "AO", "VE"])] if "FLD_ZONE" in fld.columns else fld
    fld_sfha.plot(ax=ax, color="#bae6fd", edgecolor="none", alpha=0.48, zorder=3)
    pad.plot(ax=ax, color="#bbf7d0", edgecolor="none", alpha=0.40, zorder=3)
    tx.plot(ax=ax, color="#7c3aed", linewidth=0.85, alpha=0.72, zorder=4)
    qual.to_crs("EPSG:26915").plot(ax=ax, color="#cbd5e1", edgecolor="#475569", linewidth=0.45, alpha=0.85, zorder=5)
    mills_a2.to_crs("EPSG:26915").plot(ax=ax, color="#fde68a", edgecolor=AMBER, linewidth=0.9, hatch="///", alpha=0.85, zorder=6)

    score_map = {r[0]: r[1] for r in scores_bal}
    rank_map = {r[0]: r[2] for r in scores_bal}
    cmap = plt.get_cmap("YlGnBu")
    for _, r in sites.iterrows():
        code = str(r["name"]).split(" - ")[0]
        sc = score_map.get(code, 0.5)
        rk = rank_map.get(code, 0)
        gpd.GeoSeries([r.geometry], crs="EPSG:26915").plot(
            ax=ax, facecolor=cmap(0.2 + 0.78 * sc), edgecolor="#0f172a", linewidth=1.3, zorder=8
        )
        c = r.geometry.centroid
        dx, dy = 14, 6
        if code in ("CB05", "CB09"):
            dx, dy = -48, -14 if code == "CB09" else 10
        elif code in ("CB06", "CB07"):
            dx, dy = 14, -10 if code == "CB07" else 8
        elif code == "CB08":
            dx, dy = -50, 8
        elif code == "CB04":
            dx, dy = 12, -16
        ax.annotate(f"#{rk} {code} ({sc:.2f})", xy=(c.x, c.y), xytext=(dx, dy), textcoords="offset points",
                    fontsize=6.8, fontweight="bold", color=NAVY,
                    bbox=dict(boxstyle="round,pad=0.16", facecolor="white", edgecolor=NAVY, lw=0.5, alpha=0.92),
                    arrowprops=dict(arrowstyle="-", color=NAVY, lw=0.6), zorder=12)

    ax.set_xlim(xmin - 800, xmax + 1200)
    ax.set_ylim(ymin - 800, ymax + 700)
    ax.set_axis_off()
    add_scale_bar_km(ax, x_frac=0.77, y_frac=0.04, km=2.0)
    add_north_arrow(ax, x_frac=0.07, y_frac=0.88)
    handles = [
        mpatches.Patch(facecolor="#cbd5e1", edgecolor="#475569", label="Qualifying >=15 ac P-I/I-2 (56 parcels, 47 net)"),
        mpatches.Patch(facecolor="#fde68a", edgecolor=AMBER, hatch="///", label="Mills A-2 Context (242.92 ac, rezoning req.)"),
        mpatches.Patch(facecolor="#bae6fd", edgecolor="none", label="FEMA SFHA Flood Zones (A/AE/AH/AO)"),
        mpatches.Patch(facecolor="#99f6e4", edgecolor="none", label="USFWS NWI Wetlands (1982/2005)"),
        mpatches.Patch(facecolor="#bbf7d0", edgecolor="none", label="USGS PAD-US Protected Lands"),
        Line2D([0], [0], color="#7c3aed", lw=1.2, label="Mapped Transmission Lines (2024 Archive)"),
        mpatches.Patch(facecolor=cmap(0.75), edgecolor="#0f172a", label="Shortlisted CB01-CB10 (Balanced WLC Rank)"),
    ]
    ax.legend(handles=handles, loc="lower left", frameon=True, facecolor="white", edgecolor="#cbd5e1", fontsize=7.0)
    ax.set_title("Screening Outcomes, Environmental Constraints, and Balanced WLC Shortlist (24,544 Parcels)", fontsize=11.0, fontweight="bold", color=NAVY, pad=8)
    out = FIG_DIR / "fig02_screening_and_shortlist.png"
    fig.savefig(out, dpi=300, bbox_inches="tight", pad_inches=0.12)
    plt.close(fig)
    log(f"Saved {out.name} ({out.stat().st_size/1024:.0f} KB)")


def fig03_naip_insets(sites, layouts, adj, seplines):
    targets = [
        ("CB01", "A. CB01 Mills Co. I-2 (64.22 ac)\n+3.3 m* (Incomplete >500 m fringe)"),
        ("CB04", "B. CB04 Redtail Rd (85.57 ac)\n+203.4 m gain, 0.00 ac added"),
        ("CB09", "C. CB09 Gifford Rd (+15.07 ac acq.)\n+125.4 m gain, 20.11 -> 35.18 ac"),
    ]
    fig, axes = plt.subplots(1, 3, figsize=(12.2, 4.45))
    fig.subplots_adjust(wspace=0.07, left=0.02, right=0.98, top=0.80, bottom=0.12)
    adj_p = adj.to_crs("EPSG:26915") if len(adj) else adj
    sep_p = seplines.to_crs("EPSG:26915")

    with rasterio.open(NAIP) as src:
        for ax, (code, title) in zip(axes, targets):
            srow = sites[sites["name"].str.startswith(code + " - ")].iloc[0]
            sid = int(srow.name)
            xmin, ymin, xmax, ymax = srow.geometry.bounds
            a_sub = adj_p[adj_p["site_code"] == code] if len(adj_p) else adj_p
            if len(a_sub):
                axmin, aymin, axmax, aymax = a_sub.total_bounds
                xmin, ymin = min(xmin, axmin), min(ymin, aymin)
                xmax, ymax = max(xmax, axmax), max(ymax, aymax)
            sl_sub = sep_p[sep_p["site_code"] == code]
            if len(sl_sub):
                sxmin, symin, sxmax, symax = sl_sub.total_bounds
                xmin, ymin = min(xmin, sxmin), min(ymin, symin)
                xmax, ymax = max(xmax, sxmax), max(ymax, symax)
            pad = max((xmax - xmin), (ymax - ymin)) * 0.16 + 80
            bx0, by0, bx1, by1 = xmin - pad, ymin - pad, xmax + pad, ymax + pad
            win = from_bounds(bx0, by0, bx1, by1, src.transform)
            arr = src.read([1, 2, 3], window=win, boundless=True, fill_value=240)
            rgb = np.transpose(arr, (1, 2, 0)).copy()
            # Mask black NoData collar around clipped NAIP tile to light neutral gray
            nodata_mask = (rgb[:, :, 0] < 3) & (rgb[:, :, 1] < 3) & (rgb[:, :, 2] < 3)
            rgb[nodata_mask] = [238, 242, 246]
            ax.imshow(rgb, extent=[bx0, bx1, by0, by1], origin="upper", zorder=1)

            gpd.GeoSeries([srow.geometry], crs="EPSG:26915").boundary.plot(ax=ax, color="#facc15", linewidth=1.6, zorder=4)
            if len(a_sub):
                a_sub.plot(ax=ax, facecolor="#fb923c", edgecolor=CORAL, linewidth=1.4, linestyle="--", alpha=0.28, zorder=3)
                a_sub.boundary.plot(ax=ax, color=CORAL, linewidth=1.5, linestyle="--", zorder=4)
            ls_b = layouts[(layouts["site_id"] == sid) & (layouts["kind"] == "baseline")]
            ls_w = layouts[(layouts["site_id"] == sid) & (layouts["kind"] == "wider")]
            ls_b.plot(ax=ax, facecolor="#14b8a6", edgecolor=TEAL, linewidth=1.5, linestyle="--", alpha=0.45, zorder=5)
            ls_w.plot(ax=ax, facecolor="#1d4ed8", edgecolor=NAVY, linewidth=1.6, alpha=0.48, zorder=6)
            for _, sr in sl_sub.iterrows():
                col = TEAL if sr["kind"] == "baseline" else "#ffffff"
                ls = "--" if sr["kind"] == "baseline" else "-"
                xs, ys = sr.geometry.xy
                ax.plot(xs, ys, color=col, linestyle=ls, linewidth=1.5, zorder=8)
                mx, my = (xs[0] + xs[-1]) / 2, (ys[0] + ys[-1]) / 2
                ax.text(mx, my, f"{sr['sep_m']:.0f} m", fontsize=6.4, fontweight="bold",
                        color=NAVY if sr["kind"] == "wider" else TEAL,
                        bbox=dict(boxstyle="round,pad=0.12", facecolor="white", edgecolor="none", alpha=0.88), zorder=10)
            ax.set_xlim(bx0, bx1)
            ax.set_ylim(by0, by1)
            ax.set_title(title, fontsize=8.8, color=NAVY, pad=5)
            ax.set_axis_off()
            add_scale_bar_km(ax, km=0.25, text_color=NAVY)

    handles = [
        Line2D([0], [0], color="#facc15", lw=2.0, label="Original Candidate Parcel"),
        mpatches.Patch(facecolor="#fb923c", edgecolor=CORAL, ls="--", alpha=0.5, label="Adjoining Acquisition (+15.07 ac CB09)"),
        mpatches.Patch(facecolor="#14b8a6", edgecolor=TEAL, ls="--", alpha=0.6, label="Baseline 10.0 ac Footprint"),
        mpatches.Patch(facecolor="#1d4ed8", edgecolor=NAVY, alpha=0.6, label="Wider-Separation 10.0 ac Footprint"),
        Line2D([0], [0], color=TEAL, lw=1.6, ls="--", label="Baseline Nearest-Residence Line"),
        Line2D([0], [0], color="#1e293b", lw=1.6, label="Wider Nearest-Residence Line"),
    ]
    fig.legend(handles=handles, loc="lower center", ncol=3, frameon=True, facecolor="white", edgecolor="#cbd5e1", fontsize=7.2, bbox_to_anchor=(0.5, 0.01))
    fig.suptitle("Hypothetical 10.0 ac Layout Trade-Offs Over 2025 NAIP 0.6 m Aerial Imagery", fontsize=11.5, fontweight="bold", color=NAVY, y=0.95)
    out = FIG_DIR / "fig03_layout_tradeoff_insets.png"
    fig.savefig(out, dpi=300, bbox_inches="tight", pad_inches=0.12)
    plt.close(fig)
    log(f"Saved {out.name} ({out.stat().st_size/1024:.0f} KB)")


def fig04_workforce(tracts, acs, city, sites, r_norm_wkb, r_det_wkb, iso_cb01, iso_cb02):
    from shapely import wkb
    tracts_m = tracts.merge(acs[["GEOID", "C24030_E006", "C24030_E033"]], on="GEOID", how="left")
    tracts_m["workers"] = tracts_m["C24030_E006"].fillna(0) + tracts_m["C24030_E033"].fillna(0)
    t_proj = tracts_m.to_crs("EPSG:26915")

    fig, (ax_reg, ax_zoom) = plt.subplots(1, 2, figsize=(11.5, 5.2), gridspec_kw={"width_ratios": [1.15, 1.0]})
    fig.subplots_adjust(wspace=0.10, left=0.03, right=0.98, top=0.80, bottom=0.13)

    t_proj.plot(ax=ax_reg, column="workers", cmap="BuPu", scheme=None, linewidth=0.25, edgecolor="white",
                legend=True, legend_kwds={"label": "ACS Construction Residents (2020-2024)", "shrink": 0.72, "pad": 0.02})
    gpd.GeoSeries([wkb.loads(bytes(iso_cb02))], crs="EPSG:4326").to_crs("EPSG:26915").boundary.plot(ax=ax_reg, color=TEAL, linewidth=2.0, label="CB02 30-min Isochrone")
    gpd.GeoSeries([wkb.loads(bytes(iso_cb01))], crs="EPSG:4326").to_crs("EPSG:26915").boundary.plot(ax=ax_reg, color=AMBER, linewidth=1.6, linestyle="--", label="CB01 Mills 30-min Isochrone")
    city.boundary.plot(ax=ax_reg, color=NAVY, linewidth=1.2)
    ax_reg.set_title("A. 30-Min Inbound Catchment Across 266 IA/NE Tracts")
    ax_reg.set_axis_off()
    add_scale_bar_km(ax_reg, km=15.0)
    add_north_arrow(ax_reg)

    # Right: Zoomed Missouri River crossing & I-480 detour
    rn_g = gpd.GeoSeries([wkb.loads(bytes(r_norm_wkb))], crs="EPSG:4326").to_crs("EPSG:26915")
    rd_g = gpd.GeoSeries([wkb.loads(bytes(r_det_wkb))], crs="EPSG:4326").to_crs("EPSG:26915")
    b = rd_g.total_bounds
    pad = 2200
    t_proj.plot(ax=ax_zoom, color="#f1f5f9", edgecolor="#cbd5e1", linewidth=0.5)
    city.plot(ax=ax_zoom, color="#e0f2fe", edgecolor=NAVY, linewidth=1.2, alpha=0.55)
    sites.plot(ax=ax_zoom, color="#94a3b8", edgecolor=NAVY, linewidth=0.7, zorder=4)
    rn_g.plot(ax=ax_zoom, color=TEAL, linewidth=2.6, zorder=6)
    rd_g.plot(ax=ax_zoom, color=CORAL, linewidth=2.2, linestyle="--", zorder=7)
    # Mark Downtown Omaha & CB02
    pt_om = gpd.GeoSeries(gpd.points_from_xy([-95.9345], [41.2565]), crs="EPSG:4326").to_crs("EPSG:26915")
    pt_om.plot(ax=ax_zoom, color=NAVY, markersize=55, edgecolor="white", zorder=10)
    ax_zoom.text(pt_om.x.iloc[0] - 250, pt_om.y.iloc[0] + 450, "Downtown\nOmaha, NE", fontsize=7.0, fontweight="bold", color=NAVY, ha="right",
                 bbox=dict(boxstyle="round,pad=0.14", facecolor="white", edgecolor="none", alpha=0.88), zorder=11)
    cb02_c = sites[sites["name"].str.startswith("CB02")].geometry.centroid.iloc[0]
    ax_zoom.scatter([cb02_c.x], [cb02_c.y], s=55, color="#facc15", edgecolor=NAVY, zorder=10)
    ax_zoom.text(cb02_c.x + 300, cb02_c.y - 300, "CB02\nCollege Rd", fontsize=7.0, fontweight="bold", color=NAVY,
                 bbox=dict(boxstyle="round,pad=0.14", facecolor="white", edgecolor="none", alpha=0.88), zorder=11)
    ax_zoom.set_xlim(min(b[0], pt_om.x.iloc[0]) - pad, max(b[2], cb02_c.x) + pad)
    ax_zoom.set_ylim(min(b[1], cb02_c.y) - pad, max(b[3], pt_om.y.iloc[0]) + pad)
    ax_zoom.set_title("B. Directed Cross-River Routing and I-480 Closure Detour")
    ax_zoom.set_axis_off()
    add_scale_bar_km(ax_zoom, km=2.0)
    add_north_arrow(ax_zoom)

    handles = [
        Line2D([0], [0], color=TEAL, lw=2.3, label="CB02 30-Min Isochrone / Normal I-480 Route"),
        Line2D([0], [0], color=AMBER, lw=1.8, ls="--", label="CB01 Mills 30-Min Isochrone"),
        Line2D([0], [0], color=CORAL, lw=2.2, ls="--", label="I-480 Bridge Closure Detour Route"),
        Line2D([0], [0], color=NAVY, lw=1.3, label="Council Bluffs City Limit"),
    ]
    fig.legend(handles=handles, loc="lower center", ncol=2, frameon=True, facecolor="white", edgecolor="#cbd5e1", fontsize=7.3, bbox_to_anchor=(0.5, 0.005))
    fig.suptitle("Directed Inbound 30-Minute Construction Workforce Access and Bridge Detour Scenario", fontsize=11.5, fontweight="bold", color=NAVY, y=0.97)
    out = FIG_DIR / "fig04_workforce_30min_catchment.png"
    fig.savefig(out, dpi=300, bbox_inches="tight", pad_inches=0.12)
    plt.close(fig)
    log(f"Saved {out.name} ({out.stat().st_size/1024:.0f} KB)")


def fig05_sensitivity(scores_dict):
    fig, (ax_rk, ax_wk, ax_slp) = plt.subplots(1, 3, figsize=(13.0, 4.6), gridspec_kw={"width_ratios": [1.35, 1.0, 0.9]})
    fig.subplots_adjust(wspace=0.28, left=0.04, right=0.98, top=0.82, bottom=0.20)

    # Panel A: Bump chart across stakeholder profiles
    order_p = ["Balanced", "Developers", "Residents", "EJ Advocates", "Utilities", "Local Gov.", "Workers & Unions", "Fuzzy-AND"]
    site_ids = [r[0] for r in scores_dict["Balanced"]]
    palette = plt.get_cmap("tab10")
    x = np.arange(len(order_p))
    for i, uid in enumerate(site_ids):
        ys = [next(r[2] for r in scores_dict[p] if r[0] == uid) for p in order_p]
        lw = 2.4 if uid in ("CB01", "CB02", "CB04", "CB09") else 1.15
        al = 0.95 if uid in ("CB01", "CB02", "CB04", "CB09") else 0.55
        ax_rk.plot(x, ys, marker="o", markersize=4.5, linewidth=lw, alpha=al, color=palette(i), label=uid)
        ax_rk.text(len(order_p) - 0.88, ys[-1], uid, fontsize=6.5, fontweight="bold", color=palette(i), va="center")
    ax_rk.invert_yaxis()
    ax_rk.set_xticks(x)
    ax_rk.set_xticklabels(order_p, rotation=32, ha="right", fontsize=7.0)
    ax_rk.set_yticks(range(1, 11))
    ax_rk.set_ylabel("Overall Rank (1 = Highest)")
    ax_rk.set_title("A. Rank Shifts Across 8 Decision Profiles")
    ax_rk.grid(axis="y", color="#e2e8f0", linewidth=0.6)
    ax_rk.set_xlim(-0.25, len(order_p) - 0.15)

    # Panel B: 30-min construction workers with +/-15% speed sensitivity & 90% MOE
    rows_b = scores_dict["Balanced"]
    labels = [r[0] for r in rows_b]
    w30 = np.array([r[4] for r in rows_b]) / 1000.0
    moe = np.array([r[5] for r in rows_b]) / 1000.0
    wslow = np.array([r[6] for r in rows_b]) / 1000.0
    wfast = np.array([r[7] for r in rows_b]) / 1000.0
    y = np.arange(len(labels))
    ax_wk.barh(y, w30, color=TEAL, alpha=0.80, height=0.58, label="30.0 min Baseline")
    ax_wk.errorbar(w30, y, xerr=moe, fmt="none", ecolor=NAVY, elinewidth=1.3, capsize=2.5, label="ACS 90% MOE")
    ax_wk.scatter(wslow, y, color=CORAL, s=22, zorder=5, label="-15% Speed (25.5 min)")
    ax_wk.scatter(wfast, y, color=AMBER, s=22, marker="D", zorder=5, label="+15% Speed (34.5 min)")
    ax_wk.set_yticks(y)
    ax_wk.set_yticklabels(labels, fontsize=7.2)
    ax_wk.invert_yaxis()
    ax_wk.set_xlabel("Construction Residents (Thousands)")
    ax_wk.set_title("B. Workforce Speed Sensitivity and MOE")
    ax_wk.grid(axis="x", color="#e2e8f0", linewidth=0.6)
    ax_wk.legend(fontsize=6.2, loc="lower center", bbox_to_anchor=(0.48, -0.34), ncol=2, frameon=True)

    # Panel C: 10 m GRASS vs 30 m GDAL mean slope
    s10 = np.array([r[8] for r in rows_b])
    s30 = np.array([r[9] for r in rows_b])
    h = 0.36
    ax_slp.barh(y - h / 2, s10, height=h, color=NAVY, label="10 m GRASS")
    ax_slp.barh(y + h / 2, s30, height=h, color="#60a5fa", label="30 m GDAL")
    ax_slp.set_yticks(y)
    ax_slp.set_yticklabels(labels, fontsize=7.2)
    ax_slp.invert_yaxis()
    ax_slp.set_xlabel("Mean Percent Slope (%)")
    ax_slp.set_title("C. Terrain Scale Sensitivity (10 m vs 30 m)")
    ax_slp.grid(axis="x", color="#e2e8f0", linewidth=0.6)
    ax_slp.legend(fontsize=6.5, loc="lower right", frameon=True)

    fig.suptitle("Multi-Stakeholder Rank Sensitivity, Workforce Uncertainty, and Terrain Aggregation Effects", fontsize=11.5, fontweight="bold", color=NAVY, y=0.95)
    out = FIG_DIR / "fig05_scenario_sensitivity_charts.png"
    fig.savefig(out, dpi=300, bbox_inches="tight", pad_inches=0.12)
    plt.close(fig)
    log(f"Saved {out.name} ({out.stat().st_size/1024:.0f} KB)")


def fig06_architecture_er():
    fig, ax = plt.subplots(figsize=(12.2, 6.0))
    ax.set_xlim(0, 12)
    ax.set_ylim(0, 6.0)
    ax.axis("off")

    def box_draw(x, y, w, h, title, lines, fc, ec):
        rect = mpatches.FancyBboxPatch((x, y), w, h, boxstyle="round,pad=0.06,rounding_size=0.10", facecolor=fc, edgecolor=ec, linewidth=1.4)
        ax.add_patch(rect)
        ax.text(x + w / 2, y + h - 0.24, title, ha="center", va="top", fontsize=8.3, fontweight="bold", color=ec)
        ax.text(x + w / 2, y + h - 0.50, "\n".join(lines), ha="center", va="top", fontsize=6.7, color="#1e293b", linespacing=1.38)

    # Top row: 4-Tier Architecture
    ax.text(6.0, 5.72, "A. Four-Tier Open-Source SDSS Pipeline (OSGeo-Live 17 + GitHub Pages)", ha="center", va="center", fontsize=10.2, fontweight="bold", color=NAVY)
    tiers = [
        (0.25, "Tier 1 Data Layer", ["22 Public Sources (IA/NE)", "siting_review.gpkg (EPSG 26915)", "cb_sdss PostGIS 3.5.3 + GiST", "pgRouting 3.8.0 (252k edges)"], "#eff6ff", NAVY),
        (3.25, "Tier 2 Analytical Engine", ["GRASS 8.4.1 / SAGA 9.8.0 Slopes", "Shapely Layout Optimizer (10 ac)", "Inbound 30-min Driving Distance", "DuckDB 1.5.6 -> GeoParquet"], "#f0fdfa", TEAL),
        (6.25, "Tier 3 Middleware API", ["Flask 3.0.2 (sdss_reader RO)", "Bound %s SQL + 8s Timeout", "fn_score_cb_mcda (<50 ms)", "fn_route_cb_corridor (<500 ms)"], "#fffbeb", AMBER),
        (9.25, "Tier 4 Presentation", ["Leaflet.js Dual-Mode Dashboard", "Live Flask localhost:5000", "GitHub Pages Static Parity JS", "QGIS 3.40.9 .qgz + .model3"], "#fff7ed", CORAL),
    ]
    for x, t, ls, fc, ec in tiers:
        box_draw(x, 3.65, 2.50, 1.72, t, ls, fc, ec)
    for x0 in (2.82, 5.82, 8.82):
        ax.annotate("", xy=(x0 + 0.36, 4.50), xytext=(x0, 4.50), arrowprops=dict(arrowstyle="-|>", color=SLATE, lw=1.8))

    # Bottom row: 5-Entity Standardized sdss_api ER Schema (clean non-crossing arrows!)
    ax.text(6.0, 3.22, "B. Standardized Five-Entity Spatial API Schema (cb_sdss.sdss_api)", ha="center", va="center", fontsize=10.2, fontweight="bold", color=NAVY)
    ents = [
        (0.25, 0.58, 2.25, 2.22, "spatial_units", ["PK unit_id (TEXT)", "site_id, county_fips", "taxpin, zoning_code", "net_acres, parcel_acres", "geom MultiPolygon(26915)", "GiST + ST_IsValid CHECK"], "#eff6ff", NAVY),
        (2.85, 1.66, 2.40, 1.24, "feasibility_constraints", ["PK/FK unit_id -> units", "zoning_pass, min_area_pass", "layout_fit_pass (BOOL)", "utility_* = Unconfirmed"], "#fef2f2", "#991b1b"),
        (2.85, 0.28, 2.40, 1.26, "unit_metrics", ["PK/FK unit_id -> units", "slope, sfha, wet, pad, tx", "baseline/wider sep, +ac", "workers_30min, moe90", "f_* [0..1] (6-dec parity)"], "#f0fdfa", TEAL),
        (5.65, 0.58, 2.55, 2.22, "mv_site_mcda_base", ["Materialized Join View", "Unique idx (unit_id)", "GiST idx (geom_wgs84)", "Joins units + constraints", "+ metrics + isochrones", "Fed into fn_score_cb_mcda"], "#ecfdf5", TEAL),
        (8.60, 1.66, 2.95, 1.24, "stakeholder_profiles", ["PK profile_id (TEXT)", "6 Proposal + Balanced + AND", "w_sep, w_land, w_env", "w_infra, w_work, method"], "#fffbeb", AMBER),
        (8.60, 0.28, 2.95, 1.26, "site_isochrones_30min", ["PK site_code (CB01-CB10)", "reachable_nodes, tracts", "workers_30min, moe90", "geom MultiPolygon(4326)", "GiST idx_iso30_geom"], "#f5f3ff", "#6d28d9"),
    ]
    for x, y, w, h, t, ls, fc, ec in ents:
        box_draw(x, y, w, h, t, ls, fc, ec)
    # Clean non-overlapping FK and view flow arrows
    ax.annotate("", xy=(2.80, 2.25), xytext=(2.55, 1.95), arrowprops=dict(arrowstyle="-|>", color=NAVY, lw=1.4))
    ax.annotate("", xy=(2.80, 0.92), xytext=(2.55, 1.25), arrowprops=dict(arrowstyle="-|>", color=NAVY, lw=1.4))
    ax.annotate("", xy=(5.60, 2.00), xytext=(5.30, 2.25), arrowprops=dict(arrowstyle="-|>", color=TEAL, lw=1.4))
    ax.annotate("", xy=(5.60, 1.35), xytext=(5.30, 0.92), arrowprops=dict(arrowstyle="-|>", color=TEAL, lw=1.4))
    ax.annotate("", xy=(8.25, 2.25), xytext=(8.55, 2.25), arrowprops=dict(arrowstyle="<|-", color=AMBER, lw=1.4, ls="--"))
    ax.annotate("", xy=(8.25, 0.92), xytext=(8.55, 0.92), arrowprops=dict(arrowstyle="-|>", color="#6d28d9", lw=1.4))
    ax.text(6.0, 0.04, "Note  All web API queries connect strictly as least-privilege read-only role sdss_reader (denied CREATE/WRITE in raw_cb).", ha="center", fontsize=6.9, color=SLATE, style="italic")

    out = FIG_DIR / "fig06_system_architecture_er.png"
    fig.savefig(out, dpi=300, bbox_inches="tight", pad_inches=0.14)
    plt.close(fig)
    log(f"Saved {out.name} ({out.stat().st_size/1024:.0f} KB)")


def main():
    log("=== GENERATING 6 PUBLICATION FIGURES (300 DPI) ===")
    city = gpd.read_file(GPKG, layer="city_boundary")
    county_city = gpd.read_file(GPKG, layer="county_city_boundary")
    cnty = gpd.read_file(GPKG, layer="county_boundary")
    fld = gpd.read_file(GPKG, layer="flood_zone")
    wet = gpd.read_file(GPKG, layer="wetland")
    pad = gpd.read_file(GPKG, layer="protected_area")
    tx = gpd.read_file(GPKG, layer="transmission_line")
    tracts = gpd.read_file(GPKG, layer="tract")
    acs = gpd.read_file(GPKG, layer="acs_construction")
    sites = gpd.read_file(GPKG, layer="site", fid_as_index=True).sort_index()
    layouts = gpd.read_file(GPKG, layer="layout", fid_as_index=True).sort_index()
    qual = gpd.read_file(RESULTS / "qualifying_parcels.geojson")
    mills_a2 = gpd.read_file(RESULTS / "mills_a2_context.geojson")
    adj = gpd.read_file(RESULTS / "adjoining_parcels.geojson")
    seplines = gpd.read_file(RESULTS / "layout_sep_lines.geojson")

    scores_dict, r_norm_wkb, r_det_wkb, iso_cb01, iso_cb02 = load_pg_scores()

    fig01_locator(city, cnty, county_city, tracts, sites)
    fig02_screening(city, qual, mills_a2, fld, wet, pad, tx, sites, scores_dict["Balanced"])
    fig03_naip_insets(sites, layouts, adj, seplines)
    fig04_workforce(tracts, acs, city, sites, r_norm_wkb, r_det_wkb, iso_cb01, iso_cb02)
    fig05_sensitivity(scores_dict)
    fig06_architecture_er()

    lh.update_audit("step6_figures", {"count": 6, "dpi": 300, "files": [p.name for p in sorted(FIG_DIR.glob("fig0[1-6]_*.png"))]}, PROJECT_DIR)
    log("=== ALL 6 FIGURES COMPLETE ===")


if __name__ == "__main__":
    main()
