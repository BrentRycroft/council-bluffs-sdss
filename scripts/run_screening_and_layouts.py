#!/usr/bin/env python3
"""Step 1: Citywide P-I / I-2 screening, 10-site shortlist, paired baseline vs. wider layouts,
environmental/proximity measurements, and verified writes into siting_review.gpkg.

All planar math uses EPSG:26915 (metres). Logs every decision, metric, and check.
"""
from __future__ import annotations

import json
import math
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
from osgeo import gdal, ogr, osr
from shapely import affinity
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box
from shapely.ops import nearest_points, unary_union
from shapely.validation import make_valid

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))
import log_helper as lh  # noqa: E402

STAGE = "STEP1_SCREEN_LAYOUTS"
STAGE_LOG = "01_screen_and_layouts.log"

GPKG_PATH = PROJECT_DIR / "data" / "derived" / "siting_review.gpkg"
RESULTS_DIR = PROJECT_DIR / "results"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

ACRE_M2 = 4046.8564224
FACILITY_NAME = "CB_50MW_10AC_Standard"
CAPACITY_MW = 50.0
FOOTPRINT_AC = 10.0
FOOTPRINT_M2 = FOOTPRINT_AC * ACRE_M2  # 40,468.564224 m^2
HEIGHT_M = 15.0
SETBACK_M = 10.0

# Fixed footprint rectangle candidates (all EXACTLY 10.000 ac = 40,468.564224 m^2)
FP_SHAPES = [
    ("200.0x202.34m", 200.0, FOOTPRINT_M2 / 200.0),
    ("250.0x161.87m", 250.0, FOOTPRINT_M2 / 250.0),
]
FP_ANGLES = [0, 90, 45, 135, 30, 60, 120, 150]

# Primary 10-site shortlist across Pottawattamie (19155) and Mills (19129)
PRIMARY_SHORTLIST = [
    ("CB01", "19129", "034350010000000", "Bunge Ave and I-29 South (Mills Co.)"),
    ("CB02", "19155", "754321401003", "College Rd South (Edged Corridor)"),
    ("CB03", "19155", "754322100006", "I-80 East and College Rd"),
    ("CB04", "19155", "744318326002", "Redtail Rd and Manawa South"),
    ("CB05", "19155", "744415400002", "Gifford Rd West"),
    ("CB06", "19155", "744411476005", "South 15th St Industrial"),
    ("CB07", "19155", "744411301003", "Pueblo Rd Industrial"),
    ("CB08", "19155", "744404400013", "River Rd West and I-29"),
    ("CB09", "19155", "744414176009", "Gifford Rd South"),
    ("CB10", "19155", "754423326001", "North 25th St Industrial"),
]
FALLBACK_CB10 = [
    ("CB10", "19155", "744402202001", "South 15th St Urban Core"),
    ("CB10", "19155", "744403200002", "South 29th St Industrial"),
]

RES_TOKENS = {"R", "M", "RB", "GR"}


def log(msg: str) -> None:
    lh.log_master(STAGE, msg, PROJECT_DIR)
    lh.log_stage(STAGE_LOG, msg, PROJECT_DIR)


def is_res(val) -> bool:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return False
    toks = {t.strip().upper() for t in str(val).split(",") if t.strip()}
    return bool(toks & RES_TOKENS)


def to_multipolygon(geom):
    if geom is None or geom.is_empty:
        return MultiPolygon()
    g = make_valid(geom)
    if g.geom_type == "Polygon":
        return MultiPolygon([g])
    if g.geom_type == "MultiPolygon":
        return g
    if g.geom_type == "GeometryCollection":
        polys = []
        for part in g.geoms:
            if part.geom_type == "Polygon":
                polys.append(part)
            elif part.geom_type == "MultiPolygon":
                polys.extend(list(part.geoms))
        return MultiPolygon(polys) if polys else MultiPolygon()
    return MultiPolygon()


def largest_poly(geom):
    mp = to_multipolygon(geom)
    if mp.is_empty:
        return Polygon(), 0.0
    best = max(mp.geoms, key=lambda p: p.area)
    return best, best.area / ACRE_M2


def make_fp(cx: float, cy: float, w: float, h: float, angle: float) -> Polygon:
    rect = box(cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0)
    if angle != 0:
        rect = affinity.rotate(rect, angle, origin=(cx, cy))
    return rect


def generate_valid_placements(buildable_poly: Polygon, step: float = 10.0):
    """Find all valid 10.0 ac rectangular footprints strictly inside buildable_poly (already inset by setback)."""
    if buildable_poly.is_empty or buildable_poly.area < FOOTPRINT_M2:
        return [], None, None
    minx, miny, maxx, maxy = buildable_poly.bounds
    prep_bp = buildable_poly
    for shape_lbl, w, h in FP_SHAPES:
        for angle in FP_ANGLES:
            xs = np.arange(minx, maxx + step, step)
            ys = np.arange(miny, maxy + step, step)
            # First quick coarse check at 20 m if extent is large
            use_step = 20.0 if (len(xs) * len(ys) > 3500) else step
            if use_step != step:
                xs = np.arange(minx, maxx + use_step, use_step)
                ys = np.arange(miny, maxy + use_step, use_step)
            valid = []
            for x in xs:
                for y in ys:
                    if not prep_bp.contains(Point(x, y)):
                        continue
                    fp = make_fp(float(x), float(y), w, h, angle)
                    if prep_bp.contains(fp):
                        valid.append((float(x), float(y), fp, angle, shape_lbl))
            if len(valid) >= 1:
                # If coarse found hits, refine around grid at 10 m when small enough
                if use_step > step and len(valid) < 400:
                    seen = set()
                    refined = []
                    for vx, vy, *_ in valid:
                        for dx in (-10.0, 0.0, 10.0):
                            for dy in (-10.0, 0.0, 10.0):
                                key = (round(vx + dx, 1), round(vy + dy, 1))
                                if key in seen:
                                    continue
                                seen.add(key)
                                fp = make_fp(key[0], key[1], w, h, angle)
                                if prep_bp.contains(fp):
                                    refined.append((key[0], key[1], fp, angle, shape_lbl))
                    if refined:
                        valid = refined
                return valid, shape_lbl, angle
    return [], None, None


def min_dist_to_gdf(geom, target_gdf, target_sindex):
    idx = target_sindex.nearest(geom, return_all=False)[1][0]
    tgt_row = target_gdf.iloc[idx]
    d = geom.distance(tgt_row.geometry)
    return float(d), tgt_row


