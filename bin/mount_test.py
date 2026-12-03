#!/usr/bin/env python3
"""Test Jake's mount on its own: home, slew to some positions, park.

  python3 bin/mount_test.py --mock                      # on a laptop, no hardware
  python3 bin/mount_test.py                             # real mount on the Pi (homes on limit switches!)
                                                        # on a PC this falls back to mock automatically
  python3 bin/mount_test.py --goto 180,45 --goto 90,60
"""
import argparse

import os3common as c
from mount import Mount, MountError

ap = argparse.ArgumentParser()
ap.add_argument("--mock", action="store_true")
ap.add_argument("--goto", action="append", default=[], metavar="AZ,EL")
a = ap.parse_args()
targets = [tuple(map(float, g.split(","))) for g in a.goto] or [(180, 45), (90, 60), (270, 40), (0, 75)]

cfg = c.load_config()
m = Mount(cfg, force_mock=a.mock)
m.start()
log = c.cfg_path(cfg, "paths", "logs", "logs") / "mount_test.csv"
try:
    for az, el in targets:
        try:
            st = m.slew(az, el)
            c.append_csv(log, {"utc": c.iso(), "mode": m.mode, "az": az, "el": el, "ok": True,
                               "pan_rot_deg": st["pan_rot_deg"], "tilt_rot_deg": st["tilt_rot_deg"],
                               "pan_pos": st["pan_pos"], "tilt_pos": st["tilt_pos"]})
        except MountError as e:
            c.log(f"unreachable: {e}")
            m.red(False)
            c.append_csv(log, {"utc": c.iso(), "mode": m.mode, "az": az, "el": el, "ok": False,
                               "pan_rot_deg": "", "tilt_rot_deg": "", "pan_pos": "", "tilt_pos": ""})
finally:
    m.park()
    m.close()
c.log(f"results in {log}")
