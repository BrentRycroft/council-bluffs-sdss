#!/usr/bin/env python3
"""Verify the Part 2 GeoPackage against the project files with OSGeoLive Python.

Run from the project directory with:
    /usr/bin/python3 scripts/check_review_database.py

The delivered database is opened read-only. All trial writes are made to a
temporary SQLite backup and discarded. No parcel is screened or shortlisted.
"""

import argparse
from contextlib import redirect_stdout
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import uuid

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from osgeo import gdal
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeatureRequest,
    QgsGeometry,
    QgsProject,
    QgsVectorLayer,
)


ROOT = Path(__file__).resolve().parents[1]
WORKING_CRS = "EPSG:26915"
PARCEL = "754321401003"
TEST_TRACT = "31055003000"
ACS_FIELDS = ("C24030_E006", "C24030_M006", "C24030_E033", "C24030_M033")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def qgis_layer(path, table=None):
    uri = str(path)
    if table:
        uri += "|layername=" + table
    layer = QgsVectorLayer(uri, table or path.stem, "ogr")
    require(layer.isValid(), f"QGIS could not open {uri}")
    return layer


def verify_sources(db, project_root):
    catalog = list(db.execute("SELECT * FROM source_dataset ORDER BY dataset_id"))
    by_id = {row["dataset_id"]: row for row in catalog}
    expected_keys = {
        "boundary", "boundary_county", "pottawattamie_county", "mills_county",
        "parcels", "parcel_context", "parcels_mills", "parcel_context_mills",
        "roads", "roads_mills", "zoning", "flood_zones", "firm_panels",
        "elevation_10m", "wetlands", "wetland_projects", "protected_areas",
        "transmission_2024", "tracts_2024", "construction_workers", "roads_osm",
        "naip_2025",
    }
    require(set(by_id) == expected_keys, "Source catalog differs from the 22 reviewed inputs")
    external = {name for name, row in by_id.items() if row["imported_table"] is None}
    require(external == {"elevation_10m", "naip_2025", "roads_osm"},
            f"Unexpected external-file registrations: {external}")
    counts = {}
    for row in catalog:
        name = row["dataset_id"]
        path = project_root / row["relative_path"]
        require(path.is_file(), f"Missing catalog file: {path}")
        require(digest(path) == row["sha256"], f"Source checksum mismatch: {name}")
        if path.suffix != ".geojson":
            continue
        features = json.loads(path.read_text(encoding="utf-8"))["features"]
        fields = sorted({k for feature in features for k in feature["properties"]})
        key = next(k for k in ("TAXPIN", "GEOID", "OBJECTID", "OBJECTID_1") if k in fields)
        table = identifier(row["imported_table"])
        column_list = ", ".join(identifier(f) for f in fields)
        stored = list(db.execute(f"SELECT {column_list} FROM {table} WHERE dataset_id=?", (name,)))
        records = {r[key]: tuple(r) for r in stored}
        require(len(records) == len(stored) == len(features) == row["source_count"],
                f"Duplicate key or inconsistent imported/catalog count for {name}")
        for feature in features:
            props = feature["properties"]
            require(records.get(props[key]) == tuple(props.get(f) for f in fields),
                    f"Source record or attribute differs: {name} {props[key]}")
        counts[name] = len(stored)
    print(f"Catalog: all {len(catalog)} original file hashes match, including the external rasters and PBF.")
    print("All original attribute fields and keys match in each vector source:", json.dumps(counts))
    return by_id


