#!/usr/bin/env python3
"""OS3 autonomous observation pipeline (O3 / O5).

Runs the same observing sequence as Jake Heath's OS3_1.0.py, made unattended and GPS-timed:

  wait for GPS/PPS time -> fetch schedule (USB stick or repo) -> [scheduler hook]
  -> home/calibrate mount (Jake's limit-switch routine) -> [star calibration hook]
  -> for each satellite: slew at T-120 s -> shots at T-20,-10,0,+10,+20 s -> download
  -> park -> copy logs to USB -> [upload]

  python3 bin/os3_pipeline.py                  # the night's run (what systemd starts)
  python3 bin/os3_pipeline.py --dry-run        # mock mount + no camera, runs on any PC
  python3 bin/os3_pipeline.py --no-camera      # real mount, no camera
  python3 bin/os3_pipeline.py --schedule logs/test_schedule.csv
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import os3common as c

TIME_COLS = ["culmination date", "culmination time", "culmination_time", "culmination_utc", "utc",
             "time_utc", "utc_time", "datetime", "date_time", "timestamp", "time", "start_time",
             "start", "obs_time", "epoch"]
AZ_COLS = ["culmination az (deg)", "culmination az", "az", "azimuth", "az_deg"]
EL_COLS = ["culmination el (deg)", "culmination el", "el", "elevation", "alt", "el_deg"]
NAME_COLS = ["sat name", "name", "satellite", "object", "target", "sat_name"]
ID_COLS = ["catalog no", "norad_id", "norad", "catalog_number", "id"]


# --------------------------------------------------------------------------- schedule
def parse_time(s: str, fmt: str) -> dt.datetime:
    s = s.strip()
    if fmt:
        t = dt.datetime.strptime(s, fmt)
    else:
        try:
            t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            for f in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S",
                      "%Y/%m/%d %H:%M:%S"):
                try:
                    t = dt.datetime.strptime(s, f)
                    break
                except ValueError:
                    continue
            else:
                raise ValueError(f"unrecognised time '{s}', set [schedule] time_format")
    # Schedule times are UTC. (Jake's code used naive .timestamp(), which treats them as local
    # time; that only worked because the Pi was on UTC. Here they are explicitly UTC.)
    return t.replace(tzinfo=dt.timezone.utc) if t.tzinfo is None else t.astimezone(dt.timezone.utc)


def _find(cols: dict, wanted: list[str], override: str):
    if override and override != "auto":
        return override
    return next((cols[n] for n in wanted if n in cols), None)


def load_schedule(path: Path, cfg) -> list[dict]:
    if not path.exists() or path.stat().st_size == 0:
        return []
    fmt = cfg.get("schedule", "time_format", fallback="").strip()
    raw = path.read_bytes()
    # Windows PowerShell's ">" writes UTF-16; Excel may add a UTF-8 BOM
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig", errors="replace")
    rows = list(csv.DictReader(text.splitlines()))
    if not rows:
        return []
    cols = {k.lower().strip(): k for k in rows[0].keys() if k}
    tcol = _find(cols, TIME_COLS, cfg.get("schedule", "time_column", fallback="auto").strip())
    if tcol is None:
        raise SystemExit(f"cannot find a time column in {path} (columns: {list(rows[0])}); "
                         "set [schedule] time_column")
    azcol = _find(cols, AZ_COLS, cfg.get("schedule", "az_column", fallback="auto").strip())
    elcol = _find(cols, EL_COLS, cfg.get("schedule", "el_column", fallback="auto").strip())
    namecol = _find(cols, NAME_COLS, "auto")
    idcol = _find(cols, ID_COLS, "auto")
    out = []
    for i, r in enumerate(rows):
        try:
            r["_utc"] = parse_time(r[tcol], fmt)
            r["_az"] = float(r[azcol]) if azcol else None
            r["_el"] = float(r[elcol]) if elcol else None
        except (ValueError, KeyError, TypeError) as e:
            c.log(f"schedule row {i + 1} skipped: {e}")
            continue
        r["_row"] = i + 1
        r["_name"] = (r.get(namecol) or "").strip() if namecol else ""
        r["_id"] = (r.get(idcol) or "").strip() if idcol else ""
        if not r["_name"]:
            r["_name"] = f"row{i + 1}"
        out.append(r)
    return sorted(out, key=lambda r: r["_utc"])


def row_env(row: dict) -> dict:
    env = dict(os.environ)
    clean = {k: v for k, v in row.items() if not k.startswith("_") and k}
    for k, v in clean.items():
        env["OS3_" + re.sub(r"[^A-Za-z0-9]+", "_", k).strip("_").upper()] = str(v)
    env["OS3_ROW_JSON"] = json.dumps(clean)
    env["OS3_UTC"] = c.iso(row["_utc"])
    env["OS3_AZ"] = "" if row.get("_az") is None else str(row["_az"])
    env["OS3_EL"] = "" if row.get("_el") is None else str(row["_el"])
    env["OS3_NAME"] = row["_name"]
    return env


def target_name(row: dict) -> str:
    return row.get("_name") or f"row{row['_row']}"


def fetch_schedule(cfg, dest: Path) -> Path:
    """Like Jake's copySchedule: take schedule.csv from the USB stick if present."""
    usb = cfg.get("schedule", "usb_schedule", fallback="").strip()
    if usb and Path(usb).exists() and Path(usb).stat().st_size > 0:
        shutil.copy(usb, dest)
        c.log(f"copied schedule from {usb}")
    return dest


