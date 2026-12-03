"""Mount control using Jake Heath's OS3 v1.0 motor driver (os3_v1.0-main/motor.py).

Jake's OS3_1.0.py is one long script that homes the mount and then tracks motor
positions in memory. This class runs the same steps (pin map, limit-switch
calibration, calcRotation, threaded pan/tilt moves, LEDs, park position) as a reusable
object so the pipeline can keep one mount session for the whole night.
His files are not modified.

Modes ([mount] mode in os3.conf):
  jake  - real hardware via RPi.GPIO
  mock  - Jake's code with a fake GPIO and no step delays (runs on any PC)
"""
from __future__ import annotations

import math
import os
import sys
import threading
import time
import types
from pathlib import Path

import os3common as c

# ---- constants copied from OS3_1.0.py (Heath, 2024) ----
PAN_BELT_RATIO = 35.27
TILT_BELT_RATIO = 17.5
TILT_0_ANGLE = 468.79
PAN_PINS = [33, 31, 37, 35, 29, 3, 5]     # DIR, STEP, M0, M1, nENBL, SW1, SW2 (BOARD numbering)
TILT_PINS = [19, 21, 13, 15, 23, 7, 11]
YELLOW_LED, RED_LED, LED_FREQ = 40, 38, 15
# Jake's values for skipCalibration (measured on the real mount)
SKIP_PAN_TOTAL, SKIP_TILT_TOTAL = 60210, 47491
SKIP_TILT_MAX, SKIP_TILT_MIN = 4167, -43324


class MountError(RuntimeError):
    pass


def is_raspberry_pi() -> bool:
    try:
        return "raspberry pi" in Path("/proc/device-tree/model").read_text(errors="ignore").lower()
    except OSError:
        return False


