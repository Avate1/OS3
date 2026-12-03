#!/usr/bin/env python3
"""O3 metric: records cold-boot-to-ready time (kernel start -> PPS-locked, camera seen).

Run by os3-ready.service at boot. Appends to logs/boot_ready.csv. Target: < 300 s.
"""
import time

import os3common as c

cfg = c.load_config()
logs = c.cfg_path(cfg, "paths", "logs", "logs")
timeout = cfg.getfloat("time", "sync_timeout_s", fallback=900)
t0 = time.monotonic()
cam_ok = False
q = {}
while time.monotonic() - t0 < timeout:
    q = c.time_quality()
    try:
        from camera import Camera
        cam_ok = bool(Camera.detect())
    except Exception:
        cam_ok = False
    if q["pps_locked"]:
        break
    time.sleep(2)
with open("/proc/uptime") as f:
    uptime = float(f.read().split()[0])
row = {"utc": c.iso(), "boot_to_ready_s": round(uptime, 1), "pps_locked": q.get("pps_locked"),
       "offset_s": q.get("system_offset_s"), "camera_detected": cam_ok,
       "pass_lt_300s": bool(q.get("pps_locked")) and uptime < 300}
c.append_csv(logs / "boot_ready.csv", row)
c.log(f"boot ready: {row}")