# --------------------------------------------------------------------------- helpers
def sleep_until(t: dt.datetime, label=""):
    while True:
        dt_s = (t - c.utcnow()).total_seconds()
        if dt_s <= 0:
            return
        if dt_s > 60:
            c.log(f"waiting {dt_s:.0f}s {label}")
        time.sleep(min(dt_s, 30) if dt_s > 1 else dt_s)


def run_hook(name, cmd, env, dry, timeout=1800):
    if not cmd:
        return True
    if dry:
        c.log(f"[dry-run] {name}: {cmd}")
        return True
    r = subprocess.run(cmd, shell=True, env=env, capture_output=True, text=True, timeout=timeout)
    for line in (r.stdout + r.stderr).strip().splitlines()[-20:]:
        c.log(f"  {name}| {line}")
    if r.returncode != 0:
        c.log(f"{name} failed with exit {r.returncode}")
    return r.returncode == 0


def wait_for_time(cfg, dry) -> dict:
    required = cfg.getfloat("time", "required_offset_s", fallback=0.1)
    timeout = cfg.getfloat("time", "sync_timeout_s", fallback=900)
    allow = cfg.getboolean("time", "allow_unsynced", fallback=False) or dry
    t0 = time.monotonic()
    while True:
        q = c.time_quality()
        if q["pps_locked"] and q["system_offset_s"] is not None and abs(q["system_offset_s"]) < required:
            c.log(f"time locked to PPS: offset={q['system_offset_s']:.2e}s")
            return q
        if allow:
            c.log(f"WARNING continuing without PPS lock (allow_unsynced/dry-run): {q}")
            return q
        if time.monotonic() - t0 > timeout:
            raise SystemExit(f"no PPS lock after {timeout}s, aborting night: {q}")
        time.sleep(5)


def offsets(cfg) -> list[float]:
    raw = cfg.get("camera", "sequence_offsets_s", fallback="-20,-10,0,10,20")
    return sorted(float(x) for x in raw.replace(" ", "").split(",") if x)


EXIT_DEGRADED = 3   # must match RestartPreventExitStatus= in services/os3-pipeline.service

OBS_FIELDS = ("run_id", "row", "target", "catalog_no", "shot", "offset_s", "scheduled_utc",
              "status", "files", "trigger_late_s", "pps_locked", "clock_offset_s",
              "pan_rot_deg", "tilt_rot_deg", "error")


