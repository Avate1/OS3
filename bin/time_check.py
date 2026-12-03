#!/usr/bin/env python3
"""Timing gate + logger.

  time_check.py            one-shot: print timing state, exit 0 if within O1 target
  time_check.py --wait     block until PPS is selected and offset < target (used by services)
  time_check.py --log 3600 log chrony state every 10 s for an hour -> logs/time_tracking.csv
"""
import argparse
import time

import os3common as c


def ok(q, required, allow_unsynced):
    if allow_unsynced:
        return True
    return bool(q["pps_locked"] and q["system_offset_s"] is not None
                and abs(q["system_offset_s"]) < required)


def main():
    cfg = c.load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--wait", action="store_true")
    ap.add_argument("--log", type=int, metavar="SECONDS")
    a = ap.parse_args()
    required = cfg.getfloat("time", "required_offset_s", fallback=0.1)
    timeout = cfg.getfloat("time", "sync_timeout_s", fallback=900)
    allow = cfg.getboolean("time", "allow_unsynced", fallback=False)
    logs = c.cfg_path(cfg, "paths", "logs", "logs")

    if a.log:
        end = time.time() + a.log
        while time.time() < end:
            q = c.time_quality()
            c.append_csv(logs / "time_tracking.csv", {"utc": c.iso(), **q})
            c.log(str(q))
            time.sleep(10)
        return 0

    t0 = time.monotonic()
    while True:
        q = c.time_quality()
        good = ok(q, required, allow)
        if not a.wait or good:
            c.log(f"time {'OK' if good else 'NOT OK'}: {q}")
            if a.wait:
                with open("/proc/uptime") as f:
                    up = float(f.read().split()[0])
                c.append_csv(logs / "time_sync.csv", {"utc": c.iso(), "uptime_s": up,
                             "wait_s": round(time.monotonic() - t0, 1), **q})
            return 0 if good else 1
        if time.monotonic() - t0 > timeout:
            c.log(f"timed out waiting for PPS lock after {timeout}s: {q}")
            return 2
        time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())
