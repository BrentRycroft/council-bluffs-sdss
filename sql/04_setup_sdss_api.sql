-- Step 4A: Enterprise SDSS Schema, Materialized Views, MCDA Function & BBox-Pruned Routing API
-- Target DB: cb_sdss (PostgreSQL 16.14 + PostGIS 3.5.3 + pgRouting 3.8.0)
-- Executes as schema owner `user`; grants strictly least-privilege read/execute to `sdss_reader`.

CREATE SCHEMA IF NOT EXISTS sdss_api;

-- Drop dependent objects cleanly for reproducible reruns
DROP FUNCTION IF EXISTS sdss_api.fn_score_cb_mcda(DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, TEXT);
DROP FUNCTION IF EXISTS sdss_api.fn_route_cb_corridor(DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, BOOLEAN);
DROP VIEW IF EXISTS sdss_api.v_context_layers_wgs84;
DROP VIEW IF EXISTS sdss_api.v_layout_features_wgs84;
DROP MATERIALIZED VIEW IF EXISTS sdss_api.mv_site_mcda_base;
DROP VIEW IF EXISTS sdss_api.v_candidate_evaluations;
DROP TABLE IF EXISTS sdss_api.stakeholder_profiles CASCADE;
DROP TABLE IF EXISTS sdss_api.unit_metrics CASCADE;
DROP TABLE IF EXISTS sdss_api.feasibility_constraints CASCADE;
DROP TABLE IF EXISTS sdss_api.spatial_units CASCADE;

-- =============================================================================
-- Entity 1: sdss_api.spatial_units (10 Shortlisted Council Bluffs Candidate Sites)
-- =============================================================================
CREATE TABLE sdss_api.spatial_units (
    unit_id TEXT PRIMARY KEY,
    site_id INTEGER UNIQUE NOT NULL,
    unit_name TEXT NOT NULL,
    county_fips TEXT NOT NULL,
    county_name TEXT NOT NULL,
    taxpin TEXT NOT NULL,
    zoning_code TEXT NOT NULL,
    propclass TEXT NOT NULL,
    parcel_acres DOUBLE PRECISION NOT NULL,
    zoned_acres DOUBLE PRECISION NOT NULL,
    net_acres DOUBLE PRECISION NOT NULL,
    geom geometry(MultiPolygon, 26915) NOT NULL,
    CONSTRAINT chk_unit_geom_valid CHECK (ST_IsValid(geom) AND NOT ST_IsEmpty(geom))
);

INSERT INTO sdss_api.spatial_units
    (unit_id, site_id, unit_name, county_fips, county_name, taxpin, zoning_code, propclass,
     parcel_acres, zoned_acres, net_acres, geom)
SELECT
    split_part(s.name, ' - ', 1) AS unit_id,
    s.fid AS site_id,
    s.name AS unit_name,
    p.county_fips,
    CASE WHEN p.county_fips = '19129' THEN 'Mills' ELSE 'Pottawattamie' END AS county_name,
    p.taxpin,
    COALESCE(NULLIF(p.primarycbzoning, ''), qp.zoning, 'P-I/I-2') AS zoning_code,
    COALESCE(p.propclass, 'UNK') AS propclass,
    ROUND((ST_Area(s.geom) / 4046.8564224)::numeric, 2)::double precision AS parcel_acres,
    ROUND(COALESCE(qp.zoned_contig_ac, ST_Area(s.geom) / 4046.8564224)::numeric, 2)::double precision AS zoned_acres,
    ROUND(COALESCE(m_net.value, 0.0)::numeric, 2)::double precision AS net_acres,
    ST_Multi(ST_MakeValid(s.geom)) AS geom
FROM raw_cb.site s
JOIN raw_cb.site_parcel sp ON sp.site_id = s.fid AND sp.role = 'original'
JOIN raw_cb.parcel p ON p.fid = sp.parcel_fid
LEFT JOIN raw_cb.qualifying_parcels qp
       ON qp.county_fips = p.county_fips AND qp.taxpin = p.taxpin
LEFT JOIN raw_cb.measurement m_net
       ON m_net.site_id = s.fid AND m_net.scope = 'site'
      AND m_net.metric_id = 'usable_ac' AND m_net.detail = '' AND m_net.run_id = 1
ORDER BY s.fid;

CREATE INDEX idx_spatial_units_geom ON sdss_api.spatial_units USING GIST (geom);

-- =============================================================================
-- Entity 2: sdss_api.feasibility_constraints (Boolean Screening & Open Utility Flags)
-- =============================================================================
CREATE TABLE sdss_api.feasibility_constraints (
    unit_id TEXT PRIMARY KEY REFERENCES sdss_api.spatial_units(unit_id) ON DELETE CASCADE,
    zoning_pass BOOLEAN NOT NULL,
    min_area_pass BOOLEAN NOT NULL,
    layout_fit_pass BOOLEAN NOT NULL,
    utility_power_status TEXT NOT NULL DEFAULT 'Unconfirmed',
    utility_water_status TEXT NOT NULL DEFAULT 'Unconfirmed',
    utility_sewer_status TEXT NOT NULL DEFAULT 'Unconfirmed',
    screening_note TEXT
);

