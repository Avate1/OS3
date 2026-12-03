#!/usr/bin/env python3
"""Station telemetry: health snapshot of the Pi, timing, GPS, storage and power.

Appends one row to logs/telemetry.csv and writes logs/telemetry_latest.json (which the email
report and the gallery can read). Run every 5 min by os3-telemetry.timer.

  python3 bin/telemetry.py            # one snapshot
  python3 bin/telemetry.py --print    # also print it as JSON
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import os3common as c

# vcgencmd get_throttled bits (Raspberry Pi firmware)
THROTTLE_BITS = {
    0: "under_voltage_now", 1: "freq_capped_now", 2: "throttled_now", 3: "soft_temp_limit_now",
    16: "under_voltage_seen", 17: "freq_capped_seen", 18: "throttled_seen", 19: "soft_temp_limit_seen",
}


def decode_throttled(value: int) -> list[str]:
    return [name for bit, name in THROTTLE_BITS.items() if value & (1 << bit)]


def _cmd(args, timeout=5) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def cpu_temp_c() -> float | None:
    p = Path("/sys/class/thermal/thermal_zone0/temp")
    try:
        return round(int(p.read_text()) / 1000, 1)
    except (OSError, ValueError):
        return None


def throttled() -> tuple[str | None, list[str]]:
    out = _cmd(["vcgencmd", "get_throttled"])          # "throttled=0x50000"
    if "=" not in out:
        return None, []
    raw = out.split("=", 1)[1]
    try:
        return raw, decode_throttled(int(raw, 16))
    except ValueError:
        return raw, []


def pmic_input_v() -> float | None:
    """Pi 5 only: 5 V input rail measured by the PMIC (shows a weak supply / long cable)."""
    out = _cmd(["vcgencmd", "pmic_read_adc", "EXT5V_V"])  # "EXT5V_V volt(24)=5.13428000V"
    if "=" in out:
        try:
            return round(float(out.rsplit("=", 1)[1].rstrip("V")), 3)
        except ValueError:
            pass
    return None


def meminfo() -> dict:
    d = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            d[k] = int(v.split()[0])                        # kB
    except (OSError, ValueError):
        return {}
    return {"mem_used_pct": round(100 * (1 - d.get("MemAvailable", 0) / d["MemTotal"]), 1)} if d.get("MemTotal") else {}


def gps_fix(timeout_s: float = 3.0) -> dict:
    """Ask gpsd for one TPV/SKY report (doesn't touch the serial port, so safe while running)."""
    import socket
    out = {}
    try:
        with socket.create_connection(("127.0.0.1", 2947), timeout=timeout_s) as s:
            s.sendall(b'?WATCH={"enable":true,"json":true}\n')
            s.settimeout(timeout_s)
            buf, t0 = b"", time.monotonic()
            while time.monotonic() - t0 < timeout_s and not ("mode" in out and "sats_used" in out):
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        m = json.loads(line)
                    except ValueError:
                        continue
                    if m.get("class") == "TPV":
                        out.update(gps_mode=m.get("mode"), lat=m.get("lat"), lon=m.get("lon"), alt_m=m.get("altHAE", m.get("alt")))
                        out["mode"] = True
                    elif m.get("class") == "SKY" and "satellites" in m:
                        out["sats_used"] = sum(1 for x in m["satellites"] if x.get("used"))
                        out["sats_seen"] = len(m["satellites"])
    except OSError:
        return {}
    out.pop("mode", None)
    return out


def snapshot(cfg) -> dict:
    root = c.ROOT
    images = c.cfg_path(cfg, "paths", "images", "images")
    du = shutil.disk_usage(images if images.exists() else root)
    thr_raw, thr_flags = throttled()
    tq = c.time_quality()
    try:
        load1 = os.getloadavg()[0]
    except (OSError, AttributeError):
        load1 = None
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except OSError:
        uptime = None
    pending = sum(1 for _ in images.rglob("*.json")) if images.exists() else 0
    row = {
        "utc": c.iso(),
        "uptime_s": uptime,
        "cpu_temp_c": cpu_temp_c(),
        "load1": load1,
        **meminfo(),
        "disk_free_gb": round(du.free / 1e9, 2),
        "disk_used_pct": round(100 * du.used / du.total, 1),
        "images_pending": pending,
        "throttled": thr_raw,
        "throttle_flags": "|".join(thr_flags),
        "input_v": pmic_input_v(),
        "pps_locked": tq.get("pps_locked"),
        "time_source": tq.get("selected_source"),
        "clock_offset_s": tq.get("system_offset_s"),
        "clock_error_bound_s": tq.get("max_error_bound_s"),
        **gps_fix(),
        "pipeline_active": _cmd(["systemctl", "is-active", "os3-pipeline.service"]) or None,
    }
    return row


def health_problems(row: dict, cfg) -> list[str]:
    """Things worth an email alert. Thresholds live in [telemetry]."""
    p = []
    if row.get("cpu_temp_c") is not None and row["cpu_temp_c"] > cfg.getfloat("telemetry", "max_cpu_temp_c", fallback=75):
        p.append(f"CPU temperature {row['cpu_temp_c']} °C")
    if row.get("disk_free_gb") is not None and row["disk_free_gb"] < cfg.getfloat("telemetry", "min_disk_free_gb", fallback=2):
        p.append(f"only {row['disk_free_gb']} GB disk free")
    if "under_voltage_now" in (row.get("throttle_flags") or ""):
        p.append("under-voltage right now (check PSU / cable)")
    return p


def main():
    cfg = c.load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--print", action="store_true")
    a = ap.parse_args()
    logs = c.cfg_path(cfg, "paths", "logs", "logs")
    row = snapshot(cfg)
    fields = ["utc", "uptime_s", "cpu_temp_c", "load1", "mem_used_pct", "disk_free_gb", "disk_used_pct",
              "images_pending", "throttled", "throttle_flags", "input_v", "pps_locked", "time_source",
              "clock_offset_s", "clock_error_bound_s", "gps_mode", "sats_used", "sats_seen", "lat", "lon",
              "alt_m", "pipeline_active"]
    c.append_csv(logs / "telemetry.csv", {k: row.get(k, "") for k in fields})   # fixed columns
    row["problems"] = health_problems(row, cfg)
    c.write_json(logs / "telemetry_latest.json", row)
    if a.print:
        print(json.dumps(row, indent=2, default=str))
    if row["problems"] and cfg.getboolean("notify", "alert_on_health", fallback=True):
        try:
            import notify
            notify.send_alert("Station health", row["problems"], cfg, key="health")
        except Exception as e:  # never let alerting break telemetry
            c.log(f"alert failed: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
