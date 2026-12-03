#!/usr/bin/env python3
"""O1 PPS evidence: timestamps each GPS pulse with the kernel and measures clock error.

The kernel records the system time at each PPS rising edge in /sys/class/pps/pps0/assert.
The edge happens exactly on a UTC second, so the fractional part of that timestamp IS the
system clock error vs GPS (e.g. 1700000000.000012 -> +12 us; 1700000000.999950 -> -50 us).

Note: the Adafruit 746 only outputs PPS once it has a fix (the red FIX LED stops blinking
once a second and blinks every 15 s).

  python3 bin/pps_test.py --seconds 600      # 10 min run -> logs/pps_error.csv + summary
"""
import argparse
import statistics
import time
from pathlib import Path

import os3common as c


def read_assert(dev: str):
    p = Path(f"/sys/class/pps/{Path(dev).name}/assert")
    txt = p.read_text().strip()             # "1700000000.000012345#1234"
    ts, _, seq = txt.partition("#")
    return ts, int(seq or 0)


def frac_error(ts) -> float:
    """Error vs nearest whole second, parsed from the string so no float precision is lost."""
    _, _, frac = str(ts).partition(".")
    f = float("0." + (frac or "0"))
    return f if f < 0.5 else f - 1.0


def main():
    cfg = c.load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--pps", default=cfg.get("gps", "pps", fallback="/dev/pps0"))
    ap.add_argument("--seconds", type=int, default=300)
    a = ap.parse_args()
    limit = cfg.getfloat("gps", "max_utc_error_s", fallback=0.1)
    out = c.cfg_path(cfg, "paths", "logs", "logs") / "pps_error.csv"

    try:
        last_ts, last_seq = read_assert(a.pps)
    except FileNotFoundError:
        c.die(f"{a.pps} not found: check dtoverlay=pps-gpio,gpiopin=18 in config.txt and reboot")
    errs, missed = [], 0
    t_end = time.monotonic() + a.seconds
    c.log(f"sampling {a.pps} for {a.seconds}s")
    while time.monotonic() < t_end:
        time.sleep(0.2)
        ts, seq = read_assert(a.pps)
        if seq == last_seq:
            continue
        missed += max(0, seq - last_seq - 1)
        e = frac_error(ts)
        errs.append(e)
        c.append_csv(out, {"utc": c.iso(), "pps_seq": seq, "assert_ts": ts,
                           "clock_error_s": f"{e:.9f}",
                           "interval_s": f"{float(ts) - float(last_ts):.6f}"})
        last_ts, last_seq = ts, seq
    if not errs:
        c.die("no PPS pulses seen: no GPS fix yet, or PPS wire not on GPIO18")
    abs_e = [abs(e) for e in errs]
    summary = {"pulses": len(errs), "missed": missed,
               "mean_error_us": round(statistics.mean(errs) * 1e6, 2),
               "rms_error_us": round((sum(e * e for e in errs) / len(errs)) ** .5 * 1e6, 2),
               "max_abs_error_us": round(max(abs_e) * 1e6, 2),
               "pass_lt_%gs" % limit: max(abs_e) < limit}
    c.log(f"summary: {summary}")
    c.append_csv(out.with_name("pps_summary.csv"), {"utc": c.iso(), **summary})
    return 0 if max(abs_e) < limit else 1


if __name__ == "__main__":
    raise SystemExit(main())
