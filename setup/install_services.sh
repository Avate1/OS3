#!/usr/bin/env bash
# O3: install the OS3 systemd units so the station runs with no login.
#   sudo bash setup/install_services.sh            (installs for the user who ran sudo)
#   sudo bash setup/install_services.sh --upload   (also enables the hourly uploader)
#   sudo bash setup/install_services.sh --remove
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
USER_NAME="${SUDO_USER:-pi}"
UNITS=(os3-gpio-boot.service os3-ready.service os3-pipeline.service os3-pipeline.timer os3-uploader.service os3-uploader.timer os3-telemetry.service os3-telemetry.timer os3-power-tune.service)

if [[ "${1:-}" == "--remove" ]]; then
  systemctl disable --now os3-gpio-boot.service os3-ready.service os3-pipeline.timer os3-uploader.timer os3-telemetry.timer os3-power-tune.service 2>/dev/null || true
  for u in "${UNITS[@]}"; do rm -f "/etc/systemd/system/$u"; done
  systemctl daemon-reload; echo removed; exit 0
fi

# retire the earlier mock services (capture.py / upload.py) so nothing runs twice
systemctl disable --now os3-camera.service os3-upload.service os3-trigger.timer 2>/dev/null || true

usermod -aG dialout,plugdev,video,gpio "$USER_NAME"
mkdir -p "$ROOT"/{logs,images,uploaded}
chown -R "$USER_NAME": "$ROOT"/{logs,images,uploaded}
chmod +x "$ROOT"/bin/*.py

for u in "${UNITS[@]}"; do
  sed -e "s|@OS3_ROOT@|$ROOT|g" -e "s|@USER@|$USER_NAME|g" "$ROOT/services/$u" > "/etc/systemd/system/$u"
done
systemctl daemon-reload
systemctl enable os3-gpio-boot.service os3-ready.service os3-pipeline.timer os3-power-tune.service
systemctl enable --now os3-telemetry.timer

# secrets for email / HTTPS upload: root-owned, readable only by root (systemd reads it)
mkdir -p /etc/os3
if [[ ! -f /etc/os3/secrets.env ]]; then
  cat > /etc/os3/secrets.env <<'SECRETS'
# OS3 secrets (loaded by systemd EnvironmentFile). Never commit these.
OS3_SMTP_PASSWORD=
OS3_UPLOAD_TOKEN=
OS3_UPLOAD_PASSWORD=
SECRETS
fi
chmod 600 /etc/os3/secrets.env
[[ "${1:-}" == "--upload" ]] && systemctl enable --now os3-uploader.timer

# keep journald logs across reboots for the report
mkdir -p /var/log/journal && systemctl restart systemd-journald

echo "NOTE: remove Jake's old auto-run lines (boot.py in /etc/rc.local, OS3_1.0.py in ~/.bashrc)"
echo "      so the old script doesn't fight the new service for the motors and camera."
echo "Installed for user $USER_NAME at $ROOT"
echo "Check:   systemctl list-timers 'os3*'   |   journalctl -u os3-pipeline -f"
echo "Test:    sudo reboot   then   cat $ROOT/logs/boot_ready.csv"
