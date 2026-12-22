#!/usr/bin/env bash
# Copy code and service files to the Pi and restart the services.
# Usage: ./deploy.sh [host]   (default: root@192.168.2.41)
set -euo pipefail
HOST="${1:-root@192.168.2.41}"
cd "$(dirname "$0")"

ssh "$HOST" 'mkdir -p /opt/hems /etc/hems'
scp -q hems/*.py "$HOST":/opt/hems/
ssh "$HOST" "mkdir -p /opt/hems/web"
scp -q hems/web/* "$HOST":/opt/hems/web/
scp -q systemd/*.service systemd/*.timer "$HOST":/etc/systemd/system/
scp -q bin/* "$HOST":/usr/local/bin/
scp -q tools/*.py "$HOST":/opt/hems/
ssh "$HOST" '
  chmod +x /usr/local/bin/hems-*
  chmod +x /opt/hems/logger.py /opt/hems/report.py /opt/hems/planner.py /opt/hems/executor.py /opt/hems/ev.py
  ln -sf /opt/hems/report.py /usr/local/bin/hems-report
  test -f /etc/hems/secrets.env || echo "WARNING: /etc/hems/secrets.env missing (TIBBER_TOKEN)"
  # hems-display became hems-state (2026-12-22); the TFT screen is tft/tft.py on another Pi
  if [ -e /etc/systemd/system/hems-display.service ]; then
    systemctl disable -q --now hems-display
    rm -f /etc/systemd/system/hems-display.service /opt/hems/display.py /run/hems/plan-shadow.json
  fi
  systemctl daemon-reload
  systemctl enable -q --now hems-hdmi-off
  systemctl enable -q --now hems-backup.timer
  # /var/lib/hems <-> USB stick (restore at boot, hourly + shutdown save).
  # Enable only: starting hems-data restores the stick copy over the live data.
  systemctl enable -q hems-data
  systemctl enable -q --now hems-sync.timer
  # hems-state publishes the live state for the web page, the kiosk and ev.py
  for s in hems-state hems-logger hems-planner hems-executor hems-ev hems-web; do systemctl enable -q "$s"; systemctl restart "$s"; done
  sleep 3
  systemctl is-active hems-state hems-logger hems-planner hems-executor hems-ev hems-web
  # read-only SD: copy the new code from RAM to the card so it survives a reboot
  hems-persist
'