def verify_acs(db, csv_path):
    with csv_path.open(encoding="utf-8", newline="") as stream:
        source = {r["GEOID"]: tuple(int(r[f]) for f in ACS_FIELDS) for r in csv.DictReader(stream)}
    columns = ", ".join("a." + field for field in ACS_FIELDS)
    rows = db.execute(f"""
        SELECT t.GEOID, {columns}
        FROM tract AS t JOIN acs_construction AS a ON a.GEOID=t.GEOID
    """).fetchall()
    values = {r[0]: tuple(r[1:]) for r in rows}
    tract_count = db.execute("SELECT count(*) FROM tract").fetchone()[0]
    acs_count = db.execute("SELECT count(*) FROM acs_construction").fetchone()[0]
    require(len(rows) == len(source) == tract_count == acs_count == 266 and values == source,
            "The tract join does not reproduce every source ACS component")
    require(all(isinstance(k, str) and len(k) == 11 for k in values), "A tract key lost its format")
    male, male_moe, female, female_moe = values[TEST_TRACT]
    require((male, male_moe, female, female_moe) == (585, 218, 59, 65),
            "The Douglas County tract QA example changed")
    print(f"ACS: {len(rows)} tract joins agree with all four CSV fields. {TEST_TRACT}: "
          f"{male} + {female} = {male + female} residents; component 90% MOEs {male_moe} and {female_moe}.")


def overlay(parcel_geometry, zoning, working_geometry):
    """Clip candidate zones and independently measure parcel minus union of clips."""
    target = working_geometry(parcel_geometry)
    pieces = []
    zone_ids = []
    types = set()
    request = QgsFeatureRequest().setFilterRect(parcel_geometry.boundingBox())
    for feature in zoning.getFeatures(request):
        clip = target.intersection(working_geometry(feature.geometry()))
        require(not clip.lastError(), clip.lastError())
        if clip.area() > 0:
            pieces.append(clip)
            zone_ids.append(int(feature["OBJECTID"]))
            types.add(str(feature["Zoning"]))
    union = QgsGeometry.unaryUnion(pieces)
    gap = target.difference(union)
    require(not union.lastError() and not gap.lastError(), "City zoning overlay failed")
    return sorted(zone_ids), types, union.area() / target.area() * 100, gap.area()


def college_road_check(db_path, root, catalog):
    target_crs = QgsCoordinateReferenceSystem(WORKING_CRS)
    results = []
    for imported in (False, True):
        if imported:
            parcels = qgis_layer(db_path, "parcel")
            zones = qgis_layer(db_path, "zoning")
        else:
            parcels = qgis_layer(root / catalog["parcels"]["relative_path"])
            zones = qgis_layer(root / catalog["zoning"]["relative_path"])
        require(parcels.crs() == zones.crs(), "Parcel and zoning source CRS disagree")
        transform = QgsCoordinateTransform(parcels.crs(), target_crs, QgsProject.instance())

        def in_working_crs(geometry):
            g = QgsGeometry(geometry)
            if not imported:
                g.transform(transform)
            return g

        predicate = f"TAXPIN = '{PARCEL}'"
        if imported:
            predicate += """ AND "county_fips" = '19155'"""
        request = QgsFeatureRequest().setFilterExpression(predicate)
        selected = list(parcels.getFeatures(request))
        require(len(selected) == 1, "College Road parcel is missing or duplicated")
        results.append(overlay(selected[0].geometry(), zones, in_working_crs))
    for ids, types, pct, area in results:
        require(ids == [1851, 4006] and types == {"P-I"}, "College Road districts changed")
        # Compare reporting precision from the November 8 inspection; no snapping tolerance.
        require(round(pct, 2) == 99.84 and round(area, 1) == 271.3,
                f"College Road source/working overlay differs from the project log: {pct=}, {area=}")
    ids, _, pct, area = results[-1]
    print(f"QGIS overlay {PARCEL}: P-I records {ids} cover {pct:.2f}%, with "
          f"{area:.1f} m² uncovered, reproducing the independent source overlay.")


