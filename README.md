# OS3
Optical space surveillance system: GPS/PPS timing, gphoto2 camera control, systemd automation and image publishing.

Builds on Heath (mount), Morbin (scheduler) and Qureshi (calibration).
Jake Heath's OS3 v1.0 control software is included unmodified in `os3_v1.0-main/`. `bin/mount.py`
drives his `motor.py` (same pins, limit-switch homing, `calcRotation`, LEDs and park position), and
`bin/os3_pipeline.py` runs his observing sequence: slew at T−120 s, then 5 shots at −20/−10/0/+10/+20 s.

What changes compared with running `OS3_1.0.py` directly:
| Jake's v1.0 | Now |
|---|---|
| clock from NTP/manual, naive local `timestamp()` | GPS/PPS-disciplined UTC; the run waits for PPS lock |
| `input()` prompts if no camera | unattended: retries, USB reset, logs and carries on |
| busy-wait loops | sleeps until each exact shot time; how late each trigger fired is logged |
| starts from `.bashrc` with auto-login | systemd services, no login needed |
| CSV log of filenames | per-shot JSON sidecar + `observations.csv` (timing quality, mount state) |
| images stay on camera card | downloaded after each pass, then uploaded |

The Qureshi star calibration is still an optional hook (`calibrate_cmd`) until that code is added.

```
bin/        gps_bench_test.py  pps_test.py  time_check.py        O1 timing
            camera.py  camera_soak_test.py  capture_now.py       O2 camera
            os3_pipeline.py  boot_ready.py  make_test_schedule.py O3/O5 automation
            uploader.py                                           O4 publishing
            make_schedule.py  notify.py  power.py  telemetry.py   automation add-ons
config/     os3.conf (all settings)  chrony-os3.conf
services/   systemd units (installed by setup/install_services.sh)
setup/      setup_gps_pps.sh  install_services.sh
tests/      offline tests + sample NMEA     python3 -m unittest discover -s tests -v
logs/       every test writes CSV here (copy these into Appendix F)
images/ uploaded/ schedule.csv
```

## Upgrading from the mock pipeline
| Old mock | Replaced by |
|---|---|
| `bin/main_sequence.py` | `bin/os3_pipeline.py` (real GPS gate, schedule, hooks, retries) |
| `bin/capture.py` | `bin/camera.py` + `bin/capture_now.py` (real gphoto2) |
| `bin/upload.py` | `bin/uploader.py` (rsync over SSH, checksums, gallery) |
| `os3-camera.service`, `os3-upload.service` | `os3-pipeline.*`, `os3-ready.service`, `os3-uploader.*` |