class Mount:
    def __init__(self, cfg, force_mock: bool = False):
        self.cfg = cfg
        self.mode = "mock" if force_mock else cfg.get("mount", "mode", fallback="jake").strip()
        self.jake_dir = c.cfg_path(cfg, "mount", "jake_dir", "os3_v1.0-main")
        self.speed = cfg.getfloat("mount", "speed_rpm", fallback=60)
        self.skip_cal = cfg.getboolean("mount", "skip_calibration", fallback=False) or self.mode == "mock"
        self.tilt_axis_deg = cfg.getfloat("mount", "mount_tilt_deg", fallback=-40)
        self.park_az = cfg.getfloat("mount", "park_az", fallback=0)
        self.park_el = cfg.getfloat("mount", "park_el", fallback=-40)
        self._load_driver()

    # ------------------------------------------------------------------ setup
    def _load_driver(self):
        if not (self.jake_dir / "motor.py").exists():
            raise MountError(f"Jake's motor.py not found in {self.jake_dir} ([mount] jake_dir)")
        if self.mode == "jake":
            try:
                import RPi.GPIO  # noqa: F401
            except ImportError:
                if is_raspberry_pi():
                    raise MountError("RPi.GPIO not installed: sudo apt install python3-rpi.gpio")
                c.log("WARNING: not running on a Raspberry Pi -> using MOCK mount (no motors move)")
                self.mode = "mock"
                self.skip_cal = True
        if self.mode == "mock":
            import fake_gpio
            rpi = types.ModuleType("RPi")
            rpi.GPIO = fake_gpio
            sys.modules["RPi"] = rpi
            sys.modules["RPi.GPIO"] = fake_gpio
        sys.path.insert(0, str(self.jake_dir))
        cwd = os.getcwd()
        os.chdir(self.jake_dir)          # motor.py opens 'ramp.csv' relative to cwd on import
        try:
            import motor as motor_mod
        finally:
            os.chdir(cwd)
        if self.mode == "mock":
            motor_mod.time = types.SimpleNamespace(sleep=lambda s: None)  # no step delays
        self.m = motor_mod
        self.gpio = motor_mod.gpio

    def start(self):
        """GPIO setup + Jake's calibration routine. Call once per night."""
        g = self.gpio
        g.setwarnings(False)
        g.setmode(g.BOARD)
        self.pan = self.m.motor(PAN_PINS)
        self.tilt = self.m.motor(TILT_PINS)
        self.pan.motorInit()
        self.tilt.motorInit()
        g.setup(YELLOW_LED, g.OUT)
        g.setup(RED_LED, g.OUT)
        g.output(YELLOW_LED, g.LOW)
        g.output(RED_LED, g.LOW)
        self.lock = threading.Lock()
        self.pulse = g.PWM(YELLOW_LED, LED_FREQ)
        self._calibrate()
        c.log(f"mount ready ({self.mode}): pan pos={self.pan.position} tilt pos={self.tilt.position} "
              f"pan total={self.pan.totalSteps} tilt total={self.tilt.totalSteps}")

    def _calibrate(self):
        pan, tilt, lock, s = self.pan, self.tilt, self.lock, self.speed
        if self.skip_cal:
            c.log("mount calibration skipped (Jake's measured step counts used)")
            pan.totalSteps, pan.maxStep, pan.minStep = SKIP_PAN_TOTAL, SKIP_PAN_TOTAL / 2, -SKIP_PAN_TOTAL / 2
            tilt.totalSteps, tilt.maxStep, tilt.minStep = SKIP_TILT_TOTAL, SKIP_TILT_MAX, SKIP_TILT_MIN
            return
        cal_file = self.jake_dir / "calibration.csv"
        self.pulse.ChangeFrequency(LED_FREQ)
        self.pulse.start(50)
        try:
            if cal_file.exists():
                for line in cal_file.read_text().splitlines():
                    parts = [p.strip() for p in line.split(",")]
                    if len(parts) == 2 and parts[0] == "pan":
                        pan.totalSteps = int(parts[1])
                    elif len(parts) == 2 and parts[0] == "tilt":
                        tilt.totalSteps = int(parts[1])
                c.log(f"loaded {cal_file.name}: pan={pan.totalSteps} tilt={tilt.totalSteps}")
                c.log("homing pan to limit switch")
                pan.calibrate(lock)
                pan.run(0, (pan.totalSteps / 2) * (1.8 / pan.uSteps), s, lock, True)
                c.log("homing tilt to limit switch")
                tilt.calibrate(lock)
            else:
                c.log("no calibration.csv: full calibration (measuring travel between switches)")
                pan.fullCalibrate(lock)
                pan.run(0, (pan.totalSteps / 2) * (1.8 / pan.uSteps), s, lock, True)
                tilt.fullCalibrate(lock)
                cal_file.write_text(f"pan,{pan.totalSteps}\ntilt,{tilt.totalSteps}")
            tilt.position = TILT_0_ANGLE / (1.8 / tilt.uSteps)
            tilt.maxStep = tilt.position
            # Jake's full-calibration branch assigned this to maxStep by mistake; minStep is intended
            tilt.minStep = tilt.position - tilt.totalSteps
            tilt.run(0, TILT_0_ANGLE, s, lock, True)
        finally:
            self.pulse.stop()

    # ------------------------------------------------------------------ geometry
    def calc_rotation(self, azimuth: float, elevation: float):
        """Jake's calcRotation: topocentric az/el -> motor rotations (degrees of motor shaft)."""
        pan, tilt = self.pan, self.tilt
        rot = math.radians(self.tilt_axis_deg)
        az, el = math.radians(azimuth), math.radians(elevation)
        pe, pn, pu = math.sin(az) * math.cos(el), math.cos(az) * math.cos(el), math.sin(el)
        rpe = pe
        rpn = pn * math.cos(rot) + pu * math.sin(rot)
        rpu = -pn * math.sin(rot) + pu * math.cos(rot)
        m_az = math.degrees(math.atan2(rpe, rpn))
        m_el = math.degrees(math.asin(max(-1.0, min(1.0, rpu))))

        deg = lambda steps, mot, ratio: steps * (1.8 / mot.uSteps) / ratio  # noqa: E731
        cur_pan = deg(pan.position, pan, PAN_BELT_RATIO)
        cur_tilt = deg(tilt.position, tilt, TILT_BELT_RATIO)
        pan_max, pan_min = deg(pan.maxStep, pan, PAN_BELT_RATIO), deg(pan.minStep, pan, PAN_BELT_RATIO)
        tilt_max, tilt_min = deg(tilt.maxStep, tilt, TILT_BELT_RATIO), deg(tilt.minStep, tilt, TILT_BELT_RATIO)

        if m_az > pan_max:
            m_az, m_el = m_az - 180, 180 - m_el
        elif m_az < pan_min:
            m_az, m_el = m_az + 180, 180 - m_el
        m_el = -m_el

        ok = True
        if pan_min < m_az < pan_max:
            pan_rot = PAN_BELT_RATIO * (m_az - cur_pan)
        else:
            pan_rot, ok = 0.0, False
        if tilt_min < m_el < tilt_max:
            tilt_rot = TILT_BELT_RATIO * (m_el - cur_tilt)
        else:
            tilt_rot, ok = 0.0, False
        return ok, pan_rot, tilt_rot

    # ------------------------------------------------------------------ motion
    def _move(self, pan_rot, tilt_rot):
        self.pulse.ChangeFrequency(LED_FREQ)
        self.pulse.start(50)
        try:
            t1 = threading.Thread(target=self.pan.run,
                                  args=(1 if pan_rot >= 0 else 0, abs(pan_rot), self.speed, self.lock))
            t2 = threading.Thread(target=self.tilt.run,
                                  args=(1 if tilt_rot >= 0 else 0, abs(tilt_rot), self.speed, self.lock))
            t1.start()
            time.sleep(0.2)          # same stagger as Jake's code
            t2.start()
            t1.join()
            t2.join()
        finally:
            self.pulse.stop()

    def slew(self, az: float, el: float) -> dict:
        ok, pan_rot, tilt_rot = self.calc_rotation(az, el)
        state = {"az": az, "el": el, "reachable": ok, "pan_rot_deg": round(pan_rot, 3),
                 "tilt_rot_deg": round(tilt_rot, 3)}
        if not ok:
            self.red(True)
            raise MountError(f"target az={az} el={el} outside mount limits")
        self._move(pan_rot, tilt_rot)
        state.update(pan_pos=self.pan.position, tilt_pos=self.tilt.position)
        c.log(f"slewed to az={az} el={el}: {state}")
        return state

    def park(self):
        ok, pan_rot, tilt_rot = self.calc_rotation(self.park_az, self.park_el)
        c.log(f"parking (az={self.park_az}, el={self.park_el})")
        self._move(pan_rot, tilt_rot)

    def yellow(self, on: bool):
        self.gpio.output(YELLOW_LED, self.gpio.HIGH if on else self.gpio.LOW)

    def red(self, on: bool):
        self.gpio.output(RED_LED, self.gpio.HIGH if on else self.gpio.LOW)

    def close(self):
        try:
            for mot in (self.pan, self.tilt):
                self.gpio.output(mot.enable, self.gpio.HIGH)   # de-energise drivers
            self.yellow(False)
        except AttributeError:
            pass