INSERT INTO sdss_api.feasibility_constraints
    (unit_id, zoning_pass, min_area_pass, layout_fit_pass,
     utility_power_status, utility_water_status, utility_sewer_status, screening_note)
SELECT
    u.unit_id,
    TRUE AS zoning_pass,
    (u.net_acres >= 15.0) AS min_area_pass,
    EXISTS (
        SELECT 1 FROM raw_cb.layout l WHERE l.site_id = u.site_id AND l.kind = 'baseline'
    ) AND EXISTS (
        SELECT 1 FROM raw_cb.layout l WHERE l.site_id = u.site_id AND l.kind = 'wider'
    ) AS layout_fit_pass,
    'Unconfirmed',
    'Unconfirmed',
    'Unconfirmed',
    s.screening_note
FROM sdss_api.spatial_units u
JOIN raw_cb.site s ON s.fid = u.site_id;

-- =============================================================================
-- Entity 3: sdss_api.unit_metrics (Raw Physical/Social Metrics + 0-1 MCDA Factors)
-- =============================================================================
CREATE TABLE sdss_api.unit_metrics (
    unit_id TEXT PRIMARY KEY REFERENCES sdss_api.spatial_units(unit_id) ON DELETE CASCADE,
    slope_mean_pct DOUBLE PRECISION NOT NULL,
    slope_30m_pct DOUBLE PRECISION NOT NULL,
    sfha_ac DOUBLE PRECISION NOT NULL,
    flood_gap_ac DOUBLE PRECISION NOT NULL,
    wet_ac DOUBLE PRECISION NOT NULL,
    pad_ac DOUBLE PRECISION NOT NULL,
    res500 INTEGER NOT NULL,
    res1000 INTEGER NOT NULL,
    street_dist_m DOUBLE PRECISION NOT NULL,
    tx_dist_m DOUBLE PRECISION NOT NULL,
    tx_volt_kv TEXT,
    tx_status TEXT,
    baseline_sep_m DOUBLE PRECISION NOT NULL,
    wider_sep_m DOUBLE PRECISION NOT NULL,
    sep_gain_m DOUBLE PRECISION,
    baseline_land_ac DOUBLE PRECISION NOT NULL,
    wider_land_ac DOUBLE PRECISION NOT NULL,
    added_land_ac DOUBLE PRECISION NOT NULL,
    sep_complete BOOLEAN NOT NULL,
    workers_30min INTEGER NOT NULL,
    moe90_30min DOUBLE PRECISION NOT NULL,
    tracts_30min INTEGER NOT NULL,
    ne_tracts_30min INTEGER NOT NULL,
    workers_slow INTEGER NOT NULL,
    workers_fast INTEGER NOT NULL,
    entrance_lon DOUBLE PRECISION NOT NULL,
    entrance_lat DOUBLE PRECISION NOT NULL,
    -- Normalized 0-1 suitability factors (rounded to 6 decimals for exact SQL/JS parity)
    f_separation DOUBLE PRECISION NOT NULL CHECK (f_separation BETWEEN 0.0 AND 1.0),
    f_land_eff DOUBLE PRECISION NOT NULL CHECK (f_land_eff BETWEEN 0.0 AND 1.0),
    f_env_hazard DOUBLE PRECISION NOT NULL CHECK (f_env_hazard BETWEEN 0.0 AND 1.0),
    f_infra_prox DOUBLE PRECISION NOT NULL CHECK (f_infra_prox BETWEEN 0.0 AND 1.0),
    f_workforce DOUBLE PRECISION NOT NULL CHECK (f_workforce BETWEEN 0.0 AND 1.0)
);