# --------------------------------------------------------------------------- main
def main():
    cfg = c.load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--schedule", help="override schedule.csv path")
    ap.add_argument("--dry-run", action="store_true", help="mock mount, no camera, no hooks")
    ap.add_argument("--no-camera", action="store_true")
    ap.add_argument("--mock-mount", action="store_true")
    ap.add_argument("--no-upload", action="store_true")
    a = ap.parse_args()

    run_id = c.utcnow().strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    logs = c.cfg_path(cfg, "paths", "logs", "logs")
    images = c.cfg_path(cfg, "paths", "images", "images")
    if a.schedule:
        sched_path = Path(a.schedule)
    else:
        sched_path = fetch_schedule(cfg, c.cfg_path(cfg, "paths", "schedule", "schedule.csv"))
    lead = cfg.getfloat("schedule", "slew_lead_s", fallback=120)
    max_late = cfg.getfloat("schedule", "max_late_s", fallback=30)
    shots = offsets(cfg)
    hooks = {k: cfg.get("pipeline", k, fallback="").strip()
             for k in ("scheduler_cmd", "calibrate_cmd", "slew_cmd")}
    mount_mode = "mock" if (a.dry_run or a.mock_mount) else cfg.get("mount", "mode", fallback="jake").strip()
    use_camera = not (a.dry_run or a.no_camera)
    c.log(f"=== OS3 run {run_id} start (mount={mount_mode}, camera={use_camera}) ===")

    tq = wait_for_time(cfg, a.dry_run)
    if not run_hook("scheduler", hooks["scheduler_cmd"], dict(os.environ), a.dry_run):
        c.log("scheduler failed; using existing schedule.csv")

    rows = load_schedule(sched_path, cfg)
    now = c.utcnow()
    rows = [r for r in rows if (r["_utc"] - now).total_seconds() + shots[-1] > -max_late]
    c.log(f"{len(rows)} upcoming targets in {sched_path}, shots at {shots} s")
    if not rows:
        c.log("no upcoming targets; nothing to do")   # Jake: skip imaging rather than run empty
        c.append_csv(logs / "runs.csv", {"run_id": run_id, "end_utc": c.iso(), "mount": mount_mode,
                                         "targets": 0, "targets_ok": 0, "shots_ok": 0, "shots_fail": 0,
                                         "start_pps_locked": tq.get("pps_locked")})
        return 0

    mount = None
    if mount_mode in ("jake", "mock"):
        from mount import Mount
        mount = Mount(cfg, force_mock=(mount_mode == "mock"))
        mount_mode = mount.mode
        mount.start()
    if not run_hook("calibrate", hooks["calibrate_cmd"], dict(os.environ), a.dry_run):
        c.log("star calibration failed; continuing with previous calibration")

    cam, cam_info = None, {}
    if use_camera:
        from camera import make_camera
        cam = make_camera(cfg)
        cam.kill_grabbers()
        if not cam.recover(wait_s=60):
            raise SystemExit("camera not detected")
        cam.apply_settings()
        cam_info = cam.summary()
        c.log(f"camera: {cam_info}")

    from camera import CameraError, stem_for
    night_dir = images / c.utcnow().strftime("%Y-%m-%d")
    targets_ok = shots_ok = shots_fail = 0
    try:
        for row in rows:
            name, t_obs, env = target_name(row), row["_utc"], row_env(row)
            base = {"run_id": run_id, "row": row["_row"], "target": name, "catalog_no": row["_id"]}
            c.log(f"--- next target {name} (#{row['_id']}) culmination {c.iso(t_obs)} "
                  f"az={row['_az']} el={row['_el']}")
            # ---- slew
            mstate = {}
            try:
                if (t_obs - c.utcnow()).total_seconds() + shots[-1] < -max_late:
                    raise RuntimeError("missed (too late)")
                sleep_until(t_obs - dt.timedelta(seconds=lead), f"to slew for {name}")
                if mount is not None:
                    if row["_az"] is None or row["_el"] is None:
                        raise RuntimeError("schedule row has no az/el")
                    from mount import MountError
                    try:
                        mstate = mount.slew(row["_az"], row["_el"])
                    except MountError as e:
                        raise RuntimeError(str(e))
                elif not run_hook("slew", hooks["slew_cmd"], env, a.dry_run, timeout=lead + 120):
                    raise RuntimeError("slew failed")
            except RuntimeError as e:
                c.log(f"skipping {name}: {e}")
                c.append_csv(logs / "observations.csv", {k: {**base, "status": "skipped",
                             "error": str(e)}.get(k, "") for k in OBS_FIELDS})
                if mount:
                    mount.red(False)
                shots_fail += len(shots)
                continue

            # ---- imaging sequence (Jake: -20, -10, 0, +10, +20 s about culmination)
            if mount:
                mount.yellow(True)
            ok_this = 0
            for n, off in enumerate(shots):
                t_shot = t_obs + dt.timedelta(seconds=off)
                rec = {**base, "shot": n + 1, "offset_s": off, "scheduled_utc": c.iso(t_shot),
                       "pan_rot_deg": mstate.get("pan_rot_deg"), "tilt_rot_deg": mstate.get("tilt_rot_deg")}
                if (c.utcnow() - t_shot).total_seconds() > max_late:
                    rec.update(status="missed", error="behind schedule")
                    shots_fail += 1
                    c.append_csv(logs / "observations.csv", {k: rec.get(k, "") for k in OBS_FIELDS})
                    continue
                sleep_until(t_shot)
                stem = stem_for(t_shot, f"{name}_{'p' if off >= 0 else 'm'}{abs(int(off)):02d}")
                try:
                    if cam is None:
                        meta = {"files": [], "cmd_start_utc": c.iso(), "time_quality": c.time_quality()}
                        c.log(f"[no camera] shot {stem}")
                    else:
                        if mount:
                            mount.yellow(False)        # Jake blinks the LED off during exposure
                        meta = cam.capture(night_dir, stem, {
                            "run_id": run_id, "target": name, "catalog_no": row["_id"],
                            "offset_s": off, "scheduled_utc": c.iso(t_shot),
                            "culmination_utc": c.iso(t_obs), "az": row["_az"], "el": row["_el"],
                            "mount": mstate, "camera": cam_info,
                            "schedule_row": {k: v for k, v in row.items() if not k.startswith("_") and k}})
                        if mount:
                            mount.yellow(True)
                    late = (dt.datetime.fromisoformat(meta["cmd_start_utc"].replace("Z", "+00:00"))
                            - t_shot).total_seconds()
                    rec.update(status="ok", files=";".join(meta["files"]) or meta.get("camera_file", ""),
                               trigger_late_s=round(late, 3),
                               pps_locked=meta["time_quality"].get("pps_locked"),
                               clock_offset_s=meta["time_quality"].get("system_offset_s"))
                    shots_ok += 1
                    ok_this += 1
                except CameraError as e:
                    rec.update(status="fail", error=str(e)[:200])
                    shots_fail += 1
                    if mount:
                        mount.red(True)
                c.append_csv(logs / "observations.csv", {k: rec.get(k, "") for k in OBS_FIELDS})
            if mount:
                mount.yellow(False)
                mount.red(False)
            if cam:
                cam.download_pending()
            targets_ok += ok_this == len(shots)
    finally:
        if mount:
            try:
                mount.park()
            finally:
                mount.close()
        if cam:
            cam.download_pending()
            cam.close()

    c.append_csv(logs / "runs.csv", {"run_id": run_id, "end_utc": c.iso(), "mount": mount_mode,
                                     "targets": len(rows), "targets_ok": targets_ok,
                                     "shots_ok": shots_ok, "shots_fail": shots_fail,
                                     "start_pps_locked": tq.get("pps_locked")})
    c.log(f"=== run {run_id} done: {targets_ok}/{len(rows)} targets complete, "
          f"{shots_ok} shots ok, {shots_fail} failed ===")

    usb_logs = cfg.get("paths", "usb_logs", fallback="").strip()
    if usb_logs and Path(usb_logs).is_dir():          # Jake's copyLog
        for f in ("observations.csv", "runs.csv"):
            if (logs / f).exists():
                shutil.copy(logs / f, Path(usb_logs) / f)
        c.log(f"logs copied to {usb_logs}")

    if not a.no_upload and use_camera and cfg.getboolean("upload", "enabled", fallback=False):
        subprocess.run([sys.executable, str(Path(__file__).with_name("uploader.py"))])
    # Exit codes: 0 = all shots ok; EXIT_DEGRADED = the night completed but some shots failed or
    # were missed (systemd must NOT restart, that would re-home the mount mid-night);
    # 1 = aborted (no PPS lock, no camera, crash) -> Restart=on-failure retries. (Finding F5)
    return 0 if shots_fail == 0 else EXIT_DEGRADED


if __name__ == "__main__":
    raise SystemExit(main())
