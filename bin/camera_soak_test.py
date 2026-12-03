#!/usr/bin/env python3
"""O2 soak test: N captures over a fixed duration, logging every success/failure/USB drop.

Target: 100/100 captures and 0 USB disconnections in 1 hour.

  python3 bin/camera_soak_test.py                       # 100 shots / 3600 s
  python3 bin/camera_soak_test.py --shots 10 --duration 300   # quick check
  python3 bin/camera_soak_test.py --label CanonR10      # tag results per camera for the comparison table

Results: logs/camera_soak_<label>.csv (per shot) and logs/camera_soak_summary.csv
"""
import argparse
import time

import os3common as c
from camera import CameraError, make_camera, stem_for


def main():
    cfg = c.load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", type=int, default=100)
    ap.add_argument("--duration", type=float, default=3600)
    ap.add_argument("--label", default="")
    ap.add_argument("--keep", action="store_true", help="keep images (default deletes to save SD space)")
    a = ap.parse_args()

    cam = make_camera(cfg)
    cam.download = "immediate"   # soak test exercises the full capture + download path
    cam.kill_grabbers()
    info = cam.summary()
    if not info:
        c.die("no camera detected: check USB cable, camera on, USB/PC mode set on camera")
    label = a.label or info["model"].replace(" ", "")
    c.log(f"camera: {info}")
    cam.apply_settings()

    out_dir = c.cfg_path(cfg, "paths", "images", "images") / "soak" / label
    log_csv = c.cfg_path(cfg, "paths", "logs", "logs") / f"camera_soak_{label}.csv"
    interval = a.duration / a.shots
    ok = fail = drops = 0
    durations = []
    t0 = time.monotonic()
    for n in range(1, a.shots + 1):
        target = t0 + (n - 1) * interval
        time.sleep(max(0, target - time.monotonic()))
        before = cam.connected()
        t = time.monotonic()
        err = ""
        try:
            meta = cam.capture(out_dir, stem_for(tag=f"soak{n:03d}"))
            ok += 1
            size = sum(meta["bytes"].values())
            attempts = meta["attempt"]
        except CameraError as e:
            fail += 1
            size, attempts, err = 0, cam.retries, str(e)[:200]
        dur = time.monotonic() - t
        durations.append(dur)
        after = cam.connected()
        dropped = before and not after
        # also count it as a drop if any retry was needed because the camera vanished
        if attempts > 1 or dropped:
            drops += 1
        c.append_csv(log_csv, {"utc": c.iso(), "shot": n, "ok": not err, "attempts": attempts,
                               "capture_s": round(dur, 2), "bytes": size,
                               "usb_present_after": after, "error": err})
        c.log(f"shot {n}/{a.shots}: {'OK' if not err else 'FAIL'} {dur:.1f}s  (ok={ok} fail={fail} drops={drops})")
        if not a.keep:
            for p in out_dir.glob(f"*soak{n:03d}*"):
                if p.suffix != ".json":
                    p.unlink()

    passed = ok == a.shots and drops == 0
    summary = {"utc": c.iso(), "camera": info.get("model"), "label": label, "shots": a.shots,
               "duration_s": a.duration, "ok": ok, "fail": fail, "usb_drops_or_retries": drops,
               "mean_capture_s": round(sum(durations) / len(durations), 2),
               "max_capture_s": round(max(durations), 2), "PASS": passed}
    c.append_csv(c.cfg_path(cfg, "paths", "logs", "logs") / "camera_soak_summary.csv", summary)
    c.log(f"summary: {summary}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