WITH m_site AS (
    SELECT
        site_id,
        MAX(value) FILTER (WHERE metric_id = 'flood_ac' AND detail = '' AND run_id = 1) AS sfha_ac,
        MAX(value) FILTER (WHERE metric_id = 'flood_unknown_ac' AND detail = '' AND run_id = 1) AS flood_gap_ac,
        MAX(value) FILTER (WHERE metric_id = 'wetland_ac' AND detail = '' AND run_id = 1) AS wet_ac,
        MAX(value) FILTER (WHERE metric_id = 'protected_ac' AND detail = '' AND run_id = 1) AS pad_ac,
        MAX(value) FILTER (WHERE metric_id = 'residential_count' AND detail = '500m' AND run_id = 1) AS res500,
        MAX(value) FILTER (WHERE metric_id = 'residential_count' AND detail = '1000m' AND run_id = 1) AS res1000,
        MAX(value) FILTER (WHERE metric_id = 'street_distance_m' AND detail = '' AND run_id = 1) AS street_dist_m,
        MAX(value) FILTER (WHERE metric_id = 'transmission_distance_m' AND detail = '' AND run_id = 1) AS tx_dist_m,
        MAX(note)  FILTER (WHERE metric_id = 'transmission_distance_m' AND detail = '' AND run_id = 1) AS tx_note,
        MAX(value) FILTER (WHERE metric_id = 'slope_pct' AND detail = '' AND run_id = 2) AS slope_mean_pct,
        MAX(value) FILTER (WHERE metric_id = 'slope_pct' AND detail = 'mean_30m_sensitivity' AND run_id = 2) AS slope_30m_pct,
        MAX(value) FILTER (WHERE metric_id = 'workers_30min' AND detail = '' AND run_id = 3) AS workers_30min,
        MAX(moe90) FILTER (WHERE metric_id = 'workers_30min' AND detail = '' AND run_id = 3) AS moe90_30min,
        MAX(value) FILTER (WHERE metric_id = 'workers_30min' AND detail = 'sensitivity_minus15pct' AND run_id = 3) AS workers_slow,
        MAX(value) FILTER (WHERE metric_id = 'workers_30min' AND detail = 'sensitivity_plus15pct' AND run_id = 3) AS workers_fast
    FROM raw_cb.measurement
    WHERE scope = 'site'
    GROUP BY site_id
),
m_lay AS (
    SELECT
        l.site_id,
        MAX(m.value) FILTER (WHERE l.kind = 'baseline' AND m.metric_id = 'residential_separation_m') AS baseline_sep_m,
        MAX(m.value) FILTER (WHERE l.kind = 'wider'    AND m.metric_id = 'residential_separation_m') AS wider_sep_m,
        MAX(m.value) FILTER (WHERE l.kind = 'baseline' AND m.metric_id = 'land_required_ac') AS baseline_land_ac,
        MAX(m.value) FILTER (WHERE l.kind = 'wider'    AND m.metric_id = 'land_required_ac') AS wider_land_ac,
        BOOL_AND(m.status = 'measured') FILTER (WHERE m.metric_id = 'residential_separation_m') AS sep_complete
    FROM raw_cb.layout l
    JOIN raw_cb.measurement m
      ON m.layout_id = l.fid AND m.scope = 'layout' AND m.detail = '' AND m.run_id = 1
    GROUP BY l.site_id
),
ent AS (
    SELECT
        site_id,
        ROUND(ST_X(ST_Transform(geom, 4326))::numeric, 5)::double precision AS entrance_lon,
        ROUND(ST_Y(ST_Transform(geom, 4326))::numeric, 5)::double precision AS entrance_lat
    FROM raw_cb.site_entrance
),
raw_assembled AS (
    SELECT
        u.unit_id,
        u.parcel_acres,
        u.net_acres,
        ROUND(COALESCE(ms.slope_mean_pct, 0)::numeric, 2)::double precision AS slope_mean_pct,
        ROUND(COALESCE(ms.slope_30m_pct, 0)::numeric, 2)::double precision AS slope_30m_pct,
        ROUND(COALESCE(ms.sfha_ac, 0)::numeric, 2)::double precision AS sfha_ac,
        ROUND(COALESCE(ms.flood_gap_ac, 0)::numeric, 2)::double precision AS flood_gap_ac,
        ROUND(COALESCE(ms.wet_ac, 0)::numeric, 2)::double precision AS wet_ac,
        ROUND(COALESCE(ms.pad_ac, 0)::numeric, 2)::double precision AS pad_ac,
        COALESCE(ms.res500, 0)::integer AS res500,
        COALESCE(ms.res1000, 0)::integer AS res1000,
        ROUND(COALESCE(ms.street_dist_m, 0)::numeric, 1)::double precision AS street_dist_m,
        ROUND(COALESCE(ms.tx_dist_m, 0)::numeric, 1)::double precision AS tx_dist_m,
        NULLIF(substring(ms.tx_note FROM '\(([0-9\.]+|unknown) kV'), 'unknown') AS tx_volt_kv,
        substring(ms.tx_note FROM 'status=([^\)]+)\)') AS tx_status,
        ROUND(ml.baseline_sep_m::numeric, 1)::double precision AS baseline_sep_m,
        ROUND(ml.wider_sep_m::numeric, 1)::double precision AS wider_sep_m,
        CASE WHEN ml.sep_complete THEN ROUND((ml.wider_sep_m - ml.baseline_sep_m)::numeric, 1)::double precision ELSE NULL END AS sep_gain_m,
        ROUND(ml.baseline_land_ac::numeric, 2)::double precision AS baseline_land_ac,
        ROUND(ml.wider_land_ac::numeric, 2)::double precision AS wider_land_ac,
        ROUND((ml.wider_land_ac - ml.baseline_land_ac)::numeric, 2)::double precision AS added_land_ac,
        ml.sep_complete,
        COALESCE(iso.workers_30min, ms.workers_30min::integer) AS workers_30min,
        ROUND(COALESCE(iso.moe90_30min, ms.moe90_30min)::numeric, 0)::double precision AS moe90_30min,
        iso.reachable_tracts_30min AS tracts_30min,
        iso.ne_tracts_30min,
        COALESCE(ms.workers_slow, 0)::integer AS workers_slow,
        COALESCE(ms.workers_fast, 0)::integer AS workers_fast,
        ent.entrance_lon,
        ent.entrance_lat
    FROM sdss_api.spatial_units u
    JOIN m_site ms ON ms.site_id = u.site_id
    JOIN m_lay ml ON ml.site_id = u.site_id
    JOIN ent ON ent.site_id = u.site_id
    JOIN sdss_api.site_isochrones_30min iso ON iso.site_code = u.unit_id
)
INSERT INTO sdss_api.unit_metrics
    (unit_id, slope_mean_pct, slope_30m_pct, sfha_ac, flood_gap_ac, wet_ac, pad_ac,
     res500, res1000, street_dist_m, tx_dist_m, tx_volt_kv, tx_status,
     baseline_sep_m, wider_sep_m, sep_gain_m, baseline_land_ac, wider_land_ac, added_land_ac,
     sep_complete, workers_30min, moe90_30min, tracts_30min, ne_tracts_30min,
     workers_slow, workers_fast, entrance_lon, entrance_lat,
     f_separation, f_land_eff, f_env_hazard, f_infra_prox, f_workforce)