def mills_annexation_check(db_path, root, catalog):
    target_crs = QgsCoordinateReferenceSystem(WORKING_CRS)
    mills_pin = "034350010000000"
    results = []
    for imported in (False, True):
        if imported:
            parcels = qgis_layer(db_path, "parcel")
            zones = qgis_layer(db_path, "zoning")
        else:
            parcels = qgis_layer(root / catalog["parcels_mills"]["relative_path"])
            zones = qgis_layer(root / catalog["zoning"]["relative_path"])
        require(parcels.crs() == zones.crs(), "Mills parcel and zoning source CRS disagree")
        transform = QgsCoordinateTransform(parcels.crs(), target_crs, QgsProject.instance())

        def in_working_crs(geometry):
            g = QgsGeometry(geometry)
            if not imported:
                g.transform(transform)
            return g

        predicate = f"TAXPIN = '{mills_pin}'"
        if imported:
            predicate += """ AND "county_fips" = '19129'"""
        request = QgsFeatureRequest().setFilterExpression(predicate)
        selected = list(parcels.getFeatures(request))
        require(len(selected) == 1, f"Mills parcel {mills_pin} is missing or duplicated")
        results.append(overlay(selected[0].geometry(), zones, in_working_crs))
    require(results[0][0] == results[1][0] and results[0][1] == results[1][1],
            f"Mills zoning overlay mismatch between raw and GeoPackage: {results}")
    require(abs(results[0][2] - results[1][2]) < 0.01 and "I-2" in results[1][1],
            f"Unexpected Mills I-2 coverage on {mills_pin}: {results}")
    ids, types, pct, area = results[-1]
    print(f"QGIS overlay Mills {mills_pin}: Ordinance 6659 {sorted(types)} records {ids} cover {pct:.2f}% "
          f"({area:.1f} m² uncovered), matching raw source overlay.")


def verify_qgis(db_path, db):
    spatial = list(db.execute("SELECT table_name, srs_id FROM gpkg_geometry_columns ORDER BY 1"))
    for name, srs in spatial:
        layer = qgis_layer(db_path, name)
        count = db.execute(f"SELECT count(*) FROM {identifier(name)}").fetchone()[0]
        require(srs == 26915 and layer.crs().authid() == WORKING_CRS,
                f"Incorrect working CRS on {name}: {layer.crs().authid()}")
        require(layer.featureCount() == count, f"QGIS and SQLite counts differ for {name}")
    print(f"QGIS {Qgis.QGIS_VERSION} opened {len(spatial)} feature layers in {WORKING_CRS}; "
          "feature counts agree with SQL.")
    attributes = [row[0] for row in db.execute(
        "SELECT table_name FROM gpkg_contents WHERE data_type='attributes' ORDER BY 1"
    )]
    for table in attributes:
        layer = qgis_layer(db_path, table)
        count = db.execute(f"SELECT count(*) FROM {identifier(table)}").fetchone()[0]
        require(layer.featureCount() == count, f"QGIS and SQL attribute counts differ for {table}")
    print(f"QGIS also opened all {len(attributes)} registered attribute tables.")
    return len(spatial), len(attributes)


def known_geometry_issues(db_path):
    cases = {
        "parcel": ("TAXPIN", ("744412426004", "754315300012", "754413352004")),
        "zoning": ("OBJECTID", (1630, 1636)),
    }
    for table, (column, keys) in cases.items():
        layer = qgis_layer(db_path, table)
        literals = ", ".join(repr(key) for key in keys)
        predicate = f'"{column}" IN ({literals})'
        if table == "parcel":
            predicate += " AND county_fips='19155'"
        request = QgsFeatureRequest().setFilterExpression(predicate)
        flagged = {feature[column] for feature in layer.getFeatures(request)
                   if not feature.geometry().isGeosValid()}
        require(flagged == set(keys), f"Previously flagged {table} geometries changed: {flagged}")
    print("The three known parcel and two known zoning geometry exceptions remain identifiable.")


def sql_rows(dataset, sql):
    """Use the GeoPackage driver's own SQLite connection and geometry functions."""
    layer = dataset.ExecuteSQL(sql)
    if layer is None:
        return []
    try:
        return [tuple(feature.GetField(i) for i in range(feature.GetFieldCount()))
                for feature in layer]
    finally:
        dataset.ReleaseResultSet(layer)


def expect_rejection(dataset, sql, reason):
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        try:
            sql_rows(dataset, sql)
        except RuntimeError as error:
            require(reason.lower() in str(error).lower(),
                    f"Expected {reason!r}; another error occurred: {error}")
            return
    finally:
        gdal.PopErrorHandler()
    raise ValueError(f"Expected {reason!r} but write succeeded: {sql}")


