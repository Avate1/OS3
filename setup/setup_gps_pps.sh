#!/usr/bin/env bash
# O1: configure a Raspberry Pi (3B+/4/5, Raspberry Pi OS Bullseye/Bookworm) for
# Adafruit 746 GPS NMEA on the UART + PPS on GPIO18, disciplined by chrony.
#
# Wiring (Adafruit 746 -> Pi header):
#   VIN -> pin 1 (3.3V) or pin 2 (5V)     GND -> pin 6
#   TX  -> pin 10 (GPIO15 / RXD)          RX  -> pin 8 (GPIO14 / TXD)
#   PPS -> pin 12 (GPIO18)
#
# Run:  sudo bash setup/setup_gps_pps.sh   then reboot.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }

PPS_GPIO="${PPS_GPIO:-18}"
CFG=/boot/firmware/config.txt; [[ -f $CFG ]] || CFG=/boot/config.txt
CMDLINE=/boot/firmware/cmdline.txt; [[ -f $CMDLINE ]] || CMDLINE=/boot/cmdline.txt
HERE="$(cd "$(dirname "$0")/.." && pwd)"

echo "== packages"
apt-get update
apt-get install -y gpsd gpsd-clients pps-tools chrony gphoto2 rsync python3-rpi.gpio
# python-gphoto2 (used by Jake's code and the fast camera backend)
apt-get install -y python3-gphoto2 || python3 -m pip install --break-system-packages gphoto2

echo "== UART: enable, free it from Bluetooth and the login console"
cp -n "$CFG" "$CFG.os3bak" || true
add_line() { grep -qxF "$1" "$CFG" || echo "$1" >> "$CFG"; }
add_line "# --- OS3 GPS ---"
add_line "enable_uart=1"
add_line "dtoverlay=disable-bt"          # gives /dev/serial0 the stable PL011 UART (Pi 3/4)
add_line "dtoverlay=pps-gpio,gpiopin=${PPS_GPIO}"
cp -n "$CMDLINE" "$CMDLINE.os3bak" || true
sed -i -E 's/console=(serial0|ttyAMA0|ttyS0),[0-9]+ ?//g' "$CMDLINE"
systemctl disable --now hciuart 2>/dev/null || true
systemctl disable --now serial-getty@ttyAMA0.service serial-getty@ttyS0.service 2>/dev/null || true
grep -qxF pps-gpio /etc/modules || echo pps-gpio >> /etc/modules

echo "== gpsd"
cat > /etc/default/gpsd <<EOF
START_DAEMON="true"
USBAUTO="false"
DEVICES="/dev/serial0 /dev/pps0"
GPSD_OPTIONS="-n -b"
EOF
systemctl enable gpsd

echo "== chrony: GPS NMEA (coarse) + PPS (precise) as the only time sources"
install -m 644 "$HERE/config/chrony.conf" /etc/chrony/conf.d/os3-gps.conf 2>/dev/null || {
  mkdir -p /etc/chrony/conf.d; install -m 644 "$HERE/config/chrony.conf" /etc/chrony/conf.d/os3-gps.conf; }
grep -q '^confdir /etc/chrony/conf.d' /etc/chrony/chrony.conf || echo 'confdir /etc/chrony/conf.d' >> /etc/chrony/chrony.conf
# no RTC on the Pi: let chrony step the clock whenever it is >1 s out (first GPS fix after boot)
sed -i -E 's/^makestep .*/makestep 1 -1/' /etc/chrony/chrony.conf
grep -q '^makestep' /etc/chrony/chrony.conf || echo 'makestep 1 -1' >> /etc/chrony/chrony.conf
systemctl disable --now systemd-timesyncd 2>/dev/null || true
systemctl enable chrony

echo "== camera: stop desktop auto-mounter from grabbing the DSLR"
for u in gvfs-gphoto2-volume-monitor gvfs-mtp-volume-monitor; do
  systemctl --global mask "$u.service" 2>/dev/null || true
done

echo
echo "Done. Reboot, then check:"
echo "  ls -l /dev/serial0 /dev/pps0"
echo "  sudo ppstest /dev/pps0          # needs GPS fix"
echo "  cgps -s                         # live fix"
echo "  chronyc sources -v              # want '*' next to PPS"