SELECT
    unit_id, slope_mean_pct, slope_30m_pct, sfha_ac, flood_gap_ac, wet_ac, pad_ac,
    res500, res1000, street_dist_m, tx_dist_m, tx_volt_kv, tx_status,
    baseline_sep_m, wider_sep_m, sep_gain_m, baseline_land_ac, wider_land_ac, added_land_ac,
    sep_complete, workers_30min, moe90_30min, tracts_30min, ne_tracts_30min,
    workers_slow, workers_fast, entrance_lon, entrance_lat,
    -- f_separation: 70% wider separation (capped at 500 m verified fringe) + 30% low residential count (500 m)
    ROUND((LEAST(1.0, GREATEST(0.05,
        0.70 * LEAST(wider_sep_m, 500.0) / 500.0 +
        0.30 * (1.0 - LEAST(res500::double precision, 100.0) / 100.0)
    )))::numeric, 6)::double precision AS f_separation,
    -- f_land_eff: 65% low added land burden + 35% contiguous net acreage capacity
    ROUND((LEAST(1.0, GREATEST(0.05,
        0.65 * GREATEST(0.0, 1.0 - (added_land_ac / 20.0)) +
        0.35 * LEAST(1.0, GREATEST(0.0, (net_acres - 15.0) / 45.0))
    )))::numeric, 6)::double precision AS f_land_eff,
    -- f_env_hazard: 55% gentle 10 m GRASS slope + 45% low SFHA/NWI/PAD-US/unknown flood share
    ROUND((LEAST(1.0, GREATEST(0.05,
        0.55 * GREATEST(0.0, 1.0 - (slope_mean_pct / 8.0)) +
        0.45 * GREATEST(0.0, 1.0 - ((sfha_ac + wet_ac + pad_ac + flood_gap_ac) / GREATEST(parcel_acres, 0.1)) / 0.25)
    )))::numeric, 6)::double precision AS f_env_hazard,
    -- f_infra_prox: 75% straight-line transmission proximity + 25% mapped street proximity
    ROUND((LEAST(1.0, GREATEST(0.05,
        0.75 * GREATEST(0.0, 1.0 - (tx_dist_m / 3500.0)) +
        0.25 * GREATEST(0.0, 1.0 - (street_dist_m / 250.0))
    )))::numeric, 6)::double precision AS f_infra_prox,
    -- f_workforce: linear benchmark [33000, 36000] clamped [0.05, 1.0] (10-site range 33,408-35,841)
    ROUND((LEAST(1.0, GREATEST(0.05,
        (workers_30min::double precision - 33000.0) / 3000.0
    )))::numeric, 6)::double precision AS f_workforce
FROM raw_assembled;

