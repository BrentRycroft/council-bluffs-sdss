#!/usr/bin/env python3
"""Centralized execution, command, metric, and verification logger for Council Bluffs SDSS."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

EST = _dt.timezone(_dt.timedelta(hours=-5), name="EST")


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def log_dir(project_root: Path | None = None) -> Path:
    root = project_root or _project_root()
    d = root / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def timestamps() -> str:
    now_utc = _dt.datetime.now(_dt.timezone.utc)
    now_est = now_utc.astimezone(EST)
    return f"{now_utc.strftime('%Y-%m-%dT%H:%M:%SZ')} ({now_est.strftime('%Y-%m-%d %H:%M:%S EST')})"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def log_master(stage: str, message: str, project_root: Path | None = None) -> None:
    d = log_dir(project_root)
    line = f"[{timestamps()}] [{stage}] {message}\n"
    with (d / "master_execution.log").open("a", encoding="utf-8") as f:
        f.write(line)
    sys.stdout.write(line)
    sys.stdout.flush()


def log_stage(stage_log: str, text: str, project_root: Path | None = None) -> None:
    d = log_dir(project_root)
    if not text.endswith("\n"):
        text += "\n"
    with (d / stage_log).open("a", encoding="utf-8") as f:
        f.write(text)


def run_logged_cmd(
    cmd: list[str] | str,
    stage: str,
    stage_log: str,
    shell: bool = False,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    project_root: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd_str = cmd if isinstance(cmd, str) else " ".join(cmd)
    log_stage(stage_log, f"\n--- [{timestamps()}] CMD: {cmd_str}", project_root)
    log_master(stage, f"RUN: {cmd_str}", project_root)
    res = subprocess.run(
        cmd,
        shell=shell,
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
    )
    if res.stdout:
        log_stage(stage_log, "[STDOUT]\n" + res.stdout, project_root)
    if res.stderr:
        log_stage(stage_log, "[STDERR]\n" + res.stderr, project_root)
    log_stage(stage_log, f"[EXIT_CODE] {res.returncode}", project_root)
    log_master(stage, f"EXIT={res.returncode} | log={stage_log}", project_root)
    if check and res.returncode != 0:
        raise RuntimeError(f"Command failed (exit {res.returncode}): {cmd_str}\n{res.stderr[:1000]}")
    return res


def update_audit(key: str, value: Any, project_root: Path | None = None) -> None:
    d = log_dir(project_root)
    p = d / "verification_audit.json"
    if p.exists():
        data = json.loads(p.read_text(encoding="utf-8"))
    else:
        data = {"project": "Council Bluffs Data Center Siting SDSS", "updated_utc": "", "checks": {}}
    data["updated_utc"] = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data["checks"][key] = value
    p.write_text(json.dumps(data, indent=2, sort_keys=False), encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) >= 3:
        log_master(sys.argv[1], " ".join(sys.argv[2:]))
