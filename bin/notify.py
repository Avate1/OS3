#!/usr/bin/env python3
"""Email reports and alerts over SMTP (STARTTLS or SSL). Standard library only.

The SMTP password is never stored in the repo: it is read from the OS3_SMTP_PASSWORD
environment variable, which systemd loads from /etc/os3/secrets.env (chmod 600).

  python3 bin/notify.py --test           # send a test email
  python3 bin/notify.py --run-report     # summary of the latest run (os3-pipeline ExecStopPost)
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import smtplib
import socket
import ssl
import time
from email.message import EmailMessage
from pathlib import Path

import os3common as c


def _recipients(cfg) -> list[str]:
    return [x.strip() for x in cfg.get("notify", "to", fallback="").split(",") if x.strip()]


def send(subject: str, body: str, cfg, attachments: list[Path] | None = None) -> bool:
    if not cfg.getboolean("notify", "enabled", fallback=False):
        c.log(f"[notify disabled] {subject}")
        return False
    host = cfg.get("notify", "smtp_host", fallback="").strip()
    port = cfg.getint("notify", "smtp_port", fallback=587)
    user = cfg.get("notify", "smtp_user", fallback="").strip()
    sender = cfg.get("notify", "from", fallback=user).strip() or user
    to = _recipients(cfg)
    password = os.environ.get("OS3_SMTP_PASSWORD", "")
    if not (host and to and sender):
        c.log("notify: smtp_host / from / to not configured")
        return False
    msg = EmailMessage()
    msg["Subject"] = f"[OS3 {socket.gethostname()}] {subject}"
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg.set_content(body)
    for p in attachments or []:
        if p.exists() and p.stat().st_size < 5_000_000:
            msg.add_attachment(p.read_bytes(), maintype="text", subtype="csv", filename=p.name)
    ctx = ssl.create_default_context()
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=30)
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            server.starttls(context=ctx)
        with server:
            if user:
                server.login(user, password)
            server.send_message(msg)
    except (OSError, smtplib.SMTPException) as e:
        c.log(f"notify: send failed: {e}")
        # keep it so the next successful send can mention it
        try:
            logs = c.cfg_path(cfg, "paths", "logs", "logs")
            c.append_csv(logs / "notify_failed.csv", {"utc": c.iso(), "subject": subject, "error": str(e)[:200]})
        except OSError:
            pass
        return False
    c.log(f"notify: sent '{subject}' to {', '.join(to)}")
    return True


def send_alert(title: str, problems: list[str], cfg, key: str = "alert") -> bool:
    """Rate-limited alert: the same key is emailed at most once per [notify] alert_repeat_h."""
    logs = c.cfg_path(cfg, "paths", "logs", "logs")
    state_p = logs / ".alert_state.json"
    try:
        state = json.loads(state_p.read_text())
    except (OSError, ValueError):
        state = {}
    repeat_s = cfg.getfloat("notify", "alert_repeat_h", fallback=6) * 3600
    if time.time() - state.get(key, 0) < repeat_s:
        return False
    ok = send(f"ALERT: {title}", "\n".join(f"- {p}" for p in problems), cfg)
    if ok:
        state[key] = time.time()
        c.write_json(state_p, state)
    return ok


def _last_row(path: Path) -> dict | None:
    if not path.exists():
        return None
    with open(path, newline="") as f:
        rows = list(csv.DictReader(f))
    return rows[-1] if rows else None


def run_report_text(cfg) -> tuple[str, str, list[Path]]:
    logs = c.cfg_path(cfg, "paths", "logs", "logs")
    run = _last_row(logs / "runs.csv")
    result = os.environ.get("SERVICE_RESULT")          # set by systemd for ExecStopPost
    exit_status = os.environ.get("EXIT_STATUS")
    lines, attach = [], []
    failed = result not in (None, "success") and exit_status != "3"   # 3 = completed, degraded
    tail = ""
    plog = logs / "pipeline.log"
    if failed and plog.exists():
        last = plog.read_text(errors="replace").splitlines()[-25:]
        tail = "\n\nLast lines of pipeline.log:\n" + "\n".join(last)
    if run is None:
        return ("Run report: pipeline FAILED" if failed else "Run report: no runs logged",
                "logs/runs.csv is empty." + tail, [])
    if failed:
        lines.append(f"PIPELINE FAILED (result={result}, exit={exit_status}); the run below may be an earlier one.")
    targets, ok = int(run.get("targets") or 0), int(run.get("targets_ok") or 0)
    status = "OK" if not failed and run.get("shots_fail") in ("0", 0) else "PROBLEMS"
    subject = f"Run {run['run_id']}: {ok}/{targets} targets, {run.get('shots_ok')} shots ok [{status}]"
    lines.append(f"Run:      {run['run_id']}")
    lines.append(f"Ended:    {run.get('end_utc')}")
    lines.append(f"Mount:    {run.get('mount')}   PPS locked at start: {run.get('start_pps_locked')}")
    lines.append(f"Targets:  {ok}/{targets} complete   shots ok {run.get('shots_ok')}, failed {run.get('shots_fail')}")
    if result:
        lines.append(f"systemd:  result={result} exit={exit_status}")

    obs_p = logs / "observations.csv"
    if obs_p.exists():
        with open(obs_p, newline="") as f:
            obs = [r for r in csv.DictReader(f) if r.get("run_id") == run["run_id"]]
        if obs:
            lates = [abs(float(r["trigger_late_s"])) for r in obs if r.get("trigger_late_s")]
            if lates:
                lines.append(f"Trigger lateness: max {max(lates):.3f} s, mean {sum(lates) / len(lates):.3f} s")
            errs = sorted({r["error"] for r in obs if r.get("error")})
            if errs:
                lines.append("Errors:")
                lines += [f"  - {e}" for e in errs[:10]]
            run_csv = logs / f"observations_{run['run_id']}.csv"
            with open(run_csv, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(obs[0].keys()))
                w.writeheader()
                w.writerows(obs)
            attach.append(run_csv)

    tel_p = logs / "telemetry_latest.json"
    if tel_p.exists():
        try:
            t = json.loads(tel_p.read_text())
            lines.append("")
            lines.append(f"Station:  CPU {t.get('cpu_temp_c')} °C, disk free {t.get('disk_free_gb')} GB, "
                         f"images pending upload {t.get('images_pending')}, throttle {t.get('throttle_flags') or 'none'}")
            lines.append(f"Timing:   source {t.get('time_source')}, offset {t.get('clock_offset_s')} s, "
                         f"GPS sats used {t.get('sats_used')}")
            for pr in t.get("problems", []):
                lines.append(f"  ! {pr}")
        except ValueError:
            pass
    url = cfg.get("upload", "gallery_url", fallback="").strip()
    if url:
        lines.append(f"\nGallery: {url}")
    if tail:
        lines.append(tail)
    nf = logs / "notify_failed.csv"
    if nf.exists():
        lines.append(f"\n(note: {sum(1 for _ in open(nf)) - 1} earlier emails failed to send, see {nf.name})")
    return subject, "\n".join(lines), attach


def main():
    cfg = c.load_config()
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--test", action="store_true")
    g.add_argument("--run-report", action="store_true")
    a = ap.parse_args()
    if a.test:
        return 0 if send("Test email", "OS3 email notifications are working.", cfg) else 1
    subject, body, attach = run_report_text(cfg)
    # report every run, or only problems
    if cfg.getboolean("notify", "only_on_problems", fallback=False) and "[OK]" in subject:
        c.log("notify: run OK, only_on_problems set, not sending")
        return 0
    send(subject, body, cfg, attach)
    return 0          # never fail the service because email failed


if __name__ == "__main__":
    raise SystemExit(main())
