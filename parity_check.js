// Automated 4-decimal parity check: PostGIS Flask API vs. client-side JS static MCDA engine
const fs = require("fs");
const path = require("path");

const basePath = process.argv[2] || path.join(__dirname, "docs", "data", "cb_sites_base.geojson");
const liveDir = process.argv[3] || path.join(__dirname, "..", "results", "live_api_scores");

const base = JSON.parse(fs.readFileSync(basePath, "utf8")).features;

const PRESETS = [
  { id: "balanced",    w: [0.25, 0.15, 0.20, 0.20, 0.20], method: "wlc" },
  { id: "developers",  w: [0.05, 0.30, 0.10, 0.35, 0.20], method: "wlc" },
  { id: "residents",   w: [0.55, 0.05, 0.20, 0.10, 0.10], method: "wlc" },
  { id: "ej",          w: [0.45, 0.05, 0.35, 0.05, 0.10], method: "wlc" },
  { id: "utilities",   w: [0.05, 0.10, 0.25, 0.50, 0.10], method: "wlc" },
  { id: "local_gov",   w: [0.20, 0.20, 0.25, 0.15, 0.20], method: "wlc" },
  { id: "workers",     w: [0.10, 0.10, 0.10, 0.15, 0.55], method: "wlc" },
  { id: "fuzzy_floor", w: [0.20, 0.20, 0.20, 0.20, 0.20], method: "fuzzy_and" },
  { id: "fuzzy_gamma", w: [0.20, 0.20, 0.20, 0.20, 0.20], method: "fuzzy_gamma" },
];

function computeStaticScores(features, p) {
  const scored = features.map((feat) => {
    const x = feat.properties;
    const fsArr = [x.f_separation, x.f_land_eff, x.f_env_hazard, x.f_infra_prox, x.f_workforce];
    let raw;
    if (p.method === "fuzzy_and") {
      raw = Math.min(...fsArr);
    } else if (p.method === "fuzzy_gamma") {
      const muProd = fsArr.reduce((acc, v) => acc * v, 1.0);
      const muSum = 1.0 - fsArr.reduce((acc, v) => acc * (1.0 - v), 1.0);
      raw = Math.pow(muSum, 0.7) * Math.pow(muProd, 0.3);
    } else {
      raw = fsArr[0] * p.w[0] + fsArr[1] * p.w[1] + fsArr[2] * p.w[2] + fsArr[3] * p.w[3] + fsArr[4] * p.w[4];
    }
    return { unit_id: x.unit_id, sdss_score: Math.round(raw * 10000) / 10000 };
  });
  scored.sort((a, b) => b.sdss_score - a.sdss_score || a.unit_id.localeCompare(b.unit_id));
  let prev = null, rank = 0;
  scored.forEach((f, idx) => {
    if (f.sdss_score !== prev) { rank = idx + 1; prev = f.sdss_score; }
    f.overall_rank = rank;
  });
  return scored;
}

const report = [];
let maxOverallDiff = 0;
let totalRankDiffs = 0;

for (const pr of PRESETS) {
  const liveFile = path.join(liveDir, `${pr.id}.json`);
  if (!fs.existsSync(liveFile)) {
    throw new Error(`Missing live API snapshot: ${liveFile}`);
  }
  const liveFc = JSON.parse(fs.readFileSync(liveFile, "utf8")).features;
  const staticRows = computeStaticScores(base, pr);
  const liveMap = Object.fromEntries(liveFc.map((f) => [f.properties.unit_id, f.properties]));

  let maxDiff = 0;
  let rankDiffs = 0;
  for (const s of staticRows) {
    const lv = liveMap[s.unit_id];
    const d = Math.abs(s.sdss_score - Number(lv.sdss_score));
    if (d > maxDiff) maxDiff = d;
    if (s.overall_rank !== Number(lv.overall_rank)) rankDiffs += 1;
  }
  maxOverallDiff = Math.max(maxOverallDiff, maxDiff);
  totalRankDiffs += rankDiffs;
  const top = staticRows[0];
  report.push({
    preset: pr.id,
    method: pr.method,
    maxDiff: +maxDiff.toFixed(6),
    rankDiffs,
    meanScore: +(staticRows.reduce((a, x) => a + x.sdss_score, 0) / staticRows.length).toFixed(4),
    top1: `${top.unit_id} (${top.sdss_score.toFixed(4)})`,
  });
}

console.log(JSON.stringify({ maxOverallDiff: +maxOverallDiff.toFixed(6), totalRankDiffs, presets: report }, null, 2));
if (maxOverallDiff > 0.0002 || totalRankDiffs > 0) {
  process.exit(1);
}