-- =============================================================================
-- Entity 4: sdss_api.stakeholder_profiles (Balanced + 6 Proposal Profiles + Fuzzy-AND)
-- =============================================================================
CREATE TABLE sdss_api.stakeholder_profiles (
    profile_id TEXT PRIMARY KEY,
    profile_name TEXT NOT NULL,
    method TEXT NOT NULL CHECK (method IN ('wlc', 'fuzzy_and', 'fuzzy_gamma')),
    w_separation DOUBLE PRECISION NOT NULL,
    w_land_eff DOUBLE PRECISION NOT NULL,
    w_env_hazard DOUBLE PRECISION NOT NULL,
    w_infra_prox DOUBLE PRECISION NOT NULL,
    w_workforce DOUBLE PRECISION NOT NULL,
    rationale TEXT NOT NULL
);

INSERT INTO sdss_api.stakeholder_profiles VALUES
    ('balanced',    'Balanced',           'wlc',       0.25, 0.15, 0.20, 0.20, 0.20, 'Equal-priority reference across residential, land, environment, infrastructure, and labor.'),
    ('developers',  'Developers',         'wlc',       0.05, 0.30, 0.10, 0.35, 0.20, 'Emphasizes transmission/street proximity, low added land burden, and labor reach.'),
    ('residents',   'Residents',          'wlc',       0.55, 0.05, 0.20, 0.10, 0.10, 'Prioritizes wider residential buffer separation and environmental protection.'),
    ('ej',          'EJ Advocates',       'wlc',       0.45, 0.05, 0.35, 0.05, 0.10, 'Focuses heavily on separation from homes plus flood, wetland, and slope avoidance.'),
    ('utilities',   'Utilities',          'wlc',       0.05, 0.10, 0.25, 0.50, 0.10, 'Targets proximity to mapped transmission corridors with low terrain/hazard friction.'),
    ('local_gov',   'Local Gov.',         'wlc',       0.20, 0.20, 0.25, 0.15, 0.20, 'Balances tax-base site efficiency, environmental protection, separation, and jobs.'),
    ('workers',     'Workers & Unions',   'wlc',       0.10, 0.10, 0.10, 0.15, 0.55, 'Weights 30-minute inbound Iowa and Nebraska construction worker accessibility.'),
    ('fuzzy_floor', 'Strict Floor (AND)', 'fuzzy_and', 0.20, 0.20, 0.20, 0.20, 0.20, 'Non-compensatory minimum across all five criteria so no severe weakness hides.');

-- =============================================================================
-- Entity 5: Evaluation View + Materialized Base View (GiST & Unique Indexes)
-- =============================================================================
CREATE VIEW sdss_api.v_candidate_evaluations AS
SELECT
    u.unit_id,
    u.site_id,
    u.unit_name,
    u.county_name,
    u.county_fips,
    u.taxpin,
    u.zoning_code,
    u.propclass,
    u.parcel_acres,
    u.zoned_acres,
    u.net_acres,
    c.zoning_pass,
    c.min_area_pass,
    c.layout_fit_pass,
    c.utility_power_status AS utility_power,
    c.utility_water_status AS utility_water,
    c.utility_sewer_status AS utility_sewer,
    m.slope_mean_pct,
    m.slope_30m_pct,
    m.sfha_ac,
    m.flood_gap_ac,
    m.wet_ac,
    m.pad_ac,
    m.res500,
    m.res1000,
    m.street_dist_m,
    m.tx_dist_m,
    m.tx_volt_kv,
    m.tx_status,
    m.baseline_sep_m,
    m.wider_sep_m,
    m.sep_gain_m,
    m.baseline_land_ac,
    m.wider_land_ac,
    m.added_land_ac,
    m.sep_complete,
    m.workers_30min,
    m.moe90_30min,
    m.tracts_30min,
    m.ne_tracts_30min,
    m.workers_slow,
    m.workers_fast,
    m.f_separation,
    m.f_land_eff,
    m.f_env_hazard,
    m.f_infra_prox,
    m.f_workforce,
    m.entrance_lon,
    m.entrance_lat,
    ST_Multi(ST_Transform(ST_SimplifyPreserveTopology(u.geom, 2.0), 4326)) AS geom_wgs84
FROM sdss_api.spatial_units u
JOIN sdss_api.feasibility_constraints c USING (unit_id)
JOIN sdss_api.unit_metrics m USING (unit_id);

CREATE MATERIALIZED VIEW sdss_api.mv_site_mcda_base AS
SELECT * FROM sdss_api.v_candidate_evaluations;

CREATE UNIQUE INDEX idx_mv_site_mcda_uid ON sdss_api.mv_site_mcda_base (unit_id);
CREATE INDEX idx_mv_site_mcda_geom ON sdss_api.mv_site_mcda_base USING GIST (geom_wgs84);

-- =============================================================================
-- Supporting GeoJSON Views for Leaflet & Static Export
-- =============================================================================
CREATE VIEW sdss_api.v_layout_features_wgs84 AS
SELECT
    u.unit_id,
    l.kind AS feature_kind,
    CASE WHEN l.kind = 'baseline' THEN 'Baseline 10.0 ac' ELSE 'Wider 10.0 ac' END AS label,
    ROUND(m_sep.value::numeric, 1)::double precision AS sep_m,
    ROUND(m_lnd.value::numeric, 2)::double precision AS land_ac,
    l.plan_reference AS detail,
    ST_Transform(l.geom, 4326) AS geom_wgs84