def verify_residential_completeness(geom, dist_m: float, city_geom, pot_county_geom, mills_county_geom, fringe_dist_m: float = 500.0):
    """Check if a circle of radius dist_m around geom stays inside the downloaded parcel coverage (city + 500 m fringe)."""
    coverage_union = unary_union([city_geom.buffer(fringe_dist_m).intersection(unary_union([pot_county_geom, mills_county_geom]))])
    # Also check state boundary / river west side indirectly via coverage polygon
    search_buf = geom.buffer(min(dist_m, 1500.0))
    uncovered_area = search_buf.difference(coverage_union).area
    is_complete = uncovered_area <= 1.0  # m^2 tolerance
    return is_complete, uncovered_area / ACRE_M2


def main():
    gdal.UseExceptions()
    ogr.UseExceptions()
    osr.UseExceptions()

    log("=== STARTING STEP 1: SCREENING, SHORTLIST, LAYOUTS & VECTOR MEASUREMENTS ===")
    log(f"Database: {GPKG_PATH} | Pre-run SHA-256: {lh.sha256_file(GPKG_PATH)}")
    log(f"Facility spec: {FACILITY_NAME} | {CAPACITY_MW} MW | {FOOTPRINT_AC} ac ({FOOTPRINT_M2:.2f} m^2) | {HEIGHT_M} m height | {SETBACK_M} m analytical setback")

    # Confirm clean slate (no prior analysis rows)
    with closing(sqlite3.connect(GPKG_PATH)) as db:
        for t in ("facility_spec", "site", "layout", "measurement", "site_entrance", "travel_time"):
            cnt = db.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            if cnt != 0:
                raise RuntimeError(f"Expected empty table {t} before Step 1, found {cnt} rows.")

    # Load all source layers
    city_gdf = gpd.read_file(GPKG_PATH, layer="city_boundary")
    city_geom = unary_union([make_valid(g) for g in city_gdf.geometry])

    counties = gpd.read_file(GPKG_PATH, layer="county_boundary")
    pot_county = unary_union([make_valid(g) for g in counties[counties["dataset_id"] == "pottawattamie_county"].geometry])
    mills_county = unary_union([make_valid(g) for g in counties[counties["dataset_id"] == "mills_county"].geometry])

    zoning_gdf = gpd.read_file(GPKG_PATH, layer="zoning")
    zoning_gdf["geometry"] = zoning_gdf.geometry.apply(make_valid)
    pi_i2 = zoning_gdf[zoning_gdf["Zoning"].isin(["P-I", "I-2"])].copy()
    pi_i2_union = unary_union(pi_i2.geometry).intersection(city_geom)
    # Also compute Mills A-2 zoning (Ordinance 6659 context)
    parcels = gpd.read_file(GPKG_PATH, layer="parcel", fid_as_index=True)
    parcels["geometry"] = parcels.geometry.apply(make_valid)
    parcels["fid_val"] = parcels.index.astype(int)

    mills_annexed = parcels[parcels["dataset_id"] == "parcels_mills"].copy()
    mills_a2_mask = mills_annexed["PRIMARYCBZONING"].fillna("").str.strip() == "A-2"
    mills_a2_split_mask = mills_annexed["PRIMARYCBZONING"].fillna("").str.contains("A-2") & mills_annexed["PRIMARYCBZONING"].fillna("").str.contains("I-2")
    mills_a2_only_ac = float(mills_annexed[mills_a2_mask].geometry.area.sum() / ACRE_M2)
    mills_a2_split_ac = float(mills_annexed[mills_a2_split_mask].geometry.area.sum() / ACRE_M2)
    mills_i2_only_ac = float(mills_annexed[mills_annexed["PRIMARYCBZONING"].fillna("").str.strip() == "I-2"].geometry.area.sum() / ACRE_M2)

    flood_gdf = gpd.read_file(GPKG_PATH, layer="flood_zone")
    flood_gdf["geometry"] = flood_gdf.geometry.apply(make_valid)
    sfha_union = unary_union(flood_gdf[flood_gdf["SFHA_TF"] == "T"].geometry)
    flood_all_union = unary_union(flood_gdf.geometry)
    flood_city_gaps = city_geom.difference(flood_all_union)
    # Conflicting flood subtypes (overlapping different FLD_ZONE or ZONE_SUBTY)
    flood_x_levee = unary_union(flood_gdf[flood_gdf["ZONE_SUBTY"].fillna("").str.contains("LEVEE", case=False)].geometry)
    flood_x_02pct = unary_union(flood_gdf[flood_gdf["ZONE_SUBTY"].fillna("").str.contains("0.2 PCT", case=False)].geometry)
    flood_conflict_geom = flood_x_levee.intersection(flood_x_02pct).intersection(city_geom)

    firm_gdf = gpd.read_file(GPKG_PATH, layer="firm_panel")
    firm_gdf["geometry"] = firm_gdf.geometry.apply(make_valid)

    wet_gdf = gpd.read_file(GPKG_PATH, layer="wetland")
    wet_gdf["geometry"] = wet_gdf.geometry.apply(make_valid)
    wet_union = unary_union(wet_gdf.geometry)

    wproj_gdf = gpd.read_file(GPKG_PATH, layer="wetland_project")
    wproj_gdf["geometry"] = wproj_gdf.geometry.apply(make_valid)

    pad_gdf = gpd.read_file(GPKG_PATH, layer="protected_area")
    pad_gdf["geometry"] = pad_gdf.geometry.apply(make_valid)
    pad_union = unary_union(pad_gdf.geometry)

    streets_gdf = gpd.read_file(GPKG_PATH, layer="local_street")
    streets_gdf["geometry"] = streets_gdf.geometry.apply(make_valid)
    # Exclude obvious ramps for entrance access check
    streets_nonramp = streets_gdf[~streets_gdf["LABEL"].fillna("").str.contains("RAMP|EB ENT|WB ENT|NB ENT|SB ENT|EB EXIT|WB EXIT|NB EXIT|SB EXIT|INTERSTATE", case=False, regex=True)].copy()
    streets_nonramp_sidx = streets_nonramp.sindex
    streets_all_sidx = streets_gdf.sindex

    tx_gdf = gpd.read_file(GPKG_PATH, layer="transmission_line")
    tx_gdf["geometry"] = tx_gdf.geometry.apply(make_valid)
    tx_sidx = tx_gdf.sindex

    tracts_gdf = gpd.read_file(GPKG_PATH, layer="tract")
    tracts_gdf["geometry"] = tracts_gdf.geometry.apply(make_valid)

    # Residential parcels across both counties + 500 m fringes
    res_gdf = parcels[parcels["PROPCLASS"].apply(is_res)].copy()
    res_sidx = res_gdf.sindex
    log(f"Loaded {len(parcels)} total parcels ({len(res_gdf)} residential R/M/RB/GR incl. fringes), {len(zoning_gdf)} zoning, {len(flood_gdf)} flood, {len(wet_gdf)} wetland, {len(pad_gdf)} PAD-US, {len(streets_gdf)} streets ({len(streets_nonramp)} non-ramp/non-I), {len(tx_gdf)} transmission lines.")

    # Citywide parcel screening against P-I / I-2
    in_city = parcels[parcels["dataset_id"].isin(["parcels", "parcels_mills"])].copy()
    screen_stats = {
        "total_in_city_parcels": int(len(in_city)),
        "by_county": {
            "19155": int((in_city["county_fips"] == "19155").sum()),
            "19129": int((in_city["county_fips"] == "19129").sum()),
        },
        "no_pi_i2_overlap": 0,
        "below_15_contig_zoned_ac": 0,
        "qualifies_15_contig_zoned_ac": 0,
        "qualifies_15_net_unconstrained_ac": 0,
        "mills_a2_only_parcels": int(mills_a2_mask.sum()),
        "mills_a2_only_acres": round(mills_a2_only_ac, 2),
        "mills_a2_i2_split_acres": round(mills_a2_split_ac, 2),
        "mills_i2_only_acres": round(mills_i2_only_ac, 2),
        "city_fema_gap_acres": round(flood_city_gaps.area / ACRE_M2, 2),
        "city_fema_conflict_m2": round(flood_conflict_geom.area, 2),
        "residential_parcel_count_incl_fringe": int(len(res_gdf)),
    }

    qual_rows = []
    qual_geoms = []
    pi_i2_idx = set(in_city.sindex.query(pi_i2_union, predicate="intersects"))
    screen_stats["no_pi_i2_overlap"] = int(len(in_city) - len(pi_i2_idx))
    for pos in sorted(pi_i2_idx):
        row = in_city.iloc[pos]
        ov = row.geometry.intersection(pi_i2_union)
        z_poly, z_ac = largest_poly(ov)
        if z_ac < 15.0:
            screen_stats["below_15_contig_zoned_ac"] += 1
            continue
        screen_stats["qualifies_15_contig_zoned_ac"] += 1
        net_g = z_poly.difference(sfha_union).difference(wet_union).difference(pad_union)
        net_poly, net_ac = largest_poly(net_g)
        if net_ac >= 15.0:
            screen_stats["qualifies_15_net_unconstrained_ac"] += 1
        z_codes = ",".join(sorted(pi_i2[pi_i2.intersects(z_poly)]["Zoning"].unique()))
        qual_rows.append({
            "fid": int(row["fid_val"]),
            "county_fips": str(row["county_fips"]),
            "taxpin": str(row["TAXPIN"]),
            "propclass": str(row["PROPCLASS"] or ""),
            "zoning": z_codes,
            "parcel_ac": round(row.geometry.area / ACRE_M2, 2),
            "zoned_contig_ac": round(z_ac, 2),
            "net_contig_ac": round(net_ac, 2),
        })
        qual_geoms.append(to_multipolygon(z_poly))

    qual_gdf = gpd.GeoDataFrame(qual_rows, geometry=qual_geoms, crs="EPSG:26915")
    qual_out = RESULTS_DIR / "qualifying_parcels.geojson"
    qual_gdf.to_crs("EPSG:4326").to_file(qual_out, driver="GeoJSON")
    screen_json = RESULTS_DIR / "citywide_screening_summary.json"
    screen_json.write_text(json.dumps(screen_stats, indent=2), encoding="utf-8")
    log(f"Screening summary: {json.dumps(screen_stats)}")

    # Also save Mills A-2 rezoning-required context polygons for map/web
    mills_a2_gdf = mills_annexed[mills_a2_mask | mills_a2_split_mask][["TAXPIN", "PRIMARYCBZONING", "PROPCLASS", "geometry"]].copy()
    mills_a2_gdf["acres"] = (mills_a2_gdf.geometry.area / ACRE_M2).round(2)
    mills_a2_gdf.to_crs("EPSG:4326").to_file(RESULTS_DIR / "mills_a2_context.geojson", driver="GeoJSON")

    # Select & verify the 10-site shortlist
    selected = []
    for code, fips, taxpin, label in PRIMARY_SHORTLIST:
        sub = in_city[(in_city["county_fips"] == fips) & (in_city["TAXPIN"] == taxpin)]
        if len(sub) != 1:
            raise RuntimeError(f"Expected 1 parcel for {code} ({fips}/{taxpin}), found {len(sub)}")
        r = sub.iloc[0]
        ov = r.geometry.intersection(pi_i2_union)
        z_poly, z_ac = largest_poly(ov)
        net_poly, net_ac = largest_poly(z_poly.difference(sfha_union).difference(wet_union).difference(pad_union))
        buildable = net_poly.buffer(-SETBACK_M)
        if buildable.is_empty or buildable.geom_type != "Polygon":
            buildable, _ = largest_poly(buildable)
        placements, fp_lbl, fp_ang = generate_valid_placements(buildable, step=10.0)
        if not placements and code == "CB10":
            log(f"WARN: Primary CB10 ({taxpin}, net={net_ac:.2f} ac) could not fit 10.0 ac footprint with {SETBACK_M} m setback; testing fallbacks.")
            for fc, ff, ft, fl in FALLBACK_CB10:
                fsub = in_city[(in_city["county_fips"] == ff) & (in_city["TAXPIN"] == ft)]
                fr = fsub.iloc[0]
                fov = fr.geometry.intersection(pi_i2_union)
                fz_poly, fz_ac = largest_poly(fov)
                fnet_poly, fnet_ac = largest_poly(fz_poly.difference(sfha_union).difference(wet_union).difference(pad_union))
                fbuild = fnet_poly.buffer(-SETBACK_M)
                if fbuild.geom_type != "Polygon":
                    fbuild, _ = largest_poly(fbuild)
                fpl, ffpl, ffang = generate_valid_placements(fbuild, step=10.0)
                if fpl:
                    log(f"FALLBACK SELECTED for CB10: {ff}/{ft} ({fl}), net={fnet_ac:.2f} ac, {len(fpl)} valid placements ({ffpl} @ {ffang} deg)")
                    r, z_poly, z_ac, net_poly, net_ac, placements, fp_lbl, fp_ang, fips, taxpin, label = (
                        fr, fz_poly, fz_ac, fnet_poly, fnet_ac, fpl, ffpl, ffang, ff, ft, fl
                    )
                    break
        if not placements:
            raise RuntimeError(f"Shortlist site {code} ({fips}/{taxpin}) failed 10.0 ac footprint fit (net={net_ac:.2f} ac)!")
        selected.append({
            "code": code, "fips": fips, "taxpin": taxpin, "label": label,
            "row": r, "z_poly": z_poly, "z_ac": z_ac, "net_poly": net_poly, "net_ac": net_ac,
            "placements": placements, "fp_lbl": fp_lbl, "fp_ang": fp_ang,
        })
        log(f"SHORTLIST {code}: {fips}/{taxpin} | {label} | parcel={r.geometry.area/ACRE_M2:.2f} ac | zoned={z_ac:.2f} ac | net={net_ac:.2f} ac | {len(placements)} valid placements ({fp_lbl} @ {fp_ang} deg)")

    # Evaluate adjoining-parcel acquisition potential for compact sites (< 35 net ac)
    # Candidate neighbor must be in_city, not residential, not the parcel itself, touching, P-I/I-2 zoned, >= 5 ac
    non_res_pi_i2 = in_city[(~in_city["PROPCLASS"].apply(is_res)) & (in_city.index.isin(qual_gdf["fid"].tolist()) | (in_city["PRIMARYCBZONING"].fillna("").str.contains("P-I|I-2")))].copy()

    site_records = []
    for item in selected:
        code = item["code"]
        r = item["row"]
        fid = int(r["fid_val"])
        orig_geom = make_valid(r.geometry)
        orig_ac = orig_geom.area / ACRE_M2
        z_poly = item["z_poly"]

        # Street entrance: nearest point on site parcel boundary to nearest non-ramp/non-interstate public street
        st_idx_nr = streets_nonramp_sidx.nearest(orig_geom, return_all=False)[1][0]
        st_row_nr = streets_nonramp.iloc[st_idx_nr]
        st_d_nr = float(orig_geom.distance(st_row_nr.geometry))
        p_site_ent, _ = nearest_points(orig_geom, st_row_nr.geometry)

        # Also record true nearest street of ANY class for street_distance_m metric
        st_dist_any, st_row_any = min_dist_to_gdf(orig_geom, streets_gdf, streets_all_sidx)

        # Evaluate each valid on-parcel placement
        scored_pl = []
        for cx, cy, fp, ang, slbl in item["placements"]:
            d_res, res_row = min_dist_to_gdf(fp, res_gdf, res_sidx)
            d_ent = fp.distance(p_site_ent)
            scored_pl.append((d_res, d_ent, cx, cy, fp, ang, slbl, res_row))

        # Baseline = valid placement closest to street entrance (legal-minimum front/street access placement)
        baseline = min(scored_pl, key=lambda t: t[1])
        # On-parcel wider = valid placement maximizing residential separation
        onparcel_wider = max(scored_pl, key=lambda t: t[0])

        # Check adjoining-parcel expansion for compact sites (orig_ac <= 35 ac)
        chosen_wider = onparcel_wider
        adjoining_row = None
        adjoining_ac = 0.0
        added_reason = "On-parcel shift; wider layout fits inside original parcel."

        if orig_ac <= 35.0:
            best_adj = None
            touches = non_res_pi_i2[non_res_pi_i2.geometry.touches(orig_geom) | (non_res_pi_i2.geometry.distance(orig_geom) <= 2.0)]
            for afid, arow in touches.iterrows():
                if int(afid) == fid:
                    continue
                ag = make_valid(arow.geometry)
                if ag.area / ACRE_M2 < 5.0:
                    continue
                comb_z = unary_union([orig_geom, ag]).intersection(pi_i2_union)
                cz_poly, _ = largest_poly(comb_z)
                cnet_poly, cnet_ac = largest_poly(cz_poly.difference(sfha_union).difference(wet_union).difference(pad_union))
                cbuild = cnet_poly.buffer(-SETBACK_M)
                if cbuild.geom_type != "Polygon":
                    cbuild, _ = largest_poly(cbuild)
                c_pl, c_slbl, c_ang = generate_valid_placements(cbuild, step=10.0)
                if not c_pl:
                    continue
                c_scored = []
                for cx, cy, fp, ang, slbl in c_pl:
                    d_res, res_row = min_dist_to_gdf(fp, res_gdf, res_sidx)
                    d_ent = fp.distance(p_site_ent)
                    c_scored.append((d_res, d_ent, cx, cy, fp, ang, slbl, res_row))
                c_best = max(c_scored, key=lambda t: t[0])
                gain_over_onparcel = c_best[0] - onparcel_wider[0]
                if gain_over_onparcel >= 25.0:
                    if best_adj is None or c_best[0] > best_adj[0]:
                        best_adj = (c_best[0], c_best, arow, ag.area / ACRE_M2, gain_over_onparcel)
            if best_adj is not None:
                _, chosen_wider, adjoining_row, adjoining_ac, g_over = best_adj
                added_reason = (
                    f"Adjoining parcel {adjoining_row['county_fips']}/{adjoining_row['TAXPIN']} "
                    f"({adjoining_ac:.2f} ac) added; gains {g_over:.1f} m beyond best on-parcel placement."
                )
                log(f"ADJOINING EXPANSION {code}: +{adjoining_ac:.2f} ac ({adjoining_row['TAXPIN']}) -> sep {onparcel_wider[0]:.1f} m to {chosen_wider[0]:.1f} m (+{g_over:.1f} m)")

        site_geom_mp = to_multipolygon(orig_geom)  # Original parcel polygon is site review unit
        combined_land_ac = orig_ac + adjoining_ac
        baseline_land_ac = orig_ac
        wider_land_ac = combined_land_ac if adjoining_row is not None else orig_ac

        # Environmental unique overlaps over the original site polygon
        sfha_ov = orig_geom.intersection(sfha_union)
        sfha_ac = float(sfha_ov.area / ACRE_M2)
        flood_gap_ac = float(orig_geom.difference(flood_all_union).area / ACRE_M2)
        flood_conf_ac = float(orig_geom.intersection(flood_conflict_geom).area / ACRE_M2)
        wet_ov = orig_geom.intersection(wet_union)
        wet_ac = float(wet_ov.area / ACRE_M2)
        pad_ov = orig_geom.intersection(pad_union)
        pad_ac = float(pad_ov.area / ACRE_M2)

        # Detailed flood breakdown by zone/subtype
        flood_hits = flood_gdf[flood_gdf.intersects(orig_geom)]
        flood_details = {}
        for z_grp, grp_df in flood_hits.groupby(flood_hits["FLD_ZONE"].fillna("UNK") + " | " + flood_hits["ZONE_SUBTY"].fillna("NONE")):
            area_ac = float(orig_geom.intersection(unary_union(grp_df.geometry)).area / ACRE_M2)
            if area_ac > 0.001:
                flood_details[z_grp] = (round(area_ac, 4), list(grp_df["OBJECTID"].astype(str)))

        # Detailed wetland breakdown by type + imagery year
        wet_hits = wet_gdf[wet_gdf.intersects(orig_geom)]
        wet_details = {}
        for wt, grp_df in wet_hits.groupby(wet_hits["WETLAND_TYPE"].fillna("Unknown")):
            area_ac = float(orig_geom.intersection(unary_union(grp_df.geometry)).area / ACRE_M2)
            if area_ac > 0.001:
                wproj_hits = wproj_gdf[wproj_gdf.intersects(orig_geom.intersection(unary_union(grp_df.geometry)))]
                yrs = ",".join(sorted({str(int(y)) for y in wproj_hits["IMAGE_YR"].dropna()})) or "unknown"
                wet_details[wt] = (round(area_ac, 4), yrs, list(grp_df["OBJECTID"].astype(str)))

        # Detailed PAD-US breakdown
        pad_hits = pad_gdf[pad_gdf.intersects(orig_geom)]
        pad_details = {}
        for (unm, gap), grp_df in pad_hits.groupby([pad_hits["Unit_Nm"].fillna("Unnamed"), pad_hits["GAP_Sts"].fillna("UNK")]):
            area_ac = float(orig_geom.intersection(unary_union(grp_df.geometry)).area / ACRE_M2)
            if area_ac > 0.001:
                pad_details[f"{unm} (GAP {gap})"] = (round(area_ac, 4), list(grp_df["OBJECTID"].astype(str)))

        # FIRM panels covering site
        firm_hits = firm_gdf[firm_gdf.intersects(orig_geom)]
        firm_dates = ",".join(sorted({str(d)[:10] for d in firm_hits["EFF_DATE"].dropna()})) or "unknown"

        # Zoning breakdown
        z_hits = pi_i2[pi_i2.intersects(orig_geom)]
        z_codes = ",".join(sorted(z_hits["Zoning"].unique()))
        z_ov_ac = float(orig_geom.intersection(pi_i2_union).area / ACRE_M2)
        z_uncov_m2 = float(orig_geom.difference(unary_union(zoning_gdf.geometry)).area)

        # Transmission distance (straight-line metres across city limit)
        tx_dist_m, tx_row = min_dist_to_gdf(orig_geom, tx_gdf, tx_sidx)
        tx_volt = int(tx_row["VOLTAGE"]) if pd.notna(tx_row["VOLTAGE"]) and int(tx_row["VOLTAGE"]) > 0 else None
        tx_status = str(tx_row["STATUS"] or "UNKNOWN")
        tx_id = str(tx_row["ID"])

        # Residential parcel counts at 500 m and 1000 m + tract breakdown proxy
        buf500 = orig_geom.buffer(500.0)
        buf1000 = orig_geom.buffer(1000.0)
        r500_df = res_gdf.iloc[res_sidx.query(buf500, predicate="intersects")]
        r1000_df = res_gdf.iloc[res_sidx.query(buf1000, predicate="intersects")]

        # Completeness check for 500 m, 1000 m, and layout separations
        c500_ok, c500_uncov_ac = verify_residential_completeness(orig_geom, 500.0, city_geom, pot_county, mills_county)
        c1000_ok, c1000_uncov_ac = verify_residential_completeness(orig_geom, 1000.0, city_geom, pot_county, mills_county)
        b_ok, b_uncov = verify_residential_completeness(baseline[4], baseline[0], city_geom, pot_county, mills_county)
        w_ok, w_uncov = verify_residential_completeness(chosen_wider[4], chosen_wider[0], city_geom, pot_county, mills_county)

        # Nearest residential connector lines for visualization
        bp1, bp2 = nearest_points(baseline[4], baseline[7].geometry)
        wp1, wp2 = nearest_points(chosen_wider[4], chosen_wider[7].geometry)

        # Tract breakdown for 1000 m residential parcels (proxy for neighborhoods)
        tract_counts = {}
        if len(r1000_df) > 0:
            pts = r1000_df.geometry.representative_point()
            tj = gpd.sjoin(gpd.GeoDataFrame({"p": r1000_df["TAXPIN"].values}, geometry=pts.values, crs="EPSG:26915"),
                           tracts_gdf[["GEOID", "NAME", "geometry"]], how="left", predicate="within")
            for gid, cnt in tj["GEOID"].fillna("OUTSIDE").value_counts().head(5).items():
                tract_counts[str(gid)] = int(cnt)

        site_records.append({
            "code": code, "fips": item["fips"], "taxpin": item["taxpin"], "label": item["label"],
            "propclass": str(r["PROPCLASS"] or ""), "zoning": z_codes,
            "parcel_fid": fid, "orig_geom": site_geom_mp, "orig_ac": orig_ac,
            "zoned_ac": item["z_ac"], "zoned_total_ac": z_ov_ac, "z_uncov_m2": z_uncov_m2,
            "net_ac": item["net_ac"],
            "adjoining_fid": int(adjoining_row["fid_val"]) if adjoining_row is not None else None,
            "adjoining_taxpin": str(adjoining_row["TAXPIN"]) if adjoining_row is not None else None,
            "adjoining_fips": str(adjoining_row["county_fips"]) if adjoining_row is not None else None,
            "adjoining_geom": to_multipolygon(adjoining_row.geometry) if adjoining_row is not None else None,
            "adjoining_ac": adjoining_ac,
            "added_reason": added_reason,
            "entrance_pt": p_site_ent, "entrance_street": str(st_row_nr["LABEL"] or "Unnamed street"),
            "entrance_dist_m": st_d_nr,
            "st_dist_any_m": st_dist_any, "st_any_label": str(st_row_any["LABEL"] or "Unnamed"),
            "st_any_ds": str(st_row_any["dataset_id"]),
            "tx_dist_m": tx_dist_m, "tx_id": tx_id, "tx_volt": tx_volt, "tx_status": tx_status,
            "sfha_ac": sfha_ac, "flood_gap_ac": flood_gap_ac, "flood_conf_ac": flood_conf_ac,
            "flood_details": flood_details, "firm_dates": firm_dates,
            "wet_ac": wet_ac, "wet_details": wet_details,
            "pad_ac": pad_ac, "pad_details": pad_details,
            "res500": int(len(r500_df)), "res1000": int(len(r1000_df)),
            "c500_ok": c500_ok, "c500_uncov_ac": c500_uncov_ac,
            "c1000_ok": c1000_ok, "c1000_uncov_ac": c1000_uncov_ac,
            "tract_counts_1000": tract_counts,
            "baseline": {
                "sep_m": baseline[0], "land_ac": baseline_land_ac, "geom": to_multipolygon(baseline[4]),
                "shape": baseline[6], "angle": baseline[5], "res_taxpin": str(baseline[7]["TAXPIN"]),
                "res_fips": str(baseline[7]["county_fips"]), "res_complete": b_ok, "res_uncov_ac": b_uncov,
                "line": LineString([bp1, bp2]),
            },
            "wider": {
                "sep_m": chosen_wider[0], "land_ac": wider_land_ac, "geom": to_multipolygon(chosen_wider[4]),
                "shape": chosen_wider[6], "angle": chosen_wider[5], "res_taxpin": str(chosen_wider[7]["TAXPIN"]),
                "res_fips": str(chosen_wider[7]["county_fips"]), "res_complete": w_ok, "res_uncov_ac": w_uncov,
                "line": LineString([wp1, wp2]),
            },
        })

    # Write geometries via OGR (preserves GPKG binary headers & R-Tree indexes) and attributes via SQLite
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(26915)

    # First insert facility_spec & analysis runs via sqlite3
    with closing(sqlite3.connect(GPKG_PATH)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.execute(
            "INSERT INTO facility_spec (facility_id, name, capacity_mw, footprint_ac, height_m) VALUES (1, ?, ?, ?, ?)",
            (FACILITY_NAME, float(CAPACITY_MW), float(FOOTPRINT_AC), float(HEIGHT_M)),
        )
        run_id_vec = 1
        db.execute(
            "INSERT INTO analysis_run (run_id, name, method, parameters) VALUES (?, ?, ?, ?)",
            (
                run_id_vec,
                "step1_vector_screening_and_layouts",
                "EPSG:26915 planar overlay + 10 m grid fixed 10.0 ac layout optimization",
                json.dumps({
                    "facility_mw": CAPACITY_MW, "footprint_ac": FOOTPRINT_AC, "height_m": HEIGHT_M,
                    "setback_m": SETBACK_M, "zoning_rule": "P-I and I-2 strictly",
                    "res_tokens": sorted(RES_TOKENS), "res_search_radii_m": [500, 1000],
                    "adjoining_trigger_gain_m": 25.0,
                }),
            ),
        )
        for ds_id in (
            "boundary", "pottawattamie_county", "mills_county", "parcels", "parcel_context",
            "parcels_mills", "parcel_context_mills", "zoning", "flood_zones", "firm_panels",
            "wetlands", "wetland_projects", "protected_areas", "roads", "roads_mills",
            "transmission_2024", "tracts_2024", "naip_2025",
        ):
            db.execute("INSERT INTO run_source (run_id, dataset_id) VALUES (?, ?)", (run_id_vec, ds_id))

    # Write spatial rows using OGR
    ds = ogr.Open(str(GPKG_PATH), 1)
    ds.ExecuteSQL("PRAGMA foreign_keys = ON")
    ds.StartTransaction()

    site_lyr = ds.GetLayerByName("site")
    layout_lyr = ds.GetLayerByName("layout")
    ent_lyr = ds.GetLayerByName("site_entrance")

    for i, s in enumerate(site_records, 1):
        f = ogr.Feature(site_lyr.GetLayerDefn())
        f.SetFID(i)
        f.SetField("name", f"{s['code']} - {s['label']}")
        f.SetField("facility_id", 1)
        f.SetField("screening_status", "qualifies")
        f.SetField(
            "screening_note",
            f"Adopted {s['zoning']} inside Iowa DOT city limit ({s['fips']}/{s['taxpin']}); "
            f"{s['net_ac']:.2f} ac net unconstrained contiguous land fits 10.0 ac footprint + {SETBACK_M:.0f} m setback.",
        )
        f.SetGeometry(ogr.CreateGeometryFromWkb(s["orig_geom"].wkb))
        site_lyr.CreateFeature(f)
        s["site_id"] = i

        # Baseline layout (2*i - 1) and Wider layout (2*i)
        for j, (kind, ldata) in enumerate([("baseline", s["baseline"]), ("wider", s["wider"])]):
            lid = (i - 1) * 2 + j + 1
            lf = ogr.Feature(layout_lyr.GetLayerDefn())
            lf.SetFID(lid)
            lf.SetField("site_id", i)
            lf.SetField("kind", kind)
            lf.SetField("plan_status", "hypothetical")
            lf.SetField("plan_reference", f"Hypothetical {ldata['shape']} @ {ldata['angle']} deg; 10 m setback")
            lf.SetGeometry(ogr.CreateGeometryFromWkb(ldata["geom"].wkb))
            layout_lyr.CreateFeature(lf)
            ldata["layout_id"] = lid

        ef = ogr.Feature(ent_lyr.GetLayerDefn())
        ef.SetFID(i)
        ef.SetField("site_id", i)
        ef.SetField("label", f"{s['code']} Primary Access ({s['entrance_street']})")
        ef.SetField(
            "evidence",
            f"Nearest public non-ramp street segment ({s['entrance_street']}, {s['entrance_dist_m']:.1f} m from parcel edge); driveable access requires field verification.",
        )
        ef.SetGeometry(ogr.CreateGeometryFromWkb(s["entrance_pt"].wkb))
        ent_lyr.CreateFeature(ef)

    ds.CommitTransaction()
    ds = None

    # Populate site_parcel, site_check, measurement, measurement_evidence
    def add_meas(db, run_id, ds_id, scope, metric_id, site_id, layout_id, detail, value, status, vintage, note, evidence=None):
        cur = db.execute(
            """INSERT INTO measurement
               (run_id, input_dataset_id, scope, metric_id, site_id, layout_id, detail, value, status, vintage, note, moe90)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
            (run_id, ds_id, scope, metric_id, site_id, layout_id, detail, float(value) if value is not None else None, status, vintage, note),
        )
        mid = cur.lastrowid
        if evidence:
            for eds, erec, edate, enote in evidence:
                db.execute(
                    "INSERT INTO measurement_evidence (measurement_id, run_id, dataset_id, source_record, source_date, note) VALUES (?, ?, ?, ?, ?, ?)",
                    (mid, run_id, eds, str(erec), edate, enote),
                )

    with closing(sqlite3.connect(GPKG_PATH)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        for s in site_records:
            sid = s["site_id"]
            parcel_ds = "parcels_mills" if s["fips"] == "19129" else "parcels"
            db.execute(
                "INSERT INTO site_parcel (site_id, parcel_fid, role) VALUES (?, ?, 'original')",
                (sid, s["parcel_fid"]),
            )
            if s["adjoining_fid"] is not None:
                db.execute(
                    "INSERT INTO site_parcel (site_id, parcel_fid, role) VALUES (?, ?, 'additional')",
                    (sid, s["adjoining_fid"]),
                )

            # Site checks (including independent unresolved utility checks!)
            checks = [
                ("city_coverage", "verified", f"Inside Iowa DOT Council Bluffs limit ({s['fips']}/{s['taxpin']}).", "boundary"),
                ("zoning", "verified", f"Mapped {s['zoning']} ({s['zoned_total_ac']:.2f} ac overlay; {s['z_uncov_m2']:.1f} m^2 unmapped edge). Approval path requires City confirmation (P-I plan / I-2 permit).", "zoning"),
                ("contiguous_fit", "verified", f"{s['net_ac']:.2f} ac contiguous net buildable land fits fixed 10.0 ac footprint + {SETBACK_M:.0f} m analytical setback.", parcel_ds),
                ("flood_rule", "verified" if s["sfha_ac"] == 0 and s["flood_gap_ac"] == 0 else "unresolved", f"SFHA={s['sfha_ac']:.2f} ac, unknown gap={s['flood_gap_ac']:.2f} ac, conflict={s['flood_conf_ac']*ACRE_M2:.1f} m^2; panels {s['firm_dates']}.", "flood_zones"),
                ("habitat_rule", "verified" if s["wet_ac"] == 0 and s["pad_ac"] == 0 else "unresolved", f"Mapped NWI={s['wet_ac']:.2f} ac, PAD-US={s['pad_ac']:.2f} ac. Field delineation required for regulatory boundaries.", "wetlands"),
                ("street_access", "unresolved", f"Mapped street {s['entrance_street']} at {s['entrance_dist_m']:.1f} m; legal curb-cut & truck access require engineering review.", "roads_mills" if s["fips"] == "19129" else "roads"),
                ("power_service", "unresolved", f"Nearest mapped line ID {s['tx_id']} ({s['tx_volt'] or 'unknown'} kV, {s['tx_status']}) at {s['tx_dist_m']:.1f} m. Available MW, interconnection queue & route feasibility unconfirmed.", "transmission_2024"),
                ("water_supply", "unresolved", "Dependable cooling water supply, allocation, and peak household impact unconfirmed; requires utility engineering evidence.", None),
                ("sewer_capacity", "unresolved", "Downstream sanitary sewer headroom, committed loads, and upgrade timing unconfirmed; requires Public Works confirmation.", None),
            ]
            for topic, finding, ev, dsid in checks:
                db.execute(
                    "INSERT INTO site_check (site_id, topic, finding, evidence, dataset_id) VALUES (?, ?, ?, ?, ?)",
                    (sid, topic, finding, ev, dsid),
                )

            # Site measurements
            add_meas(db, 1, parcel_ds, "site", "usable_ac", sid, None, "", s["net_ac"], "measured", "2026-07" if s["fips"] == "19129" else "2026", f"Largest contiguous P-I/I-2 piece outside SFHA, NWI, and PAD-US (gross zoned {s['zoned_ac']:.2f} ac).")
            add_meas(db, 1, "flood_zones", "site", "flood_ac", sid, None, "", s["sfha_ac"], "measured", s["firm_dates"], f"Unique mapped SFHA (A/AE/AH/AO) acres; panel effective dates {s['firm_dates']}.")
            for fdet, (fac, foids) in s["flood_details"].items():
                add_meas(db, 1, "flood_zones", "site", "flood_ac", sid, None, fdet, fac, "measured", s["firm_dates"], "Class subtotal (unique within class).", [("flood_zones", oid, s["firm_dates"], fdet) for oid in foids[:5]])
            add_meas(db, 1, "flood_zones", "site", "flood_unknown_ac", sid, None, "", s["flood_gap_ac"], "measured", s["firm_dates"], "Acres inside site without a mapped FEMA flood hazard polygon.")
            add_meas(db, 1, "flood_zones", "site", "flood_conflict_ac", sid, None, "", s["flood_conf_ac"], "measured", s["firm_dates"], "Acres where Zone X levee and 0.2% annual-chance subtypes overlap.")

            add_meas(db, 1, "wetlands", "site", "wetland_ac", sid, None, "", s["wet_ac"], "measured", "1982/2005 NWI", "Unique mapped NWI wetland/deepwater acres; cross-check visually against 2025 NAIP.")
            for wdet, (wac, wyrs, woids) in s["wet_details"].items():
                add_meas(db, 1, "wetlands", "site", "wetland_ac", sid, None, wdet, wac, "measured", wyrs, f"NWI habitat subtotal; imagery year(s) {wyrs}.", [("wetlands", oid, wyrs, wdet) for oid in woids[:5]])

            add_meas(db, 1, "protected_areas", "site", "protected_ac", sid, None, "", s["pad_ac"], "measured", "PAD-US", "Unique mapped PAD-US protected acres; verify legal restrictions separately.")
            for pdet, (pac, poids) in s["pad_details"].items():
                add_meas(db, 1, "protected_areas", "site", "protected_ac", sid, None, pdet, pac, "measured", "PAD-US", "PAD-US unit subtotal.", [("protected_areas", oid, None, pdet) for oid in poids[:5]])

            c500_note = "Complete coverage inside city + 500 m fringe." if s["c500_ok"] else f"Incomplete 500 m search ({s['c500_uncov_ac']:.1f} ac beyond county/fringe download)."
            c1000_note = "Complete coverage inside city + 500 m fringe." if s["c1000_ok"] else f"Incomplete 1000 m search ({s['c1000_uncov_ac']:.1f} ac beyond county/fringe download); tracts proxy neighborhoods."
            add_meas(db, 1, parcel_ds, "site", "residential_count", sid, None, "500m", s["res500"], "measured" if s["c500_ok"] else "incomplete", "2026/2022", f"R/M/RB/GR parcels intersecting 500 m buffer. {c500_note}")
            add_meas(db, 1, parcel_ds, "site", "residential_count", sid, None, "1000m", s["res1000"], "measured" if s["c1000_ok"] else "incomplete", "2026/2022", f"R/M/RB/GR parcels intersecting 1000 m buffer. {c1000_note}")
            for tgid, tcnt in s["tract_counts_1000"].items():
                add_meas(db, 1, "tracts_2024", "site", "residential_count", sid, None, f"1000m_tract_{tgid}", tcnt, "measured" if s["c1000_ok"] else "incomplete", "2024/2026", "Tract-level neighborhood proxy count inside 1000 m buffer.")

            add_meas(db, 1, s["st_any_ds"], "site", "street_distance_m", sid, None, "", s["st_dist_any_m"], "measured", "2026/2021", f"Shortest planar distance to mapped street ({s['st_any_label']}).")
            add_meas(db, 1, "transmission_2024", "site", "transmission_distance_m", sid, None, "", s["tx_dist_m"], "measured", "2024-09-30", f"Straight-line to mapped line {s['tx_id']} ({s['tx_volt'] or 'unknown'} kV, status={s['tx_status']}); interconnection/MW unconfirmed.", [("transmission_2024", s["tx_id"], "2024-09-30", f"{s['tx_volt'] or 'unknown'} kV, {s['tx_status']}")])

            # Layout measurements (baseline & wider)
            for kind, ldata in [("baseline", s["baseline"]), ("wider", s["wider"])]:
                lid = ldata["layout_id"]
                sep_status = "measured" if ldata["res_complete"] else "incomplete"
                sep_note = (
                    f"Shortest distance from hypothetical {ldata['shape']} ({ldata['angle']} deg) edge to residential parcel {ldata['res_fips']}/{ldata['res_taxpin']}."
                    + ("" if ldata["res_complete"] else f" Search radius extends {ldata['res_uncov_ac']:.1f} ac beyond county/500 m fringe.")
                )
                add_meas(db, 1, parcel_ds, "layout", "residential_separation_m", None, lid, "", ldata["sep_m"], sep_status, "2026/2022", sep_note, [(parcel_ds if ldata["res_fips"] == s["fips"] else ("parcel_context_mills" if ldata["res_fips"] == "19129" else "parcel_context"), ldata["res_taxpin"], None, "Nearest R/M/RB/GR parcel")])
                add_meas(db, 1, parcel_ds, "layout", "land_required_ac", None, lid, "", ldata["land_ac"], "measured", "2026", f"Total parcel land required. {s['added_reason'] if kind == 'wider' else 'Original parcel only.'}")
                # Land conversion proxy labeled explicitly as incomplete
                cls_lbl = f"proxy_PROPCLASS_{s['propclass'].replace(',', '_').replace(' ', '') or 'UNK'}"
                add_meas(db, 1, "naip_2025", "layout", "land_conversion_ac", None, lid, cls_lbl, FOOTPRINT_AC, "incomplete", "2025 NAIP / 2026 PROPCLASS", "Disturbance footprint uses parcel PROPCLASS as screening proxy; classified land-cover raster required for exact conversion type.")

        # Validate DB integrity and layout_comparison view!
        fks = db.execute("PRAGMA foreign_key_check").fetchall()
        ic = db.execute("PRAGMA integrity_check").fetchall()
        lc_rows = db.execute("SELECT site_id, baseline_separation_m, wider_separation_m, separation_gain_m, baseline_land_ac, wider_land_ac, added_land_ac, comparison_status FROM layout_comparison ORDER BY site_id").fetchall()

    log(f"PRAGMA foreign_key_check: {fks}")
    log(f"PRAGMA integrity_check: {ic}")
    if fks or ic != [("ok",)]:
        raise RuntimeError(f"Database integrity failure: FK={fks}, IC={ic}")

    # Export layout connector lines & adjoining parcels as GeoJSON for QGIS / web / cartography
    conn_rows = []
    conn_geoms = []
    adj_rows = []
    adj_geoms = []
    summary_list = []
    for s in site_records:
        for kind in ("baseline", "wider"):
            conn_rows.append({"site_code": s["code"], "kind": kind, "sep_m": round(s[kind]["sep_m"], 2), "res_taxpin": s[kind]["res_taxpin"]})
            conn_geoms.append(s[kind]["line"])
        if s["adjoining_geom"] is not None:
            adj_rows.append({"site_code": s["code"], "county_fips": s["adjoining_fips"], "taxpin": s["adjoining_taxpin"], "acres": round(s["adjoining_ac"], 2)})
            adj_geoms.append(s["adjoining_geom"])
        summary_list.append({
            "site_id": s["site_id"], "code": s["code"], "label": s["label"],
            "county_fips": s["fips"], "county_name": "Mills" if s["fips"] == "19129" else "Pottawattamie",
            "taxpin": s["taxpin"], "propclass": s["propclass"], "zoning": s["zoning"],
            "parcel_ac": round(s["orig_ac"], 2), "zoned_ac": round(s["zoned_ac"], 2), "net_ac": round(s["net_ac"], 2),
            "sfha_ac": round(s["sfha_ac"], 2), "flood_gap_ac": round(s["flood_gap_ac"], 2),
            "wet_ac": round(s["wet_ac"], 2), "pad_ac": round(s["pad_ac"], 2),
            "res500": s["res500"], "res1000": s["res1000"],
            "street_dist_m": round(s["st_dist_any_m"], 1), "entrance_street": s["entrance_street"],
            "tx_dist_m": round(s["tx_dist_m"], 1), "tx_id": s["tx_id"], "tx_volt": s["tx_volt"], "tx_status": s["tx_status"],
            "baseline_sep_m": round(s["baseline"]["sep_m"], 1), "wider_sep_m": round(s["wider"]["sep_m"], 1),
            "sep_gain_m": round(s["wider"]["sep_m"] - s["baseline"]["sep_m"], 1),
            "baseline_land_ac": round(s["baseline"]["land_ac"], 2), "wider_land_ac": round(s["wider"]["land_ac"], 2),
            "added_land_ac": round(s["wider"]["land_ac"] - s["baseline"]["land_ac"], 2),
            "adjoining_taxpin": s["adjoining_taxpin"],
            "baseline_res_complete": s["baseline"]["res_complete"],
            "wider_res_complete": s["wider"]["res_complete"],
            "res500_complete": s["c500_ok"], "res1000_complete": s["c1000_ok"],
            "baseline_shape": s["baseline"]["shape"], "wider_shape": s["wider"]["shape"],
            "utility_power": "Unconfirmed", "utility_water": "Unconfirmed", "utility_sewer": "Unconfirmed",
        })

    gpd.GeoDataFrame(conn_rows, geometry=conn_geoms, crs="EPSG:26915").to_crs("EPSG:4326").to_file(RESULTS_DIR / "layout_sep_lines.geojson", driver="GeoJSON")
    if adj_rows:
        gpd.GeoDataFrame(adj_rows, geometry=adj_geoms, crs="EPSG:26915").to_crs("EPSG:4326").to_file(RESULTS_DIR / "adjoining_parcels.geojson", driver="GeoJSON")
    else:
        (RESULTS_DIR / "adjoining_parcels.geojson").write_text('{"type":"FeatureCollection","features":[]}', encoding="utf-8")

    (RESULTS_DIR / "shortlist_summary.json").write_text(json.dumps(summary_list, indent=2), encoding="utf-8")

    log("=== LAYOUT COMPARISON VIEW OUTPUT ===")
    def _fmt(v, unit="", dec=1):
        return "NULL" if v is None else f"{v:.{dec}f}{unit}"
    for row in lc_rows:
        log(f"  site_id={row[0]:2d} | base_sep={_fmt(row[1],'m')} | wider_sep={_fmt(row[2],'m')} | gain={_fmt(row[3],'m')} | base_ac={_fmt(row[4],'',2)} | wider_ac={_fmt(row[5],'',2)} | added={_fmt(row[6],'',2)} | status={row[7]}")

    final_hash = lh.sha256_file(GPKG_PATH)
    log(f"Post-Step-1 siting_review.gpkg SHA-256: {final_hash}")
    lh.update_audit("step1_screening_and_layouts", {
        "screening": screen_stats,
        "shortlist_count": len(summary_list),
        "positive_added_land_sites": [x["code"] for x in summary_list if x["added_land_ac"] > 0],
        "mills_sites": [x["code"] for x in summary_list if x["county_fips"] == "19129"],
        "gpkg_sha256": final_hash,
        "fk_errors": len(fks),
        "integrity_check": ic[0][0],
    }, PROJECT_DIR)
    log("=== STEP 1 COMPLETE ===")


if __name__ == "__main__":
    main()
