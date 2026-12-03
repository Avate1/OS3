#!/usr/bin/env python3
"""Power management: sleep the station between nights and trim idle power draw.

  python3 bin/power.py status            # supply/throttle state, RTC, next planned wake
  sudo python3 bin/power.py tune         # idle savings: LEDs off, Bluetooth off, ondemand governor
  sudo python3 bin/power.py sleep        # after a run: set RTC wake alarm, then power off
  python3 bin/power.py sleep --dry-run   # show what it would do

How the station wakes up again ([power] mode):
  rtc      Raspberry Pi 5 built-in RTC (fit the ML-2020 battery). Needs, once:
             sudo rpi-eeprom-config --edit   ->  POWER_OFF_ON_HALT=1  (and WAKE_ON_GPIO=0 for lowest draw)
           The Pi then draws ~0.01 W while off and boots itself at the wake time.
  command  any external power board (Witty Pi, Sleepy Pi, a smart relay...). wake_cmd gets
           {epoch} and {iso} substituted, e.g.  wake_cmd = /home/pi/wittypi/set_startup.sh {epoch}
  none     never powers off (default; safe for bench testing).

On wake, os3-pipeline.timer's OnBootSec starts the night's run, which waits for PPS lock,
generates the schedule and observes. ExecStopPost on os3-pipeline then calls `power.py sleep`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import shlex
import subprocess
from pathlib import Path

import os3common as c

RTC = Path("/sys/class/rtc/rtc0")


def parse_hhmm(s: str) -> dt.time:
    h, m = s.strip().split(":")[:2]
    return dt.time(int(h), int(m), tzinfo=dt.timezone.utc)


def next_wake(now: dt.datetime, wake_utc: str, boot_margin_s: float, min_sleep_h: float) -> dt.datetime | None:
    """Next daily wake time (UTC) minus boot margin. None if the sleep would be too short to bother."""
    t = parse_hhmm(wake_utc)
    cand = dt.datetime.combine(now.date(), t) - dt.timedelta(seconds=boot_margin_s)
    if cand <= now:
        cand += dt.timedelta(days=1)
    if (cand - now).total_seconds() < min_sleep_h * 3600:
        return None
    return cand


def someone_logged_in() -> bool:
    try:
        out = subprocess.run(["who"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return bool(out.strip())


def other_os3_jobs_active() -> list[str]:
    busy = []
    for u in ("os3-uploader.service",):
        r = subprocess.run(["systemctl", "is-active", u], capture_output=True, text=True)
        if r.stdout.strip() in ("active", "activating"):
            busy.append(u)
    return busy


def set_rtc_alarm(when: dt.datetime):
    alarm = RTC / "wakealarm"
    if not alarm.exists():
        raise SystemExit("no RTC wake alarm at /sys/class/rtc/rtc0 (Pi 4 has no RTC: use mode=command)")
    alarm.write_text("0\n")                               # clear any old alarm first
    alarm.write_text(f"{int(when.timestamp())}\n")


def cmd_status(cfg):
    import telemetry
    raw, flags = telemetry.throttled()
    print(f"throttled      {raw}  {', '.join(flags) or 'ok'}")
    print(f"input voltage  {telemetry.pmic_input_v()} V (Pi 5 only)")
    print(f"cpu temp       {telemetry.cpu_temp_c()} °C")
    print(f"rtc present    {RTC.exists()}")
    if (RTC / "wakealarm").exists():
        v = (RTC / "wakealarm").read_text().strip()
        print(f"wake alarm     {c.iso(dt.datetime.fromtimestamp(int(v), dt.timezone.utc)) if v else 'none'}")
    w = next_wake(c.utcnow(), cfg.get("power", "wake_utc", fallback="15:45"),
                  cfg.getfloat("power", "boot_margin_s", fallback=600), 0)
    print(f"mode           {cfg.get('power', 'mode', fallback='none')}   next planned wake {c.iso(w)}")


def cmd_tune(cfg, dry: bool):
    """Small, reversible idle savings (all undone by a reboot)."""
    acts = []
    if cfg.getboolean("power", "leds_off", fallback=True):
        for led in ("ACT", "PWR", "led0", "led1"):
            p = Path(f"/sys/class/leds/{led}")
            if p.exists():
                acts.append((f"{led} LED off", lambda p=p: ((p / "trigger").write_text("none"),
                                                             (p / "brightness").write_text("0"))))
    if cfg.getboolean("power", "bluetooth_off", fallback=True):
        acts.append(("bluetooth off", lambda: subprocess.run(["rfkill", "block", "bluetooth"])))
    gov = cfg.get("power", "cpu_governor", fallback="ondemand").strip()
    if gov:
        for f in Path("/sys/devices/system/cpu").glob("cpu[0-9]*/cpufreq/scaling_governor"):
            acts.append((f"{f.parts[-3]} governor={gov}", lambda f=f: f.write_text(gov)))
    for name, fn in acts:
        if dry:
            c.log(f"[dry-run] {name}")
            continue
        try:
            fn()
            c.log(name)
        except OSError as e:
            c.log(f"{name} failed: {e}")


def cmd_sleep(cfg, dry: bool, force: bool):
    import os
    mode = cfg.get("power", "mode", fallback="none").strip().lower()
    logs = c.cfg_path(cfg, "paths", "logs", "logs")
    result = os.environ.get("SERVICE_RESULT")              # set when run as ExecStopPost
    degraded = os.environ.get("EXIT_STATUS") == "3"         # night finished, some shots failed: no restart
    if result and result != "success" and not degraded and not force:
        # systemd will restart the pipeline (Restart=on-failure): don't cut the power under it
        c.log(f"pipeline result={result}; staying awake for the restart")
        return 0
    now = c.utcnow()
    wake = next_wake(now, cfg.get("power", "wake_utc", fallback="15:45"),
                     cfg.getfloat("power", "boot_margin_s", fallback=600),
                     cfg.getfloat("power", "min_sleep_h", fallback=2))
    reason = None
    if mode == "none":
        reason = "mode=none"
    elif wake is None:
        reason = "next wake too soon"
    elif not force and someone_logged_in():
        reason = "a user is logged in"
    elif not force and (busy := other_os3_jobs_active()):
        reason = f"busy: {', '.join(busy)}"
    row = {"utc": c.iso(now), "mode": mode, "wake_utc": c.iso(wake) if wake else "",
           "action": "stay_awake" if reason else ("dry_run" if dry else "poweroff"), "reason": reason or ""}
    c.append_csv(logs / "power.csv", row)
    if reason:
        c.log(f"not sleeping: {reason}")
        return 0
    c.log(f"sleeping until {c.iso(wake)} ({(wake - now).total_seconds() / 3600:.1f} h) via {mode}")
    if dry:
        return 0
    try:
        import notify
        notify.send(f"Station powering off until {c.iso(wake)}", "Planned sleep after the night's run.", cfg)
    except Exception:
        pass
    if mode == "rtc":
        set_rtc_alarm(wake)
    elif mode == "command":
        tmpl = cfg.get("power", "wake_cmd", fallback="").strip()
        if not tmpl:
            raise SystemExit("[power] mode=command needs wake_cmd")
        cmd = tmpl.format(epoch=int(wake.timestamp()), iso=c.iso(wake))
        r = subprocess.run(shlex.split(cmd), capture_output=True, text=True)
        if r.returncode != 0:
            c.log(f"wake_cmd failed ({r.returncode}): {r.stderr.strip()[-300:]}; NOT powering off")
            return 1
    else:
        raise SystemExit(f"unknown [power] mode {mode}")
    subprocess.run(["sync"])
    subprocess.Popen(["systemctl", "poweroff"])            # returns immediately; systemd takes over
    return 0


def main():
    cfg = c.load_config()
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["status", "tune", "sleep"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="sleep even if a user is logged in")
    a = ap.parse_args()
    if a.action == "status":
        cmd_status(cfg)
        return 0
    if a.action == "tune":
        cmd_tune(cfg, a.dry_run)
        return 0
    return cmd_sleep(cfg, a.dry_run, a.force)


if __name__ == "__main__":
    raise SystemExit(main())