FROM raw_cb.layout l
JOIN sdss_api.spatial_units u ON u.site_id = l.site_id
LEFT JOIN raw_cb.measurement m_sep
       ON m_sep.layout_id = l.fid AND m_sep.metric_id = 'residential_separation_m' AND m_sep.detail = '' AND m_sep.run_id = 1
LEFT JOIN raw_cb.measurement m_lnd
       ON m_lnd.layout_id = l.fid AND m_lnd.metric_id = 'land_required_ac' AND m_lnd.detail = '' AND m_lnd.run_id = 1
UNION ALL
SELECT
    ap.site_code AS unit_id,
    'adjoining_parcel' AS feature_kind,
    'Adjoining Parcel (+' || ROUND(ap.acres::numeric, 2)::text || ' ac)' AS label,
    NULL::double precision AS sep_m,
    ROUND(ap.acres::numeric, 2)::double precision AS land_ac,
    'PIN ' || ap.taxpin || ' (FIPS ' || ap.county_fips || ')' AS detail,
    ST_Transform(ap.geom, 4326) AS geom_wgs84
FROM raw_cb.adjoining_parcels ap
UNION ALL
SELECT
    sl.site_code AS unit_id,
    CASE WHEN sl.kind = 'baseline' THEN 'sep_line_baseline' ELSE 'sep_line_wider' END AS feature_kind,
    CASE WHEN sl.kind = 'baseline' THEN 'Baseline Sep. (' || ROUND(sl.sep_m::numeric, 1)::text || ' m)'
         ELSE 'Wider Sep. (' || ROUND(sl.sep_m::numeric, 1)::text || ' m)' END AS label,
    ROUND(sl.sep_m::numeric, 1)::double precision AS sep_m,
    NULL::double precision AS land_ac,
    'Nearest residential parcel PIN ' || sl.res_taxpin AS detail,
    ST_Transform(sl.geom, 4326) AS geom_wgs84
FROM raw_cb.layout_sep_lines sl;

CREATE VIEW sdss_api.v_context_layers_wgs84 AS
SELECT
    'city_boundary' AS layer_name,
    'Council Bluffs City Limit (Iowa DOT)' AS label,
    'Includes Pottawattamie (19155) and Mills (19129) annexation.' AS note,
    ST_Transform(ST_SimplifyPreserveTopology(geom, 5.0), 4326) AS geom_wgs84
FROM raw_cb.city_boundary
UNION ALL
SELECT
    'mills_county' AS layer_name,
    'Mills County (19129)' AS label,
    'Southern annexed corridor (360.45 ac city overlap).' AS note,
    ST_Transform(ST_SimplifyPreserveTopology(geom, 15.0), 4326) AS geom_wgs84
FROM raw_cb.county_boundary
WHERE dataset_id = 'mills_county'
UNION ALL
SELECT
    'mills_a2_context' AS layer_name,
    'Mills A-2 Context (PIN ' || taxpin || ', ' || ROUND(acres::numeric, 1)::text || ' ac)' AS label,
    'Zone ' || COALESCE(primarycbzoning, 'A-2') || ' (Ordinance 6659); rezoning required beyond strict P-I/I-2 screening.' AS note,
    ST_Transform(geom, 4326) AS geom_wgs84
FROM raw_cb.mills_a2_context
UNION ALL
SELECT
    'qualifying_parcels' AS layer_name,
    'Qualifying ' || zoning || ' (' || ROUND(net_contig_ac::numeric, 1)::text || ' ac net)' AS label,
    'PIN ' || taxpin || ' (FIPS ' || county_fips || '); >=15 ac contiguous P-I/I-2.' AS note,
    ST_Transform(ST_SimplifyPreserveTopology(geom, 3.0), 4326) AS geom_wgs84
FROM raw_cb.qualifying_parcels;