def trial_records(snapshot):
    """Write labeled fixtures using the actual spatial driver in a disposable copy."""
    gdal.UseExceptions()
    with gdal.OpenEx(str(snapshot), gdal.OF_VECTOR | gdal.OF_UPDATE) as dataset:
        return exercise_domain(dataset)


def exercise_domain(dataset):
    sql_rows(dataset, "PRAGMA foreign_keys = ON")
    require(sql_rows(dataset, "PRAGMA foreign_keys") == [(1,)], "Foreign keys are disabled")
    tag = "QA " + uuid.uuid4().hex

    def next_key(table, key):
        return sql_rows(dataset, f"SELECT coalesce(max({key}), 0)+1 AS next_key FROM {table}")[0][0]

    site = next_key("site", "site_id")
    facility = next_key("facility_spec", "facility_id")
    baseline = next_key("layout", "layout_id")
    wider = baseline + 1
    run = next_key("analysis_run", "run_id")
    measurement = next_key("measurement", "measurement_id")
    entrance = next_key("site_entrance", "entrance_id")
    # An unmodified feature ID becomes OGR's FID, outside the result fields.
    parcel_key = sql_rows(dataset, f"""SELECT CAST(fid AS INTEGER) AS parcel_key FROM parcel
                           WHERE county_fips='19155' AND TAXPIN='{PARCEL}'""")[0][0]
    absent_parcel = next_key("parcel", "fid")
    dataset.StartTransaction()
    try:
        sql_rows(dataset, f"""
            INSERT INTO facility_spec(facility_id,name,capacity_mw,footprint_ac,height_m)
            VALUES ({facility},'{tag}',1,1,1)
        """)
        sql_rows(dataset, f"""
            INSERT INTO site(site_id,name,facility_id,geom)
            SELECT {site},'{tag}',{facility},geom FROM parcel WHERE fid={parcel_key}
        """)
        sql_rows(dataset, f"""
            INSERT INTO site_parcel(site_id,parcel_fid,role) VALUES ({site},{parcel_key},'original')
        """)
        sql_rows(dataset, f"""
            INSERT INTO layout(layout_id,site_id,kind)
            VALUES ({baseline},{site},'baseline'), ({wider},{site},'wider')
        """)
        sql_rows(dataset, f"""
            INSERT INTO analysis_run(run_id,name,method,parameters)
            VALUES ({run},'{tag}','Schema verification only','Synthetic layout and route values')
        """)
        sql_rows(dataset, f"""
            INSERT INTO run_source(run_id,dataset_id) VALUES ({run},'parcels'),({run},'zoning')
        """)
        sql_rows(dataset, f"""
            INSERT INTO measurement(measurement_id,run_id,input_dataset_id,scope,layout_id,metric_id,value,status,note)
            VALUES ({measurement},  {run},'parcels','layout',{baseline},'land_required_ac',5,'measured','Test'),
                   ({measurement+1},{run},'parcels','layout',{wider},'land_required_ac',5,'measured','Test'),
                   ({measurement+2},{run},'parcels','layout',{baseline},'residential_separation_m',20,'measured','Test'),
                   ({measurement+3},{run},'parcels','layout',{wider},'residential_separation_m',NULL,'unknown','Test coverage gap')
        """)
        sql_rows(dataset, f"""
            INSERT INTO measurement_evidence(measurement_id,run_id,dataset_id,source_record,note)
            VALUES ({measurement},{run},'parcels','{PARCEL}','Foreign-key demonstration only')
        """)
        require(sql_rows(dataset, f"""
            SELECT s.facility_id,p.TAXPIN,l.kind FROM layout l
            JOIN site s USING(site_id) JOIN site_parcel sp USING(site_id) JOIN parcel p ON p.fid=sp.parcel_fid
            WHERE s.site_id={site} ORDER BY l.kind
        """) == [(facility, PARCEL, "baseline"), (facility, PARCEL, "wider")],
                "Two layouts did not join to the same site, parcel and facility")
        require(sql_rows(dataset, f"""
            SELECT e.source_record,s.relative_path FROM measurement_evidence e
            JOIN run_source rs USING(run_id,dataset_id)
            JOIN source_dataset s USING(dataset_id)
            WHERE e.measurement_id={measurement}
        """) == [(PARCEL, "data/raw/parcels.geojson")], "Measurement provenance join failed")

        comparison = f"""
            SELECT separation_gain_m,added_land_ac,comparison_status FROM layout_comparison
            WHERE site_id={site} AND run_id={run}
        """
        require(sql_rows(dataset, comparison) == [(None, 0.0, "incomplete")],
                "Unknown separation was not distinguishable from zero added acres")
        sql_rows(dataset, f"""UPDATE measurement SET value=35,status='incomplete',
                             note='Test partial coverage' WHERE measurement_id={measurement+3}""")
        require(sql_rows(dataset, comparison) == [(None, 0.0, "incomplete")],
                "An incomplete estimate was used as a complete result")
        sql_rows(dataset, f"""UPDATE measurement SET status='measured',note='Test'
                             WHERE measurement_id={measurement+3}""")
        require(sql_rows(dataset, comparison) == [(15.0, 0.0, "complete")],
                "Complete test comparison did not calculate wider minus baseline")

        sql_rows(dataset, f"""INSERT INTO site_entrance(entrance_id,site_id,label,evidence)
            VALUES ({entrance},{site},'Fixture entrance','Test only; not a verified entrance')""")
        sql_rows(dataset, f"""INSERT INTO travel_time(run_id,entrance_id,GEOID,status,
            origin_connector_min,network_min,entrance_connector_min)
            VALUES ({run},{entrance},'{TEST_TRACT}','routed',1,27,2)""")
        require(sql_rows(dataset, f"""
            SELECT o.total_min, a.C24030_E006+a.C24030_E033 AS residents
            FROM origin_to_entrance o JOIN acs_construction a USING(GEOID)
            WHERE run_id={run} AND entrance_id={entrance}
        """) == [(30.0, 644)], "Connector + network minutes or tract-to-workforce join failed")

        checks = [
            ("orphan parcel", f"""INSERT INTO site_parcel(site_id,parcel_fid,role)
                VALUES ({site},{absent_parcel},'additional')""", "FOREIGN KEY"),
            ("duplicate county and parcel ID", f"""INSERT INTO parcel(county_fips,TAXPIN,dataset_id)
                VALUES ('19155','{PARCEL}','parcels')""", "UNIQUE"),
            ("duplicate baseline", f"INSERT INTO layout(site_id,kind) VALUES ({site},'baseline')", "UNIQUE"),
            ("facility change after pairing", f"UPDATE facility_spec SET capacity_mw=2 WHERE facility_id={facility}",
             "separate specification"),
            ("site metric assigned to layout", f"""INSERT INTO measurement(run_id,input_dataset_id,scope,layout_id,metric_id,status,value)
                VALUES ({run},'parcels','layout',{wider},'slope_pct','measured',0)""", "FOREIGN KEY"),
            ("value stored for unknown", f"UPDATE measurement SET status='unknown' WHERE measurement_id={measurement}",
             "CHECK"),
            ("ACS measurement without uncertainty", f"""INSERT INTO measurement(run_id,input_dataset_id,scope,site_id,metric_id,status,value)
                VALUES ({run},'parcels','site',{site},'workers_30min','measured',644)""", "CHECK"),
            ("evidence from unrelated source", f"""INSERT INTO measurement_evidence(measurement_id,run_id,dataset_id,source_record)
                VALUES ({measurement},{run},'wetlands','example')""", "FOREIGN KEY"),
            ("measurement without an input source", f"""INSERT INTO measurement(run_id,scope,site_id,metric_id,value,status)
                VALUES ({run},'site',{site},'wetland_ac',0,'measured')""", "CHECK"),
            ("unlinked source assigned to measurement", f"""UPDATE measurement SET input_dataset_id='wetlands'
                WHERE measurement_id={measurement+1}""", "FOREIGN KEY"),
            ("deletion of referenced run source", f"""DELETE FROM run_source WHERE run_id={run}
                AND dataset_id='parcels'""", "FOREIGN KEY"),
        ]
        for label, statement, reason in checks:
            expect_rejection(dataset, statement, reason)
        require(sql_rows(dataset, """SELECT added_footprint_ac,disturbed_ac,added_construction_jobs,suitability_score
                                      FROM no_development_reference""") == [(0.0, 0.0, 0, None)],
                "The no-development reference changed")
        print("Disposable test: two layouts joined to College Road and a shared facility. "
              "A synthetic 20-to-35 m change gives +15 m and 0 added acres. Unknown and "
              "incomplete values both leave the gain NULL. Record-level evidence resolves to the source file.")
        print("Disposable route test: 1 + 27 + 2 = 30 minutes joins to 644 estimated residents. "
              "These times are fixtures, not modeled trips. The no-development reference is unscored.")
        rejected = [label for label, _, _ in checks]
        print(f"Rejected {len(rejected)} invalid writes:", ", ".join(rejected))
        return rejected
    finally:
        dataset.RollbackTransaction()


