#!/usr/bin/env python3
"""Build tonight's schedule.csv automatically: query CelesTrak for current TLEs, predict passes
over the station with Skyfield, keep the ones that are dark-sky, sunlit and high enough,
and write them in Morbin's scheduler format (so os3_pipeline.py reads it unchanged).

Used as the pipeline's scheduler hook:   [pipeline] scheduler_cmd = python3 bin/make_schedule.py
A schedule on the USB stick still wins (Jake's behaviour), so this only runs when there isn't one.

  pip install skyfield                     # once, on the Pi
  python3 bin/make_schedule.py --print     # preview without overwriting schedule.csv
  python3 bin/make_schedule.py --out logs/auto_schedule.csv --hours 12

CelesTrak asks clients not to download the same data more than once every 2 hours, so the
TLE file is cached in cache/ and only refreshed when older than [autoschedule] tle_cache_h.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import time
import urllib.request
from pathlib import Path

import os3common as c

MORBIN_COLUMNS = ["Sat Name", "Catalog No", "Rise Date", "Rise AZ (deg)", "Rise EL (deg)", "Set Date",
                  "Set AZ (deg)", "Set EL (deg)", "Duration (s)", "Max Range (km)", "Culmination AZ (deg)",
                  "Culmination EL (deg)", "Culmination Range (km)", "Culmination Date"]
CELESTRAK = "https://celestrak.org/NORAD/elements/gp.php?GROUP={group}&FORMAT=tle"
FMT = "%Y-%m-%d %H:%M:%S"


def fetch_tles(group: str, cache_dir: Path, max_age_h: float) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"tle_{group}.txt"
    if path.exists() and time.time() - path.stat().st_mtime < max_age_h * 3600:
        c.log(f"using cached TLEs {path.name} ({(time.time() - path.stat().st_mtime) / 3600:.1f} h old)")
        return path
    url = CELESTRAK.format(group=group)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "OS3-station/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
        if b"1 " not in data[:400]:
            raise OSError(f"unexpected response: {data[:120]!r}")
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        n_tles = data.count(b"\n") // 3
        c.log(f"downloaded {n_tles} TLEs from CelesTrak group '{group}'")
    except OSError as e:
        if not path.exists():
            raise SystemExit(f"TLE download failed and no cache: {e}")
        c.log(f"TLE download failed ({e}); using stale cache")
    return path


def site_location(cfg) -> tuple[float, float, float]:
    lat = cfg.get("site", "lat", fallback="gps").strip()
    if lat.lower() == "gps":
        # last GPS fix recorded by telemetry.py
        t = c.cfg_path(cfg, "paths", "logs", "logs") / "telemetry_latest.json"
        try:
            d = json.loads(t.read_text())
            if d.get("lat") is not None:
                return float(d["lat"]), float(d["lon"]), float(d.get("alt_m") or 0)
        except (OSError, ValueError):
            pass
        c.log("no GPS position yet; falling back to [site] fallback_lat/lon")
        return (cfg.getfloat("site", "fallback_lat", fallback=51.2427),
                cfg.getfloat("site", "fallback_lon", fallback=-0.5891),
                cfg.getfloat("site", "fallback_alt_m", fallback=70))
    return float(lat), cfg.getfloat("site", "lon"), cfg.getfloat("site", "alt_m", fallback=0)


def select(candidates: list[dict], min_gap_s: float, max_targets: int) -> list[dict]:
    """Greedy: highest culmination first, keep if it doesn't clash with an already chosen pass.
    min_gap_s covers slew lead + imaging sequence, so the mount has time to move between targets."""
    chosen: list[dict] = []
    for cand in sorted(candidates, key=lambda r: -r["_el"]):
        if all(abs((cand["_t"] - ch["_t"]).total_seconds()) >= min_gap_s for ch in chosen):
            chosen.append(cand)
            if len(chosen) >= max_targets:
                break
    return sorted(chosen, key=lambda r: r["_t"])


def predict(tle_path: Path, cfg, hours: float, start: dt.datetime) -> list[dict]:
    from skyfield.api import Loader, wgs84
    from skyfield.iokit import parse_tle_file

    cache = c.ROOT / "cache"
    ld = Loader(str(cache), verbose=False)
    ts = ld.timescale()
    eph = ld("de421.bsp")                      # ~17 MB, downloaded once
    earth, sun = eph["earth"], eph["sun"]
    lat, lon, alt = site_location(cfg)
    site = wgs84.latlon(lat, lon, elevation_m=alt)
    min_el = cfg.getfloat("autoschedule", "min_el_deg", fallback=30)
    sun_max = cfg.getfloat("autoschedule", "sun_max_alt_deg", fallback=-12)
    need_sunlit = cfg.getboolean("autoschedule", "require_sunlit", fallback=True)
    t0 = ts.from_datetime(start)
    t1 = ts.from_datetime(start + dt.timedelta(hours=hours))
    c.log(f"predicting passes {start:%Y-%m-%d %H:%M} +{hours} h at {lat:.4f},{lon:.4f}, el>={min_el}°")

    with open(tle_path, "rb") as f:
        sats = list(parse_tle_file(f, ts))
    out = []
    for sat in sats:
        times, events = sat.find_events(site, t0, t1, altitude_degrees=min_el)
        rise = None
        for ti, ev in zip(times, events):
            if ev == 0:
                rise = ti
            elif ev == 1:
                culm = ti
            elif ev == 2 and rise is not None:
                diff = sat - site
                el_c, az_c, d_c = diff.at(culm).altaz()
                el_r, az_r, d_r = diff.at(rise).altaz()
                el_s, az_s, d_s = diff.at(ti).altaz()
                sun_alt = (earth + site).at(culm).observe(sun).apparent().altaz()[0].degrees
                if sun_alt > sun_max:
                    rise = None
                    continue
                if need_sunlit and not sat.at(culm).is_sunlit(eph):
                    rise = None
                    continue
                tc = culm.utc_datetime().replace(microsecond=0)
                out.append({
                    "Sat Name": sat.name.strip(), "Catalog No": sat.model.satnum,
                    "Rise Date": rise.utc_datetime().strftime(FMT), "Rise AZ (deg)": round(az_r.degrees, 2),
                    "Rise EL (deg)": round(el_r.degrees, 2), "Set Date": ti.utc_datetime().strftime(FMT),
                    "Set AZ (deg)": round(az_s.degrees, 2), "Set EL (deg)": round(el_s.degrees, 2),
                    "Duration (s)": round((ti - rise) * 86400),
                    "Max Range (km)": round(max(d_r.km, d_s.km), 1),
                    "Culmination AZ (deg)": round(az_c.degrees, 2), "Culmination EL (deg)": round(el_c.degrees, 2),
                    "Culmination Range (km)": round(d_c.km, 1), "Culmination Date": tc.strftime(FMT),
                    "_t": tc, "_el": el_c.degrees})
                rise = None
    return out


def write_csv(rows: list[dict], path: Path | None) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=MORBIN_COLUMNS, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    text = buf.getvalue()
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text)
        tmp.replace(path)
    return text


def main():
    cfg = c.load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", help="output path (default: [paths] schedule)")
    ap.add_argument("--hours", type=float, default=cfg.getfloat("autoschedule", "window_h", fallback=16))
    ap.add_argument("--print", action="store_true", help="print, don't write schedule.csv")
    ap.add_argument("--ignore-usb", action="store_true")
    a = ap.parse_args()

    usb = cfg.get("schedule", "usb_schedule", fallback="").strip()
    if not a.ignore_usb and not a.print and usb and Path(usb).exists() and Path(usb).stat().st_size > 0:
        c.log(f"USB schedule {usb} present; not generating one")
        return 0

    group = cfg.get("autoschedule", "celestrak_group", fallback="visual").strip()
    tle = fetch_tles(group, c.ROOT / "cache", cfg.getfloat("autoschedule", "tle_cache_h", fallback=6))
    lead = cfg.getfloat("schedule", "slew_lead_s", fallback=120)
    start = c.utcnow() + dt.timedelta(seconds=lead + 60)
    cands = predict(tle, cfg, a.hours, start)
    offs = [float(x) for x in cfg.get("camera", "sequence_offsets_s", fallback="-20,-10,0,10,20").split(",")]
    gap_raw = cfg.get("autoschedule", "min_gap_s", fallback="").strip()
    min_gap = float(gap_raw) if gap_raw else lead + (max(offs) - min(offs)) + 60
    rows = select(cands, min_gap, cfg.getint("autoschedule", "max_targets", fallback=20))
    c.log(f"{len(cands)} visible passes found, {len(rows)} selected (min gap {min_gap:.0f} s)")

    out = None if a.print else Path(a.out) if a.out else c.cfg_path(cfg, "paths", "schedule", "schedule.csv")
    text = write_csv(rows, out)
    if a.print:
        print(text)
    else:
        c.log(f"wrote {out}")
        if cfg.getboolean("autoschedule", "email_plan", fallback=False) and out is not None:
            import notify
            first = rows[0]["Culmination Date"] if rows else "-"
            notify.send(f"Tonight's plan: {len(rows)} targets (first {first} UTC)",
                        text if len(rows) < 60 else f"{len(rows)} targets, see attachment", cfg, [out])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