The old files are kept for the report's development history. `setup/install_services.sh` disables the old services.
On the Pi the repo is expected at `/home/pi/os3_software` (any path works; the installer uses wherever it's run from).

## Testing Jake's mount code on a laptop (no hardware)
```bash
python3 bin/mount_test.py --mock                    # home + 4 slews + park, using fake GPIO
python3 bin/make_test_schedule.py --n 3 --every 180 --start-in 150 --out schedule.csv
python3 bin/os3_pipeline.py --dry-run               # whole night sequence: mock mount, no camera
```
This works on Windows too (run from the repo folder with `python`).

## Testing the real mount (on the Pi)
⚠ `os3_v1.0-main/calibration.csv` holds `pan,5678 / tilt,5432`, which look like placeholder values.
Jake's measured travel was about 60210 / 47491 steps. Delete the file so the first real run does a
full limit-switch calibration and writes correct values:
```bash
rm os3_v1.0-main/calibration.csv
python3 bin/mount_test.py                           # homes, slews 4 positions, parks -> logs/mount_test.csv
python3 bin/os3_pipeline.py --no-camera             # real mount, schedule, no camera
```

## Wiring: Adafruit 746 to the Raspberry Pi

| GPS pin | Pi pin | Note |
|---|---|---|
| VIN | 1 (3.3 V) or 2 (5 V) | module has its own regulator |
| GND | 6 | |
| TX | 10 (GPIO15, RXD) | GPS TX goes to Pi RX |
| RX | 8 (GPIO14, TXD) | |
| PPS | 12 (GPIO18) | only pulses once the GPS has a fix |

The red FIX LED blinks once a second while searching. Once it has a fix, it blinks every 15 s.

## Step 1: GPS on its own (you can do this now)

Without a fix you can still prove the wiring, the baud rate and the NMEA parsing:
```bash
sudo bash setup/setup_gps_pps.sh && sudo reboot
sudo systemctl stop gpsd.socket gpsd          # free the port for the raw test
python3 bin/gps_bench_test.py --watch         # NMEA lines scrolling = wiring OK
```
No laptop or Pi wired up yet? Use a USB-TTL adapter: `--device /dev/ttyUSB0`.
Indoors, TTFF and PPS will not work. Put the antenna at an open window, or better, go outside.

## Step 2: O1 evidence (target: mid-January)
```bash
python3 bin/gps_bench_test.py --restart cold --trials 5   # TTFF < 120 s  -> logs/gps_ttff.csv
sudo systemctl start gpsd
chronyc sources -v                                         # want "*" next to PPS
python3 bin/pps_test.py --seconds 3600                     # clock error per pulse -> logs/pps_error.csv
python3 bin/time_check.py --log 3600                       # chrony offset over time -> logs/time_tracking.csv
```
Pass criterion: |clock error| < 0.1 s. With PPS you should see microseconds.
After a few hours, set the NMEA `offset` in `/etc/chrony/conf.d/os3-gps.conf` to the mean shown by
`chronyc sourcestats`, then restart chrony.

## Step 3: O2 camera (target: end of February)
```bash
gphoto2 --auto-detect
python3 bin/capture_now.py                 # one shot + JSON sidecar with timing quality
python3 bin/camera_soak_test.py --label CanonR10    # 100 shots / 1 h -> logs/camera_soak_*.csv
```
With python-gphoto2 installed, the camera keeps one session open like Jake's code. Shots stay on the
memory card during a pass and download afterwards (`download = after_pass`). The soak test always downloads each shot straight away.
Run the soak test for each candidate camera (R10, D5200, A7). `logs/camera_soak_summary.csv` then becomes your comparison table.
Set `shutterspeed` and `iso` in `config/os3.conf`. Use `shutterspeed = bulb` and `bulb_seconds` for long exposures.

## Step 4: O3 automation (target: mid-March)
1. The mount (Jake) and the schedule format (Morbin's `Sat Name … Culmination Date`) are already wired in.
   Optional: set `scheduler_cmd` / `calibrate_cmd` in `[pipeline]` once Morbin's or Qureshi's scripts are on the Pi.
2. Schedules from the USB stick at `/mnt/usb/schedule.csv` are picked up automatically, as in Jake's v1.0.
3. Test it:
```bash
python3 bin/os3_pipeline.py --dry-run                     # no hardware moves
python3 bin/make_test_schedule.py --n 10 --every 180 --start-in 300 --out schedule.csv
sudo bash setup/install_services.sh
sudo reboot                                               # no login
cat logs/boot_ready.csv logs/observations.csv logs/runs.csv
```
Targets: `boot_to_ready_s < 300`, and `runs.csv` showing `targets_ok` = 10 (each target = 5 shots in `observations.csv`).

## Step 5: O4 uploader (optional)
```bash
ssh-keygen -t ed25519 -f ~/.ssh/os3_upload_ed25519 -N ""
ssh-copy-id -i ~/.ssh/os3_upload_ed25519.pub USER@APPROVED_HOST
# set [upload] enabled=true, remote=USER@HOST:/path
python3 bin/uploader.py --local-only    # builds uploaded/index.html gallery, no server needed
sudo bash setup/install_services.sh --upload
```

## Step 6: O5 end to end
Put a real schedule in `schedule.csv` for a clear night and let the timer run it. Each image's JSON sidecar records
the PPS lock and the clock offset at capture, and `observations.csv` logs how late each trigger fired.
That gives you traceable evidence for O1 to O3 in a single trial.

## Automation add-ons (schedule, email, HTTPS upload, power, telemetry)
All are off or harmless by default. Secrets (SMTP password, upload token) live only in
`/etc/os3/secrets.env` (created by the installer, `chmod 600`) and reach the scripts via systemd `EnvironmentFile`.

| Script | What it does | Turn on |
|---|---|---|
| `bin/make_schedule.py` | CelesTrak TLEs (cached, ≤ 1 fetch / 6 h) → Skyfield pass prediction → dark-sky, sunlit, el ≥ 30° passes → greedy non-clashing pick → `schedule.csv` in Morbin's format. USB schedule still wins. | `pip install skyfield`, then `[pipeline] scheduler_cmd = python3 bin/make_schedule.py`. Preview: `python3 bin/make_schedule.py --print` |
| `bin/notify.py` | Emails a run summary after every night (targets, shots, trigger lateness, errors, station health, last log lines if it failed) with that run's observations CSV attached; rate-limited health alerts. | `[notify] enabled = true`, SMTP settings, `OS3_SMTP_PASSWORD` in secrets.env. Test: `python3 bin/notify.py --test` |
| `bin/uploader.py` (`method = https`) | HTTPS PUT (WebDAV/Nextcloud or any PUT endpoint), TLS verified, SHA-256 header, retries, gallery `index.html` too. | `[upload] method = https`, `https_url`, `https_user` + `OS3_UPLOAD_PASSWORD` or `OS3_UPLOAD_TOKEN` |
| `bin/power.py` | `tune`: LEDs/Bluetooth off, ondemand governor at boot. `sleep`: after a successful run, set the Pi 5 RTC alarm (or an external board's `wake_cmd`) and power off until `wake_utc − boot_margin_s`. Won't sleep after a failed run, while someone is logged in, or while an upload is running. Logs to `logs/power.csv`. | Pi 5: `sudo rpi-eeprom-config --edit` → `POWER_OFF_ON_HALT=1`, fit RTC battery, `[power] mode = rtc`. Check: `python3 bin/power.py status` |
| `bin/telemetry.py` | Every 5 min: CPU temp, throttling/under-voltage flags, Pi 5 input voltage, disk, pending images, chrony source/offset, gpsd fix + satellites → `logs/telemetry.csv` and `telemetry_latest.json`. Its GPS position feeds `make_schedule.py` (`[site] lat = gps`). | Enabled by the installer (`os3-telemetry.timer`) |

Run order on the night: timer/boot → pipeline (PPS lock → `make_schedule` → observe → upload) → `ExecStopPost`: telemetry → email report → power off until tomorrow.

## Useful commands
```bash
systemctl list-timers 'os3*'
journalctl -u os3-pipeline -f
tail -f logs/pipeline.log
sudo systemctl start os3-pipeline        # run now
```