def run_checks(database, project_root):
    require(database.is_file(), f"Database not found: {database}")
    before = digest(database)
    app = QgsApplication([], False)
    app.setPrefixPath("/usr", True)
    app.initQgis()
    db = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "SQLite integrity check failed")
        require(not db.execute("PRAGMA foreign_key_check").fetchall(), "An existing row has an orphan key")
        catalog = verify_sources(db, project_root)
        mills_parcel_count = catalog["parcels_mills"]["source_count"] + catalog["parcel_context_mills"]["source_count"]
        county_keys = [tuple(row) for row in db.execute("""
            SELECT county_fips, count(*), count(DISTINCT TAXPIN) FROM parcel GROUP BY county_fips
        """)]
        expected_county_keys = sorted([("19129", mills_parcel_count, mills_parcel_count), ("19155", 26150, 26150)])
        require(sorted(county_keys) == expected_county_keys, f"County-qualified parcel keys changed: {county_keys}")
        print(f"County-qualified parcel keys: 26150 unique in Pottawattamie (19155); {mills_parcel_count} unique in Mills (19129).")
        verify_acs(db, project_root / catalog["construction_workers"]["relative_path"])
        spatial_count, attribute_count = verify_qgis(database, db)
        college_road_check(database, project_root, catalog)
        mills_annexation_check(database, project_root, catalog)
        known_geometry_issues(database)
        with tempfile.TemporaryDirectory(prefix="cb-schema-check-") as temp:
            snapshot = Path(temp) / "test.gpkg"
            scratch = sqlite3.connect(snapshot)
            try:
                db.backup(scratch)
            finally:
                scratch.close()
            rejected = trial_records(snapshot)
        kept = {}
        for table in ("site", "layout", "measurement", "travel_time"):
            kept[table] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        print("Persistent analysis rows after tests:", json.dumps(kept))
    finally:
        db.close()
        app.exitQgis()
    require(digest(database) == before, "Database bytes changed during read-only verification")
    print(f"Database SHA-256 before and after: {before}")
    return {
        "database": database.name, "sha256": before, "passed": True,
        "sqlite_integrity_check": "ok", "foreign_key_violations": 0,
        "source_files_verified": len(catalog), "qgis_version": Qgis.QGIS_VERSION,
        "qgis_spatial_layers": spatial_count, "qgis_attribute_tables": attribute_count,
        "rejected_write_count": len(rejected), "rejected_writes": rejected,
        "persistent_analysis_rows": kept,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=ROOT, help="Council_Bluffs_SDSS directory")
    parser.add_argument("--database", type=Path, help="GeoPackage to verify (default: project/data/derived/siting_review.gpkg)")
    parser.add_argument("--json", action="store_true", help="Print a JSON verification record")
    args = parser.parse_args()
    project = args.project.resolve()
    database = (args.database or project / "data/derived/siting_review.gpkg").resolve()
    if args.json:
        output = io.StringIO()
        with redirect_stdout(output):
            report = run_checks(database, project)
        report["checks"] = output.getvalue().splitlines()
        print(json.dumps(report, indent=2))
    else:
        run_checks(database, project)


if __name__ == "__main__":
    main()
