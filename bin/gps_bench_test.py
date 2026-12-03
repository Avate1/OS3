#!/usr/bin/env python3
"""O1 bench test for the Adafruit 746 Ultimate GPS, works with the module standalone.

Reads raw NMEA straight from the serial port (gpsd must be stopped), reports fix state,
satellites, and measures Time-To-First-Fix. Optionally commands a cold/warm/hot restart
first so TTFF can be measured repeatably against the <120 s target.

Examples
  # just watch the module (good first test: proves wiring + baud even with no sky view)
  sudo systemctl stop gpsd.socket gpsd
  python3 bin/gps_bench_test.py --watch

  # 5 cold-start TTFF trials, results appended to logs/gps_ttff.csv
  python3 bin/gps_bench_test.py --restart cold --trials 5

  # USB-TTL adapter on a laptop
  python3 bin/gps_bench_test.py --device /dev/ttyUSB0 --watch

  # no hardware: replay a captured NMEA log
  python3 bin/gps_bench_test.py --replay tests/sample_nmea.txt
"""
import argparse
import time

import os3common as c

RESTARTS = {"hot": "PMTK101", "warm": "PMTK102", "cold": "PMTK103", "full": "PMTK104"}


def watch(lines, timeout, verbose):
    """Consume NMEA until a 3D fix with valid RMC. Returns stats dict."""
    t0 = time.monotonic()
    st = {"valid_sentences": 0, "bad_checksum": 0, "fix": False, "sats": 0,
          "hdop": None, "lat": None, "lon": None, "alt_m": None, "gps_utc": None,
          "clock_minus_gps_s": None, "ttff_s": None, "fix_type": 1, "in_view": 0}
    last_print = 0
    for line in lines:
        el = time.monotonic() - t0
        if el > timeout:
            break
        if line is None:
            continue
        if line.startswith("$"):
            if not c.nmea_valid(line):
                st["bad_checksum"] += 1
                continue
            st["valid_sentences"] += 1
        msg = c.parse_nmea(line)
        if verbose and line:
            print(line)
        if not msg:
            continue
        if msg["type"] == "GGA":
            st.update(sats=msg["sats"], hdop=msg["hdop"], alt_m=msg["alt_m"])
            if msg["fix_quality"] > 0:
                st.update(lat=msg["lat"], lon=msg["lon"])
        elif msg["type"] == "GSA":
            st["fix_type"] = msg["fix_type"]
        elif msg["type"] == "GSV":
            st["in_view"] = msg["in_view"]
        elif msg["type"] == "RMC" and msg["status"] == "A" and msg["utc"]:
            st["gps_utc"] = c.iso(msg["utc"])
            # Coarse only: NMEA arrives ~0.1-0.5 s after the second. PPS gives the real figure.
            st["clock_minus_gps_s"] = round(c.utcnow().timestamp() - msg["utc"].timestamp(), 3)
            if st["ttff_s"] is None and st["fix_type"] >= 2:
                st["ttff_s"] = round(el, 1)
                st["fix"] = True
                return st
        if el - last_print >= 5:
            last_print = el
            c.log(f"t={el:5.0f}s  sentences={st['valid_sentences']}  sats_used={st['sats']}  "
                  f"in_view={st['in_view']}  fix_type={st['fix_type']}")
    return st


def main():
    cfg = c.load_config()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--device", default=cfg.get("gps", "device", fallback="/dev/serial0"))
    ap.add_argument("--baud", type=int, default=cfg.getint("gps", "baud", fallback=9600))
    ap.add_argument("--restart", choices=RESTARTS, help="send a restart command before timing")
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--watch", action="store_true", help="print raw NMEA")
    ap.add_argument("--replay", help="read NMEA from a text file instead of the port")
    a = ap.parse_args()

    max_ttff = cfg.getfloat("gps", "max_ttff_s", fallback=120)
    out = c.cfg_path(cfg, "paths", "logs", "logs") / "gps_ttff.csv"

    if a.replay:
        with open(a.replay) as f:
            st = watch((l.strip() for l in f), a.timeout, a.watch)
        c.log(f"replay result: {st}")
        return 0 if st["fix"] else 1

    fd = c.open_serial(a.device, a.baud)
    c.log(f"opened {a.device} @ {a.baud}")
    failures = 0
    for n in range(1, a.trials + 1):
        if a.restart:
            import os
            os.write(fd, c.pmtk(RESTARTS[a.restart]))
            c.log(f"trial {n}: sent {a.restart} restart ({RESTARTS[a.restart]})")
            time.sleep(1)
        st = watch(c.serial_lines(fd), a.timeout, a.watch)
        ok = st["fix"] and st["ttff_s"] is not None and st["ttff_s"] <= max_ttff
        failures += not ok
        row = {"utc": c.iso(), "trial": n, "restart": a.restart or "none",
               "ttff_s": st["ttff_s"], "pass_lt_%ds" % max_ttff: ok, "sats": st["sats"],
               "hdop": st["hdop"], "lat": st["lat"], "lon": st["lon"], "alt_m": st["alt_m"],
               "clock_minus_gps_coarse_s": st["clock_minus_gps_s"],
               "valid_sentences": st["valid_sentences"], "bad_checksum": st["bad_checksum"]}
        c.append_csv(out, row)
        if st["valid_sentences"] == 0:
            c.log("NO NMEA RECEIVED: check TX->RX wiring, baud, serial console disabled, gpsd stopped")
        elif not st["fix"]:
            c.log("Module is talking but no fix: needs open sky view (window sill is often not enough)")
        c.log(f"trial {n}: {'PASS' if ok else 'FAIL'}  TTFF={st['ttff_s']} s  sats={st['sats']}")
    c.log(f"results appended to {out}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
