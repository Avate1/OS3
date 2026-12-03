#!/usr/bin/env python3
"""Generate a test schedule in Morbin's scheduler format (the one Jake's code reads),
with random reachable positions, like Jake's original test generator.

  python3 bin/make_test_schedule.py --n 10 --every 180 --start-in 180 --out schedule.csv
(use --out rather than ">" on Windows PowerShell, which writes UTF-16)
Targets need >= ~150 s spacing: slew at T-120 s, shots run to T+20 s.
"""
import argparse
import csv
import datetime as dt
import random
import sys

HEADER = ["Sat Name", "Catalog No", "Rise Date", "Rise AZ (deg)", "Rise EL (deg)", "Set Date",
          "Set AZ (deg)", "Set EL (deg)", "Duration (s)", "Max Range (km)",
          "Culmination AZ (deg)", "Culmination EL (deg)", "Culmination Range (km)",
          "Culmination Date"]

ap = argparse.ArgumentParser()
ap.add_argument("--n", type=int, default=10)
ap.add_argument("--every", type=float, default=180, help="seconds between culminations")
ap.add_argument("--start-in", type=float, default=180, help="seconds from now to first culmination")
ap.add_argument("--min-el", type=float, default=35)
ap.add_argument("--max-el", type=float, default=80)
ap.add_argument("--seed", type=int)
ap.add_argument("--out", help="write to this file (UTF-8) instead of stdout")
a = ap.parse_args()
rnd = random.Random(a.seed)

fmt = "%Y-%m-%d %H:%M:%S"
t0 = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) + dt.timedelta(seconds=a.start_in)
fh = open(a.out, "w", newline="", encoding="utf-8") if a.out else sys.stdout
w = csv.writer(fh, lineterminator="\n")
w.writerow(HEADER)
for i in range(a.n):
    t = t0 + dt.timedelta(seconds=i * a.every)
    az, el = round(rnd.uniform(0, 360), 2), round(rnd.uniform(a.min_el, a.max_el), 2)
    w.writerow([f"TEST-{i + 1:02d}", 90000 + i, (t - dt.timedelta(seconds=300)).strftime(fmt),
                "", "", (t + dt.timedelta(seconds=300)).strftime(fmt), "", "", 600, "",
                az, el, "", t.strftime(fmt)])
if a.out:
    fh.close()
    print(f"wrote {a.n} targets to {a.out}, first culmination {t0.strftime(fmt)} UTC")
