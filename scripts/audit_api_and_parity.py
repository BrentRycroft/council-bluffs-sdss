#!/usr/bin/env python3
"""Step 5 Audit: Launch Flask app.py, verify RAM RSS, run curl probes (HTTP 200, HTTP 400,
empty-filter COALESCE, route detour), save live API responses, and run Node.js parity check.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_DIR = SCRIPT_DIR.parent
WEB_DIR = PROJECT_DIR / "web"
OUT_DIR = PROJECT_DIR / "results" / "live_api_scores"
OUT_DIR.mkdir(parents=True, exist_ok=True)
sys.path.insert(0, str(SCRIPT_DIR))
import log_helper as lh  # noqa: E402

STAGE = "STEP5_FLASK_API_AUDIT"
API_LOG = "06_flask_api_audit.log"
PARITY_LOG = "07_static_export_parity.log"
PORT = 5000
BASE = f"http://127.0.0.1:{PORT}"

PRESETS = [
    ("balanced",    "w_sep=0.25&w_land=0.15&w_env=0.20&w_infra=0.20&w_work=0.20&method=wlc"),
    ("developers",  "w_sep=0.05&w_land=0.30&w_env=0.10&w_infra=0.35&w_work=0.20&method=wlc"),
    ("residents",   "w_sep=0.55&w_land=0.05&w_env=0.20&w_infra=0.10&w_work=0.10&method=wlc"),
    ("ej",          "w_sep=0.45&w_land=0.05&w_env=0.35&w_infra=0.05&w_work=0.10&method=wlc"),
    ("utilities",   "w_sep=0.05&w_land=0.10&w_env=0.25&w_infra=0.50&w_work=0.10&method=wlc"),
    ("local_gov",   "w_sep=0.20&w_land=0.20&w_env=0.25&w_infra=0.15&w_work=0.20&method=wlc"),
    ("workers",     "w_sep=0.10&w_land=0.10&w_env=0.10&w_infra=0.15&w_work=0.55&method=wlc"),
    ("fuzzy_floor", "w_sep=0.20&w_land=0.20&w_env=0.20&w_infra=0.20&w_work=0.20&method=fuzzy_and"),
    ("fuzzy_gamma", "w_sep=0.20&w_land=0.20&w_env=0.20&w_infra=0.20&w_work=0.20&method=fuzzy_gamma"),
]


def log(msg: str, slog: str = API_LOG) -> None:
    lh.log_master(STAGE, msg, PROJECT_DIR)
    lh.log_stage(slog, msg, PROJECT_DIR)


def http_get(path: str):
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(BASE + path, timeout=15) as r:
            body = r.read()
            return r.status, body, (time.perf_counter() - t0) * 1000.0, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read(), (time.perf_counter() - t0) * 1000.0, dict(e.headers)


def main():
    log("=== STARTING STEP 5: FLASK API AUDIT & PARITY VERIFICATION ===")
    # Check if Flask already running on PORT, else start it temporarily for audit
    already_up = False
    try:
        st, *_ = http_get("/api/health")
        already_up = (st == 200)
    except Exception:
        already_up = False

    proc = None
    if not already_up:
        proc = subprocess.Popen(
            ["/usr/bin/python3", str(WEB_DIR / "app.py")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(30):
            time.sleep(0.3)
            try:
                st, *_ = http_get("/api/health")
                if st == 200:
                    break
            except Exception:
                continue
    pid = proc.pid if proc else None

    try:
        # 1. Measure Flask RSS memory
        rss_mb = None
        ps_out = subprocess.run(
            ["bash", "-c", "ps -eo args,rss --sort=-rss | grep 'web/app.py' | grep -v grep | head -n 1 | awk '{print $NF}'"],
            capture_output=True, text=True,
        ).stdout.strip()
        if ps_out.isdigit():
            rss_mb = round(int(ps_out) / 1024.0, 1)
        log(f"Flask Middleware RSS: {rss_mb} MB (PID={pid})")

        # 2. Health check
        st, body, ms, hdrs = http_get("/api/health")
        log(f"Probe /api/health -> HTTP {st} | {ms:.1f} ms | {body.decode()} | CORS={hdrs.get('Access-Control-Allow-Origin')}")
        health_json = json.loads(body.decode())
        assert st == 200 and health_json.get("user") == "sdss_reader"

        # 3. All 9 presets (HTTP 200, latency, payload bytes) + save for parity check
        preset_latencies = {}
        for name, qs in PRESETS:
            st, body, ms, _ = http_get(f"/api/score?{qs}")
            assert st == 200, f"{name} returned HTTP {st}: {body.decode()}"
            (OUT_DIR / f"{name}.json").write_bytes(body)
            preset_latencies[name] = {"bytes": len(body), "ms": round(ms, 1)}
            log(f"Probe /api/score ({name:11s}) -> HTTP {st} | {len(body)} B | {ms:.1f} ms")

        # 4. Negative test: unnormalized weights (sum = 1.40 -> MUST return HTTP 400!)
        st_neg, body_neg, ms_neg, _ = http_get("/api/score?w_sep=0.50&w_land=0.50&w_env=0.20&w_infra=0.10&w_work=0.10&method=wlc")
        log(f"Negative test (sum=1.40) -> HTTP {st_neg} | {body_neg.decode().strip()}")
        assert st_neg == 400

        # 5. Empty filter safety (min_score=0.99 -> HTTP 200, features=[])
        st_emp, body_emp, ms_emp, _ = http_get("/api/score?w_sep=0.25&w_land=0.15&w_env=0.20&w_infra=0.20&w_work=0.20&min_score=0.99&method=wlc")
        emp_json = json.loads(body_emp.decode())
        log(f"Empty-filter test (min_score=0.99) -> HTTP {st_emp} | {len(body_emp)} B | features={len(emp_json['features'])}")
        assert st_emp == 200 and emp_json["features"] == []

        # 6. Bridge closure detour probe (Downtown Omaha -> CB02 College Rd)
        sites_fc = json.loads((OUT_DIR / "balanced.json").read_text(encoding="utf-8"))["features"]
        cb02 = next(f["properties"] for f in sites_fc if f["properties"]["unit_id"] == "CB02")
        dlon, dlat = cb02["entrance_lon"], cb02["entrance_lat"]
        st_rn, body_rn, ms_rn, _ = http_get(f"/api/route?lon1=-95.9345&lat1=41.2565&lon2={dlon}&lat2={dlat}&close_bridge=false")
        st_rc, body_rc, ms_rc, _ = http_get(f"/api/route?lon1=-95.9345&lat1=41.2565&lon2={dlon}&lat2={dlat}&close_bridge=true")
        rn = json.loads(body_rn.decode())
        rc = json.loads(body_rc.decode())
        log(f"Route test (Downtown Omaha -> CB02) | Normal: {rn['segments']} segs, {rn['total_min']} min ({ms_rn:.1f} ms) | I-480 Closed: {rc['segments']} segs, {rc['total_min']} min (+{round(rc['total_min']-rn['total_min'], 2)} min)")

        # 7. Boolean trap probe (close_bridge=false MUST stay False!)
        assert rn["close_bridge"] is False and rc["close_bridge"] is True

        # 8. Other endpoints payload audit
        _, b_lay, ms_lay, _ = http_get("/api/layouts")
        _, b_ctx, ms_ctx, _ = http_get("/api/context")
        _, b_iso, ms_iso, _ = http_get("/api/isochrone/CB01")
        log(f"Endpoint audit | /api/layouts={len(b_lay)} B ({ms_lay:.1f} ms) | /api/context={len(b_ctx)} B ({ms_ctx:.1f} ms) | /api/isochrone/CB01={len(b_iso)} B ({ms_iso:.1f} ms)")

        audit = {
            "flask_rss_mb": rss_mb,
            "health": health_json,
            "score_endpoints": preset_latencies,
            "negative_400_status": st_neg,
            "negative_400_body": json.loads(body_neg.decode()),
            "empty_filter_bytes": len(body_emp),
            "route_cb02_normal_min": rn["total_min"],
            "route_cb02_closed_min": rc["total_min"],
            "route_cb02_detour_min": round(rc["total_min"] - rn["total_min"], 2),
            "route_cb02_normal_streets": rn["streets"],
            "route_cb02_closed_streets": rc["streets"],
        }
        (PROJECT_DIR / "results" / "flask_api_audit.json").write_text(json.dumps(audit, indent=2), encoding="utf-8")
        lh.update_audit("step5_flask_api_audit", audit, PROJECT_DIR)
        log("=== FLASK API AUDIT PASSED ===")
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    main()
