#!/usr/bin/env python3
"""Single test capture with full timing metadata. Good first camera test.

  python3 bin/capture_now.py
  python3 bin/capture_now.py --tag starfield
"""
import argparse
import json

import os3common as c
from camera import make_camera, stem_for

ap = argparse.ArgumentParser()
ap.add_argument("--tag", default="test")
a = ap.parse_args()
cfg = c.load_config()
cam = make_camera(cfg)
cam.kill_grabbers()
info = cam.summary()
if not info:
    c.die("no camera detected")
cam.apply_settings()
meta = cam.capture(c.cfg_path(cfg, "paths", "images", "images"), stem_for(tag=a.tag), {"camera": info})
cam.download_pending()
cam.close()
print(json.dumps(meta, indent=2))
