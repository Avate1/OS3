"""Offline tests (no GPS/camera needed):  python3 -m unittest discover -s tests -v"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
import os3common as c  # noqa: E402
import os3_pipeline as p  # noqa: E402
import pps_test  # noqa: E402
import uploader  # noqa: E402


class NMEA(unittest.TestCase):
    def test_checksum_and_pmtk(self):
        self.assertEqual(c.pmtk("PMTK103"), b"$PMTK103*30\r\n")   # documented cold-start cmd
        self.assertEqual(c.pmtk("PMTK101"), b"$PMTK101*32\r\n")
        self.assertFalse(c.nmea_valid("$GPGGA,1,2,3*00"))

    def test_sample_log(self):
        msgs = [c.parse_nmea(l) for l in (ROOT / "tests/sample_nmea.txt").read_text().splitlines()]
        self.assertTrue(all(msgs))
        gga = msgs[4]
        self.assertEqual(gga["fix_quality"], 1)
        self.assertEqual(gga["sats"], 7)
        self.assertAlmostEqual(gga["lat"], 51.2425, places=3)   # Guildford-ish
        self.assertAlmostEqual(gga["lon"], -0.5916, places=3)
        rmc = msgs[6]
        self.assertEqual(rmc["status"], "A")
        self.assertEqual(rmc["utc"], dt.datetime(2026, 11, 20, 12, 35, 20, tzinfo=dt.timezone.utc))
        self.assertEqual(msgs[2]["status"], "V")


class PPS(unittest.TestCase):
    def test_frac_error(self):
        self.assertAlmostEqual(pps_test.frac_error("1700000000.000012345"), 12.345e-6, places=12)
        self.assertAlmostEqual(pps_test.frac_error("1700000000.999950000"), -50e-6, places=12)


class Schedule(unittest.TestCase):
    def _cfg(self, **kw):
        cfg = c.load_config("/nonexistent")
        cfg.add_section("schedule")
        for k, v in kw.items():
            cfg.set("schedule", k, v)
        return cfg

    def test_auto_column_and_formats(self):
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f:
            f.write("Satellite,Culmination_Time,Az,El\nISS,2026-11-20 18:01:02,180,45\n"
                    "HST,2026-11-20T17:00:00Z,90,30\nBAD,notatime,0,0\n")
        rows = p.load_schedule(Path(f.name), self._cfg(time_column="auto"))
        self.assertEqual([r["Satellite"] for r in rows], ["HST", "ISS"])  # sorted, bad row skipped
        self.assertEqual(rows[1]["_utc"].hour, 18)
        env = p.row_env(rows[1])
        self.assertEqual(float(env["OS3_AZ"]), 180.0)
        self.assertEqual(env["OS3_CULMINATION_TIME"], "2026-11-20 18:01:02")
        self.assertEqual(p.target_name(rows[1]), "ISS")
        os.unlink(f.name)


class Gallery(unittest.TestCase):
    def test_gallery(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d) / "2026-11-20"
            d.mkdir()
            (d / "OS3_x.jpg").write_bytes(b"\xff\xd8fake")
            (d / "OS3_x.json").write_text(json.dumps({"files": ["OS3_x.jpg"], "target": "ISS",
                "cmd_start_utc": "2026-11-20T18:00:00Z",
                "time_quality": {"pps_locked": True, "system_offset_s": 2e-6}}))
            self.assertEqual(uploader.build_gallery(d.parent), 1)
            self.assertIn("ISS", (d.parent / "index.html").read_text())
            m = uploader.build_manifest(d / "OS3_x.json")
            self.assertEqual(len(m["checksums_sha256"]["OS3_x.jpg"]), 64)


class JakeIntegration(unittest.TestCase):
    def _cfg(self):
        cfg = c.load_config(ROOT / "config" / "os3.conf")
        return cfg

    def test_morbin_schedule_format(self):
        import subprocess
        out = subprocess.run([sys.executable, str(ROOT / "bin/make_test_schedule.py"), "--n", "3",
                              "--seed", "2"], capture_output=True, text=True).stdout
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f:
            f.write(out)
        rows = p.load_schedule(Path(f.name), self._cfg())
        os.unlink(f.name)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["_name"], "TEST-01")
        self.assertEqual(rows[0]["_id"], "90000")
        self.assertIsInstance(rows[0]["_az"], float)
        self.assertEqual(rows[0]["_utc"].tzinfo, dt.timezone.utc)
        # Jake's own scheduleManager accepts the same file
        sys.path.insert(0, str(ROOT / "os3_v1.0-main"))
        from scheduleManager import Schedule
        with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False) as f:
            f.write(out)
        sch = Schedule()
        self.assertTrue(sch.open(f.name))
        os.unlink(f.name)

    def test_mount_mock_matches_jake_geometry(self):
        from mount import Mount, MountError
        m = Mount(self._cfg(), force_mock=True)
        m.start()
        ok, pan_rot, tilt_rot = m.calc_rotation(180, 45)
        self.assertTrue(ok)
        self.assertAlmostEqual(pan_rot, 0.0, places=3)
        self.assertAlmostEqual(tilt_rot, -3062.5, places=1)   # worked by hand from calcRotation
        st = m.slew(90, 60)
        self.assertEqual(st["pan_pos"], m.pan.position)
        self.assertNotEqual(m.pan.position, 0)
        m.park()
        m.close()


class FakeGP:
    """Minimal python-gphoto2 stand-in to exercise PyCamera."""
    GP_CAPTURE_IMAGE = 0
    GP_FILE_TYPE_NORMAL = 1

    class GPhoto2Error(Exception):
        pass

    class _Path:
        def __init__(self, n):
            self.folder, self.name = "/store_00020001/DCIM/100CANON", f"IMG_{n:04d}.CR3"

    class _File:
        def save(self, target):
            Path(target).write_bytes(b"RAWDATA")

    class Camera:
        n = 0
        fail_next = False

        def init(self):
            pass

        def exit(self):
            pass

        def capture(self, kind):
            if FakeGP.Camera.fail_next:
                FakeGP.Camera.fail_next = False
                raise FakeGP.GPhoto2Error("USB drop")
            FakeGP.Camera.n += 1
            return FakeGP._Path(FakeGP.Camera.n)

        def file_get(self, folder, name, kind):
            return FakeGP._File()


class PyCameraTest(unittest.TestCase):
    def test_deferred_download_and_retry(self):
        import camera
        sys.modules["gphoto2"] = FakeGP
        try:
            cfg = c.load_config(ROOT / "config" / "os3.conf")
            cam = camera.make_camera(cfg)
            self.assertEqual(cam.backend, "python")
            cam.detect = lambda: [("Canon EOS R10", "usb:001,004")]
            cam.kill_grabbers = lambda: None
            with tempfile.TemporaryDirectory() as d:
                d = Path(d)
                FakeGP.Camera.fail_next = True                # first attempt fails -> recover -> retry
                m = cam.capture(d, "OS3_a")
                self.assertEqual(m["attempt"], 2)
                self.assertEqual(m["files"], [])                # still on the card
                cam.capture(d, "OS3_b")
                self.assertEqual(len(cam.download_pending()), 2)
                meta = json.loads((d / "OS3_a.json").read_text())
                self.assertEqual(meta["files"], ["OS3_a.CR3"])
                self.assertTrue((d / "OS3_a.CR3").exists())
                self.assertEqual(cam.pending, [])
        finally:
            del sys.modules["gphoto2"]


class Automation(unittest.TestCase):
    """Telemetry, power, auto-schedule, notify and HTTPS upload (no network or hardware)."""

    def _cfg(self, text=""):
        import configparser
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read_string(text)
        return cfg

    def test_throttled_bits(self):
        import telemetry
        self.assertEqual(telemetry.decode_throttled(0x50005),
                         ["under_voltage_now", "throttled_now", "under_voltage_seen", "throttled_seen"])
        self.assertEqual(telemetry.decode_throttled(0), [])

    def test_health_problems(self):
        import telemetry
        cfg = self._cfg("[telemetry]\nmax_cpu_temp_c=70\nmin_disk_free_gb=5\n")
        p = telemetry.health_problems({"cpu_temp_c": 80, "disk_free_gb": 1,
                                       "throttle_flags": "under_voltage_now"}, cfg)
        self.assertEqual(len(p), 3)

    def test_next_wake(self):
        import power
        utc = dt.timezone.utc
        now = dt.datetime(2026, 12, 2, 5, 0, tzinfo=utc)          # after the night's run
        w = power.next_wake(now, "16:00", 900, 2)
        self.assertEqual(w, dt.datetime(2026, 12, 2, 15, 45, tzinfo=utc))
        late = dt.datetime(2026, 12, 2, 17, 0, tzinfo=utc)         # past today's wake -> tomorrow
        self.assertEqual(power.next_wake(late, "16:00", 900, 2).day, 3)
        soon = dt.datetime(2026, 12, 2, 15, 0, tzinfo=utc)         # 45 min away: not worth it
        self.assertIsNone(power.next_wake(soon, "16:00", 900, 2))

    def test_power_sleep_respects_failed_run(self):
        import power
        with tempfile.TemporaryDirectory() as d:
            cfg = self._cfg(f"[paths]\nlogs={d}\n[power]\nmode=rtc\n")
            os.environ["SERVICE_RESULT"] = "exit-code"
            try:
                self.assertEqual(power.cmd_sleep(cfg, dry=True, force=False), 0)
            finally:
                del os.environ["SERVICE_RESULT"]
            self.assertFalse((Path(d) / "power.csv").exists())     # did nothing at all
            cfg = self._cfg(f"[paths]\nlogs={d}\n[power]\nmode=none\n")
            power.cmd_sleep(cfg, dry=True, force=False)
            self.assertIn("mode=none", (Path(d) / "power.csv").read_text())

    def test_autoschedule_select_and_roundtrip(self):
        import make_schedule as ms
        t = dt.datetime(2026, 12, 1, 18, 0, tzinfo=dt.timezone.utc)
        mk = lambda name, mins, el: {"Sat Name": name, "Catalog No": 1, "Culmination AZ (deg)": 100,
                                     "Culmination EL (deg)": el, "Culmination Date": (t + dt.timedelta(minutes=mins)).strftime(ms.FMT),
                                     "_t": t + dt.timedelta(minutes=mins), "_el": el}
        cands = [mk("A", 0, 40), mk("B", 2, 80), mk("C", 10, 35), mk("D", 11, 31)]
        chosen = ms.select(cands, min_gap_s=220, max_targets=10)
        self.assertEqual([r["Sat Name"] for r in chosen], ["B", "C"])   # B beats A (higher), C beats D
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "schedule.csv"
            ms.write_csv(chosen, out)
            rows = p.load_schedule(out, self._cfg())                    # pipeline reads it unchanged
            self.assertEqual([r["_name"] for r in rows], ["B", "C"])
            self.assertEqual(rows[0]["_el"], 80.0)

    def test_run_report(self):
        import notify
        with tempfile.TemporaryDirectory() as d:
            logs = Path(d)
            c.append_csv(logs / "runs.csv", {"run_id": "R1", "end_utc": "x", "mount": "jake", "targets": 2,
                                             "targets_ok": 1, "shots_ok": 5, "shots_fail": 5, "start_pps_locked": True})
            for late in (0.012, -0.004):
                c.append_csv(logs / "observations.csv", {"run_id": "R1", "trigger_late_s": late, "error": ""})
            c.append_csv(logs / "observations.csv", {"run_id": "R1", "trigger_late_s": "", "error": "camera timeout"})
            subject, body, attach = notify.run_report_text(self._cfg(f"[paths]\nlogs={d}\n"))
            self.assertIn("1/2 targets", subject)
            self.assertIn("PROBLEMS", subject)
            self.assertIn("camera timeout", body)
            self.assertIn("max 0.012 s", body)
            self.assertEqual(len(attach), 1)

    def test_https_target(self):
        cfg = self._cfg("[upload]\nhttps_url=https://cloud.example.org/remote.php/dav/files/os3/\nhttps_user=os3\n")
        os.environ["OS3_UPLOAD_PASSWORD"] = "pw"
        try:
            t = uploader.HttpsTarget(cfg)
        finally:
            del os.environ["OS3_UPLOAD_PASSWORD"]
        self.assertEqual(t.url("2026-12-01/ISS (ZARYA)_p10.jpg"),
                         "https://cloud.example.org/remote.php/dav/files/os3/2026-12-01/ISS%20%28ZARYA%29_p10.jpg")
        self.assertTrue(t.auth.startswith("Basic "))
        with self.assertRaises(SystemExit):
            uploader.HttpsTarget(self._cfg("[upload]\nhttps_url=http://insecure.example.org\n"))


class DesignReviewFixes(unittest.TestCase):
    """Regression tests for the December 2026 design-review findings F1-F5."""

    def test_f1_trigger_not_delayed_by_clock_snapshot(self):
        import camera
        import time as _t
        sys.modules["gphoto2"] = FakeGP
        real_tq = c.time_quality
        try:
            cfg = c.load_config(ROOT / "config" / "os3.conf")
            cam = camera.make_camera(cfg)
            cam.detect = lambda: [("Canon EOS R10", "usb:001,004")]
            cam.kill_grabbers = lambda: None

            def slow_tq():                         # stand-in for a slow chronyc on a Pi
                _t.sleep(0.2)
                return {"pps_locked": True, "system_offset_s": 1e-6}
            c.time_quality = slow_tq
            with tempfile.TemporaryDirectory() as d:
                t_call = c.utcnow()
                m = cam.capture(Path(d), "OS3_f1")
            start = dt.datetime.fromisoformat(m["cmd_start_utc"].replace("Z", "+00:00"))
            self.assertLess((start - t_call).total_seconds(), 0.1)   # trigger is not held back
            self.assertTrue(m["time_quality"]["pps_locked"])        # snapshot still recorded
        finally:
            c.time_quality = real_tq
            del sys.modules["gphoto2"]

    def _shot(self, d: Path, stem: str, with_image: bool, files=True):
        if with_image:
            (d / f"{stem}.jpg").write_bytes(b"\xff\xd8x")
        (d / f"{stem}.json").write_text(json.dumps({"files": [f"{stem}.jpg"] if files else [],
                                                    "target": "T", "cmd_start_utc": "2026-12-01T18:00:00Z"}))

    def test_f3_sidecar_without_image_is_not_published(self):
        with tempfile.TemporaryDirectory() as d:
            night = Path(d) / "2026-12-01"
            night.mkdir()
            self._shot(night, "done", with_image=True)
            self._shot(night, "on_card", with_image=False, files=False)   # after_pass, not downloaded
            self._shot(night, "missing", with_image=False)                # listed but absent
            self.assertEqual([m.stem for m in uploader.pending(Path(d))], ["done"])

    def test_f2_local_only_keeps_files_pending(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "config").mkdir()
            (d / "config" / "os3.conf").write_text(
                f"[paths]\nimages={d / 'images'}\nuploaded={d / 'uploaded'}\nlogs={d / 'logs'}\n")
            night = d / "images" / "2026-12-01"
            night.mkdir(parents=True)
            self._shot(night, "a", with_image=True)
            env = {**os.environ, "OS3_CONFIG": str(d / "config" / "os3.conf")}
            r = subprocess.run([sys.executable, str(ROOT / "bin" / "uploader.py"), "--local-only"],
                               env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue((night / "a.jpg").exists())                       # still pending
            self.assertTrue((d / "uploaded" / "2026-12-01" / "a.jpg").exists())  # previewed
            self.assertIn("T", (d / "uploaded" / "index.html").read_text())

    def test_f5_degraded_night_may_power_down(self):
        import power
        with tempfile.TemporaryDirectory() as d:
            cfg = self._cfg = __import__("configparser").ConfigParser(interpolation=None)
            cfg.read_string(f"[paths]\nlogs={d}\n[power]\nmode=none\n")
            os.environ.update(SERVICE_RESULT="exit-code", EXIT_STATUS="3")
            try:
                power.cmd_sleep(cfg, dry=True, force=False)
            finally:
                del os.environ["SERVICE_RESULT"], os.environ["EXIT_STATUS"]
            # it went past the "stay awake for the restart" guard and reached the mode check
            self.assertIn("mode=none", (Path(d) / "power.csv").read_text())
        self.assertEqual(p.EXIT_DEGRADED, 3)
        unit = (ROOT / "services" / "os3-pipeline.service").read_text()
        self.assertIn(f"RestartPreventExitStatus={p.EXIT_DEGRADED}", unit)


if __name__ == "__main__":
    unittest.main()
