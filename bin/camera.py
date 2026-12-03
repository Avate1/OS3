"""gphoto2 camera control with GPS-disciplined timestamps and USB-drop recovery (O2)."""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
from pathlib import Path

import os3common as c


class CameraError(RuntimeError):
    pass


class Camera:
    """gphoto2 command-line backend: one process per shot, downloads immediately."""
    backend = "cli"

    def __init__(self, cfg):
        self.cfg = cfg
        self.port = cfg.get("camera", "port", fallback="").strip()
        self.shutter = cfg.get("camera", "shutterspeed", fallback="").strip()
        self.bulb_s = cfg.getfloat("camera", "bulb_seconds", fallback=10)
        self.iso = cfg.get("camera", "iso", fallback="").strip()
        self.aperture = cfg.get("camera", "aperture", fallback="").strip()
        self.fmt = cfg.get("camera", "imageformat", fallback="").strip()
        self.retries = cfg.getint("camera", "capture_retries", fallback=3)

    # ----------------------------------------------------------------- low level
    def _g(self, *args, timeout=60):
        cmd = ["gphoto2"]
        if self.port:
            cmd += ["--port", self.port]
        cmd += list(args)
        r = c.run(cmd, timeout=timeout)
        if r.returncode != 0:
            raise CameraError((r.stderr or r.stdout).strip()[-500:])
        return r.stdout

    @staticmethod
    def detect() -> list[tuple[str, str]]:
        r = subprocess.run(["gphoto2", "--auto-detect"], capture_output=True, text=True, timeout=20)
        cams = []
        for line in r.stdout.splitlines()[2:]:
            m = re.match(r"(.+?)\s{2,}(usb:\S*)", line.strip())
            if m:
                cams.append((m.group(1).strip(), m.group(2)))
        return cams

    @staticmethod
    def kill_grabbers():
        # gvfs on the Pi desktop claims the camera and causes "Could not claim the USB device"
        subprocess.run(["pkill", "-f", "gvfs-gphoto2-volume-monitor"], capture_output=True)
        subprocess.run(["pkill", "-f", "gvfsd-gphoto2"], capture_output=True)

    def connected(self) -> bool:
        return bool(self.detect())

    def summary(self) -> dict:
        cams = self.detect()
        if not cams:
            return {}
        model, port = cams[0]
        info = {"model": model, "port": port}
        try:
            out = self._g("--summary", timeout=30)
            for key in ("Serial Number", "Device Version", "Manufacturer"):
                m = re.search(rf"{key}:\s*(.+)", out)
                if m:
                    info[key.lower().replace(" ", "_")] = m.group(1).strip()
        except CameraError:
            pass
        return info

    def get_config(self, name: str) -> str | None:
        try:
            out = self._g("--get-config", name, timeout=20)
        except CameraError:
            return None
        m = re.search(r"Current:\s*(.*)", out)
        return m.group(1).strip() if m else None

    def set_config(self, name: str, value: str):
        if value:
            try:
                self._g("--set-config", f"{name}={value}", timeout=20)
            except CameraError as e:
                c.log(f"warn: could not set {name}={value}: {e}")

    def apply_settings(self):
        self.set_config("iso", self.iso)
        self.set_config("aperture", self.aperture)
        self.set_config("imageformat", self.fmt)
        if self.shutter and self.shutter != "bulb":
            self.set_config("shutterspeed", self.shutter)

    def recover(self, wait_s=30) -> bool:
        """After a failure: kill grabbers, reset USB, wait for the camera to come back."""
        self.kill_grabbers()
        try:
            subprocess.run(["gphoto2", "--reset"], capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            pass
        end = time.monotonic() + wait_s
        while time.monotonic() < end:
            if self.connected():
                return True
            time.sleep(2)
        return False

    def download_pending(self):
        return []

    def close(self):
        pass

    # ----------------------------------------------------------------- capture
    def capture(self, out_dir: Path, stem: str, extra_meta: dict | None = None) -> dict:
        """Capture one exposure, download it, write <stem>.json sidecar. Returns metadata."""
        out_dir.mkdir(parents=True, exist_ok=True)
        pattern = str(out_dir / f"{stem}.%C")   # %C = camera's file extension (CR3/NEF/JPG)
        last_err = None
        for attempt in range(1, self.retries + 1):
            # Trigger first, then snapshot the clock state. time_quality() spawns two chronyc
            # processes (~6 ms on a laptop, more on a Pi), which used to delay every trigger.
            # The chrony state does not change meaningfully over one exposure. (Review finding F1)
            t_start = c.utcnow()
            try:
                if self.shutter == "bulb":
                    self._g("--set-config", "bulb=1", f"--wait-event={int(self.bulb_s)}s",
                            "--set-config", "bulb=0", "--wait-event-and-download=20s",
                            "--filename", pattern, "--force-overwrite",
                            timeout=self.bulb_s + 90)
                else:
                    self._g("--capture-image-and-download", "--filename", pattern,
                            "--force-overwrite", timeout=180)
                t_end = c.utcnow()
                tq_before = c.time_quality()
                files = sorted(p for p in out_dir.glob(f"{stem}.*") if p.suffix != ".json")
                if not files:
                    raise CameraError("capture reported success but no file downloaded")
                meta = {
                    "stem": stem,
                    "files": [p.name for p in files],
                    "bytes": {p.name: p.stat().st_size for p in files},
                    "cmd_start_utc": c.iso(t_start),
                    "cmd_end_utc": c.iso(t_end),
                    # trigger is issued at cmd start; shutter opens after camera latency
                    # (measure your camera's latency once and record it in the report)
                    "exposure_setting": self.shutter,
                    "bulb_seconds": self.bulb_s if self.shutter == "bulb" else None,
                    "iso_setting": self.iso,
                    "attempt": attempt,
                    "time_quality": tq_before,
                    **(extra_meta or {}),
                }
                c.write_json(out_dir / f"{stem}.json", meta)
                return meta
            except (CameraError, subprocess.TimeoutExpired) as e:
                last_err = e
                c.log(f"capture attempt {attempt} failed: {e}")
                self.recover()
        raise CameraError(f"capture failed after {self.retries} attempts: {last_err}")


class PyCamera(Camera):
    """python-gphoto2 backend (as in Jake's OS3_1.0.py): one persistent camera session.

    Trigger latency is much lower than the CLI, which matters for Jake's 10 s shot spacing.
    download = after_pass keeps images on the memory card during the pass and fetches them
    afterwards; download = immediate fetches each one straight away.
    Bulb mode is not supported here; use backend = cli for bulb.
    """
    backend = "python"

    def __init__(self, cfg):
        super().__init__(cfg)
        import gphoto2 as gp
        self.gp = gp
        self.cam = None
        self.download = cfg.get("camera", "download", fallback="after_pass").strip()
        self.capturetarget = cfg.get("camera", "capturetarget", fallback="Memory card").strip()
        self.pending = []

    def open(self):
        if self.cam is None:
            cam = self.gp.Camera()
            cam.init()
            self.cam = cam

    def close(self):
        if self.cam is not None:
            try:
                self.cam.exit()
            except self.gp.GPhoto2Error:
                pass
            self.cam = None

    def recover(self, wait_s=30) -> bool:
        self.close()
        self.kill_grabbers()
        end = time.monotonic() + wait_s
        while time.monotonic() < end:
            try:
                self.open()
                return True
            except self.gp.GPhoto2Error:
                time.sleep(2)
        return False

    def connected(self) -> bool:
        return bool(self.detect())

    def summary(self) -> dict:
        cams = self.detect()
        if not cams:
            return {}
        info = {"model": cams[0][0], "port": cams[0][1], "backend": self.backend}
        try:
            self.open()
            txt = str(self.cam.get_summary())
            m = re.search(r"Serial Number:\s*(.+)", txt)
            if m:
                info["serial_number"] = m.group(1).strip()
        except self.gp.GPhoto2Error:
            pass
        return info

    def set_config(self, name: str, value: str):
        if not value:
            return
        try:
            self.open()
            config = self.cam.get_config()
            widget = config.get_child_by_name(name)
            widget.set_value(value)
            self.cam.set_config(config)
        except self.gp.GPhoto2Error as e:
            c.log(f"warn: could not set {name}={value}: {e}")

    def get_config(self, name: str):
        try:
            self.open()
            return str(self.cam.get_config().get_child_by_name(name).get_value())
        except self.gp.GPhoto2Error:
            return None

    def apply_settings(self):
        if self.download == "after_pass":
            self.set_config("capturetarget", self.capturetarget)   # card, not volatile RAM
        super().apply_settings()

    def _fetch(self, folder, name, target: Path):
        f = self.cam.file_get(folder, name, self.gp.GP_FILE_TYPE_NORMAL)
        f.save(str(target))

    def capture(self, out_dir: Path, stem: str, extra_meta: dict | None = None) -> dict:
        out_dir.mkdir(parents=True, exist_ok=True)
        last_err = None
        for attempt in range(1, self.retries + 1):
            t_start = c.utcnow()          # trigger first, clock snapshot after (finding F1)
            m0 = time.monotonic()
            try:
                self.open()
                path = self.cam.capture(self.gp.GP_CAPTURE_IMAGE)
                t_end = c.utcnow()
                tq = c.time_quality()
                meta = {
                    "stem": stem, "camera_file": f"{path.folder}/{path.name}", "files": [], "bytes": {},
                    "cmd_start_utc": c.iso(t_start), "cmd_end_utc": c.iso(t_end),
                    "capture_call_s": round(time.monotonic() - m0, 3),
                    "exposure_setting": self.shutter, "iso_setting": self.iso,
                    "aperture_setting": self.aperture, "backend": self.backend,
                    "attempt": attempt, "time_quality": tq, **(extra_meta or {}),
                }
                target = out_dir / f"{stem}{Path(path.name).suffix}"
                if self.download == "immediate":
                    self._fetch(path.folder, path.name, target)
                    meta["files"] = [target.name]
                    meta["bytes"] = {target.name: target.stat().st_size}
                else:
                    self.pending.append((path.folder, path.name, target, out_dir / f"{stem}.json"))
                c.write_json(out_dir / f"{stem}.json", meta)
                return meta
            except self.gp.GPhoto2Error as e:
                last_err = e
                c.log(f"capture attempt {attempt} failed: {e}")
                self.recover()
        raise CameraError(f"capture failed after {self.retries} attempts: {last_err}")

    def download_pending(self) -> list[str]:
        """Fetch images left on the card during a pass and update their JSON sidecars."""
        done, failed = [], []
        for folder, name, target, meta_path in self.pending:
            try:
                self.open()
                self._fetch(folder, name, target)
                meta = json.loads(meta_path.read_text())
                meta["files"] = [target.name]
                meta["bytes"] = {target.name: target.stat().st_size}
                meta["downloaded_utc"] = c.iso()
                c.write_json(meta_path, meta)
                done.append(target.name)
            except (self.gp.GPhoto2Error, OSError) as e:
                c.log(f"download of {folder}/{name} failed: {e}")
                failed.append((folder, name, target, meta_path))
        self.pending = failed     # retried on the next call
        c.log(f"downloaded {len(done)} images, {len(failed)} still on card")
        return done


def make_camera(cfg) -> Camera:
    backend = cfg.get("camera", "backend", fallback="auto").strip()
    if backend in ("auto", "python"):
        try:
            import gphoto2  # noqa: F401
            return PyCamera(cfg)
        except ImportError:
            if backend == "python":
                raise CameraError("python-gphoto2 not installed: sudo apt install python3-gphoto2")
    return Camera(cfg)


def stem_for(t=None, tag="") -> str:
    t = t or c.utcnow()
    s = t.strftime("OS3_%Y%m%dT%H%M%S") + f"{t.microsecond // 1000:03d}Z"
    return f"{s}_{re.sub(r'[^A-Za-z0-9_-]+', '-', tag)}" if tag else s