-- =============================================================================
-- Parametric MCDA Function (WLC / Fuzzy-AND / Fuzzy-GAMMA gamma=0.7)
-- Uses ROUND(f_*::numeric, 6) inside calculation so PostGIS matches static JS to 0.0000!
-- =============================================================================
CREATE OR REPLACE FUNCTION sdss_api.fn_score_cb_mcda(
    w_sep DOUBLE PRECISION DEFAULT 0.25,
    w_land DOUBLE PRECISION DEFAULT 0.15,
    w_env DOUBLE PRECISION DEFAULT 0.20,
    w_infra DOUBLE PRECISION DEFAULT 0.20,
    w_work DOUBLE PRECISION DEFAULT 0.20,
    min_score DOUBLE PRECISION DEFAULT 0.00,
    method TEXT DEFAULT 'wlc'
)
RETURNS TABLE (
    unit_id TEXT,
    unit_name TEXT,
    county_name TEXT,
    county_fips TEXT,
    taxpin TEXT,
    zoning_code TEXT,
    propclass TEXT,
    parcel_acres DOUBLE PRECISION,
    zoned_acres DOUBLE PRECISION,
    net_acres DOUBLE PRECISION,
    slope_mean_pct DOUBLE PRECISION,
    slope_30m_pct DOUBLE PRECISION,
    sfha_ac DOUBLE PRECISION,
    flood_gap_ac DOUBLE PRECISION,
    wet_ac DOUBLE PRECISION,
    pad_ac DOUBLE PRECISION,
    res500 INTEGER,
    res1000 INTEGER,
    street_dist_m DOUBLE PRECISION,
    tx_dist_m DOUBLE PRECISION,
    tx_volt_kv TEXT,
    tx_status TEXT,
    baseline_sep_m DOUBLE PRECISION,
    wider_sep_m DOUBLE PRECISION,
    sep_gain_m DOUBLE PRECISION,
    baseline_land_ac DOUBLE PRECISION,
    wider_land_ac DOUBLE PRECISION,
    added_land_ac DOUBLE PRECISION,
    sep_complete BOOLEAN,
    workers_30min INTEGER,
    moe90_30min DOUBLE PRECISION,
    tracts_30min INTEGER,
    ne_tracts_30min INTEGER,
    workers_slow INTEGER,
    workers_fast INTEGER,
    utility_power TEXT,
    utility_water TEXT,
    utility_sewer TEXT,
    f_separation DOUBLE PRECISION,
    f_land_eff DOUBLE PRECISION,
    f_env_hazard DOUBLE PRECISION,
    f_infra_prox DOUBLE PRECISION,
    f_workforce DOUBLE PRECISION,
    sdss_score DOUBLE PRECISION,
    overall_rank INTEGER,
    county_rank INTEGER,
    entrance_lon DOUBLE PRECISION,
    entrance_lat DOUBLE PRECISION,
    geom_wgs84 geometry
)
LANGUAGE sql STABLE AS $$
WITH scored AS (
    SELECT
        b.*,
        ROUND((
            CASE LOWER(COALESCE(method, 'wlc'))
                WHEN 'fuzzy_and' THEN LEAST(
                    ROUND(b.f_separation::numeric, 6)::double precision,
                    ROUND(b.f_land_eff::numeric, 6)::double precision,
                    ROUND(b.f_env_hazard::numeric, 6)::double precision,
                    ROUND(b.f_infra_prox::numeric, 6)::double precision,
                    ROUND(b.f_workforce::numeric, 6)::double precision
                )
                WHEN 'fuzzy_gamma' THEN
                    POWER(
                        1.0 - (
                            (1.0 - ROUND(b.f_separation::numeric, 6)::double precision) *
                            (1.0 - ROUND(b.f_land_eff::numeric, 6)::double precision) *
                            (1.0 - ROUND(b.f_env_hazard::numeric, 6)::double precision) *
                            (1.0 - ROUND(b.f_infra_prox::numeric, 6)::double precision) *
                            (1.0 - ROUND(b.f_workforce::numeric, 6)::double precision)
                        ),
                        0.7
                    ) * POWER(
                        ROUND(b.f_separation::numeric, 6)::double precision *
                        ROUND(b.f_land_eff::numeric, 6)::double precision *
                        ROUND(b.f_env_hazard::numeric, 6)::double precision *
                        ROUND(b.f_infra_prox::numeric, 6)::double precision *
                        ROUND(b.f_workforce::numeric, 6)::double precision,
                        0.3
                    )
                ELSE
                    ROUND(b.f_separation::numeric, 6)::double precision * w_sep +
                    ROUND(b.f_land_eff::numeric, 6)::double precision * w_land +
                    ROUND(b.f_env_hazard::numeric, 6)::double precision * w_env +
                    ROUND(b.f_infra_prox::numeric, 6)::double precision * w_infra +
                    ROUND(b.f_workforce::numeric, 6)::double precision * w_work
            END
        )::numeric, 4)::double precision AS calc_score
    FROM sdss_api.mv_site_mcda_base b
),
ranked AS (
    SELECT
        s.*,
        RANK() OVER (ORDER BY s.calc_score DESC)::integer AS o_rank,
        RANK() OVER (PARTITION BY s.county_name ORDER BY s.calc_score DESC)::integer AS c_rank
    FROM scored s
)
SELECT
    unit_id, unit_name, county_name, county_fips, taxpin, zoning_code, propclass,
    parcel_acres, zoned_acres, net_acres, slope_mean_pct, slope_30m_pct,
    sfha_ac, flood_gap_ac, wet_ac, pad_ac, res500, res1000,
    street_dist_m, tx_dist_m, tx_volt_kv, tx_status,
    baseline_sep_m, wider_sep_m, sep_gain_m, baseline_land_ac, wider_land_ac, added_land_ac,
    sep_complete, workers_30min, moe90_30min, tracts_30min, ne_tracts_30min,
    workers_slow, workers_fast, utility_power, utility_water, utility_sewer,
    ROUND(f_separation::numeric, 6)::double precision,
    ROUND(f_land_eff::numeric, 6)::double precision,
    ROUND(f_env_hazard::numeric, 6)::double precision,
    ROUND(f_infra_prox::numeric, 6)::double precision,
    ROUND(f_workforce::numeric, 6)::double precision,
    calc_score AS sdss_score,
    o_rank AS overall_rank,
    c_rank AS county_rank,
    entrance_lon, entrance_lat, geom_wgs84
