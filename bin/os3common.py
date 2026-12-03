"""Shared helpers for OS3: config, logging, NMEA parsing, serial I/O, chrony queries.

Standard library only, so nothing needs pip-installing on the Pi.
"""
from __future__ import annotations

import configparser
import csv
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("OS3_ROOT", Path(__file__).resolve().parent.parent))
DEFAULT_CONFIG = ROOT / "config" / "os3.conf"


# --------------------------------------------------------------------------- config
def load_config(path: str | os.PathLike | None = None) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser(interpolation=None)
    p = Path(path or os.environ.get("OS3_CONFIG", DEFAULT_CONFIG))
    if p.exists():
        cfg.read(p)
    return cfg


def cfg_path(cfg, section, key, default) -> Path:
    v = cfg.get(section, key, fallback=default)
    p = Path(v).expanduser()
    return p if p.is_absolute() else ROOT / p


# --------------------------------------------------------------------------- logging
def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime | None = None) -> str:
    return (t or utcnow()).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def log(msg: str) -> None:
    # journald captures stdout when run under systemd
    print(f"{iso()} {msg}", flush=True)


def append_csv(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row.keys()))
        if new:
            w.writeheader()
        w.writerow(row)


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str))
    tmp.replace(path)


# --------------------------------------------------------------------------- NMEA
def nmea_checksum(body: str) -> str:
    c = 0
    for ch in body:
        c ^= ord(ch)
    return f"{c:02X}"


def nmea_valid(sentence: str) -> bool:
    s = sentence.strip()
    if not s.startswith("$") or "*" not in s:
        return False
    body, _, cs = s[1:].partition("*")
    return nmea_checksum(body) == cs[:2].upper()


def pmtk(cmd: str) -> bytes:
    """Build a PMTK command for the MTK3339 chip on the Adafruit 746, e.g. pmtk('PMTK103')."""
    return f"${cmd}*{nmea_checksum(cmd)}\r\n".encode()


def _latlon(v: str, hemi: str):
    if not v:
        return None
    deg_len = 2 if hemi in "NS" else 3
    d = float(v[:deg_len]) + float(v[deg_len:]) / 60.0
    return -d if hemi in "SW" else d


def parse_nmea(sentence: str) -> dict | None:
    """Parse GGA / RMC / GSA / GSV. Returns dict with 'type' or None if invalid/unsupported."""
    s = sentence.strip()
    if not nmea_valid(s):
        return None
    f = s[1:].split("*")[0].split(",")
    tag = f[0][2:]  # GPGGA -> GGA, GNRMC -> RMC
    try:
        if tag == "GGA":
            return {
                "type": "GGA",
                "time": f[1],
                "lat": _latlon(f[2], f[3]),
                "lon": _latlon(f[4], f[5]),
                "fix_quality": int(f[6] or 0),
                "sats": int(f[7] or 0),
                "hdop": float(f[8]) if f[8] else None,
                "alt_m": float(f[9]) if f[9] else None,
            }
        if tag == "RMC":
            t = None
            if f[1] and f[9] and len(f[9]) == 6:
                hh, mm, ss = int(f[1][0:2]), int(f[1][2:4]), float(f[1][4:])
                day, mon, yy = int(f[9][0:2]), int(f[9][2:4]), 2000 + int(f[9][4:6])
                t = dt.datetime(yy, mon, day, hh, mm, int(ss),
                                int(round((ss % 1) * 1e6)), tzinfo=dt.timezone.utc)
            return {
                "type": "RMC",
                "status": f[2],  # A = valid, V = void
                "utc": t,
                "lat": _latlon(f[3], f[4]),
                "lon": _latlon(f[5], f[6]),
            }
        if tag == "GSA":
            return {"type": "GSA", "fix_type": int(f[2] or 1)}  # 1 none, 2 2D, 3 3D
        if tag == "GSV":
            return {"type": "GSV", "in_view": int(f[3] or 0)}
    except (ValueError, IndexError):
        return None
    return {"type": tag}


# --------------------------------------------------------------------------- serial
def open_serial(dev: str, baud: int = 9600) -> int:
    """Open a serial port raw using termios (no pyserial needed). Returns fd."""
    import termios

    fd = os.open(dev, os.O_RDWR | os.O_NOCTTY)
    attrs = termios.tcgetattr(fd)
    speed = getattr(termios, f"B{baud}")
    attrs[0] = 0                                   # iflag
    attrs[1] = 0                                   # oflag
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL  # cflag
    attrs[3] = 0                                   # lflag
    attrs[4] = speed
    attrs[5] = speed
    attrs[6][termios.VMIN] = 0
    attrs[6][termios.VTIME] = 10                   # 1 s read timeout
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)
    return fd


def serial_lines(fd: int):
    buf = b""
    while True:
        chunk = os.read(fd, 256)
        if not chunk:
            yield None  # timeout tick, lets callers check elapsed time
            continue
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            yield line.decode("ascii", "replace").strip()


# --------------------------------------------------------------------------- chrony
def chrony_tracking() -> dict:
    """Return chronyc tracking as a dict (machine-readable -c output)."""
    try:
        out = subprocess.run(["chronyc", "-c", "tracking"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return {}
    p = out.split(",")
    if len(p) < 14:
        return {}
    return {
        "ref_id": p[1],  # e.g. PPS
        "stratum": int(p[2]),
        "system_offset_s": float(p[4]),   # current correction: + means clock is slow
        "last_offset_s": float(p[5]),
        "rms_offset_s": float(p[6]),
        "freq_ppm": float(p[7]),
        "root_delay_s": float(p[10]),
        "root_dispersion_s": float(p[11]),
        "leap": p[13],
    }


def chrony_sources() -> list[dict]:
    try:
        out = subprocess.run(["chronyc", "-c", "sources"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows = []
    for line in out.splitlines():
        p = line.split(",")
        if len(p) >= 10:
            rows.append({"mode": p[0], "state": p[1], "name": p[2], "stratum": p[3],
                         "reach": p[5], "offset_s": float(p[8]), "error_s": float(p[9])})
    return rows


def time_quality() -> dict:
    """Snapshot of timing state to embed in every image's metadata."""
    tr = chrony_tracking()
    src = chrony_sources()
    selected = next((s["name"] for s in src if s["state"] == "*"), None)
    err = None
    if tr:
        err = abs(tr["system_offset_s"]) + tr["root_dispersion_s"] + tr["root_delay_s"] / 2
    return {
        "selected_source": selected,
        "ref_id": tr.get("ref_id"),
        "system_offset_s": tr.get("system_offset_s"),
        "rms_offset_s": tr.get("rms_offset_s"),
        "max_error_bound_s": err,
        "pps_locked": selected == "PPS",
    }


def run(cmd, timeout=None, **kw) -> subprocess.CompletedProcess:
    log("$ " + (cmd if isinstance(cmd, str) else " ".join(map(str, cmd))))
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                          shell=isinstance(cmd, str), **kw)


def die(msg: str, code: int = 1):
    log("ERROR " + msg)
    sys.exit(code)