FROM ranked
WHERE calc_score >= min_score
ORDER BY o_rank ASC, unit_id ASC;
$$;

-- =============================================================================
-- BBox-Pruned Fast Corridor Router (< 500 ms) with I-480 Bridge Closure Scenario
-- Excludes only the I-480 Missouri River crossing span when close_bridge = TRUE.
-- =============================================================================
CREATE OR REPLACE FUNCTION sdss_api.fn_route_cb_corridor(
    lon1 DOUBLE PRECISION,
    lat1 DOUBLE PRECISION,
    lon2 DOUBLE PRECISION,
    lat2 DOUBLE PRECISION,
    close_bridge BOOLEAN DEFAULT FALSE
)
RETURNS TABLE (
    seq INTEGER,
    street_name TEXT,
    seg_sec DOUBLE PRECISION,
    total_sec DOUBLE PRECISION,
    geom geometry
)
LANGUAGE plpgsql STABLE AS $$
DECLARE
    v_start BIGINT;
    v_end BIGINT;
    v_xmin DOUBLE PRECISION;
    v_ymin DOUBLE PRECISION;
    v_xmax DOUBLE PRECISION;
    v_ymax DOUBLE PRECISION;
    v_edges TEXT;
BEGIN
    SELECT id INTO v_start
    FROM routing.ways_vertices_pgr
    ORDER BY the_geom <-> ST_SetSRID(ST_MakePoint(lon1, lat1), 4326)
    LIMIT 1;

    SELECT id INTO v_end
    FROM routing.ways_vertices_pgr
    ORDER BY the_geom <-> ST_SetSRID(ST_MakePoint(lon2, lat2), 4326)
    LIMIT 1;

    -- Tight corridor box spanning both endpoints plus I-480 / I-80 river crossings
    v_xmin := LEAST(lon1, lon2, -95.948) - 0.02;
    v_xmax := GREATEST(lon1, lon2, -95.80) + 0.02;
    v_ymin := LEAST(lat1, lat2, 41.20) - 0.02;
    v_ymax := GREATEST(lat1, lat2, 41.268) + 0.02;

    v_edges := format(
        'SELECT gid AS id, source, target, cost_s AS cost, reverse_cost_s AS reverse_cost '
        'FROM routing.ways '
        'WHERE (cost_s >= 0 OR reverse_cost_s >= 0) '
        'AND the_geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)%s',
        v_xmin, v_ymin, v_xmax, v_ymax,
        CASE WHEN close_bridge
             THEN ' AND NOT (the_geom && ST_MakeEnvelope(-95.922, 41.258, -95.915, 41.263, 4326))'
             ELSE '' END
    );

    RETURN QUERY
    SELECT
        r.seq::integer,
        COALESCE(NULLIF(w.name, ''), 'Unnamed Road/Ramp')::text AS street_name,
        ROUND(r.cost::numeric, 2)::double precision AS seg_sec,
        ROUND(r.agg_cost::numeric, 2)::double precision AS total_sec,
        w.the_geom AS geom
    FROM pgr_dijkstra(v_edges, v_start, v_end, directed := true) r
    JOIN routing.ways w ON w.gid = r.edge
    WHERE r.edge > 0
    ORDER BY r.seq;
END;
$$;

-- =============================================================================
-- Least-Privilege Read/Execute Grants for sdss_reader
-- =============================================================================
GRANT USAGE ON SCHEMA sdss_api TO sdss_reader;
GRANT USAGE ON SCHEMA routing TO sdss_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA sdss_api TO sdss_reader;
GRANT SELECT ON sdss_api.mv_site_mcda_base TO sdss_reader;
GRANT EXECUTE ON FUNCTION sdss_api.fn_score_cb_mcda(DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, TEXT) TO sdss_reader;
GRANT EXECUTE ON FUNCTION sdss_api.fn_route_cb_corridor(DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, DOUBLE PRECISION, BOOLEAN) TO sdss_reader;
