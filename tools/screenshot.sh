#!/usr/bin/env bash
# Render the TFT status screen (tft/tft.py) from the live HEMS and save it as
# docs/screenshot.png. It is drawn on the HEMS Pi, which has PIL and the fonts.
# Usage: tools/screenshot.sh [host]   (default: root@192.168.2.41)
set -euo pipefail
HOST="${1:-root@192.168.2.41}"
cd "$(dirname "$0")/.."
scp -q tft/tft.py "$HOST":/tmp/hems-tft.py
ssh "$HOST" 'python3 /tmp/hems-tft.py --url http://127.0.0.1 --out /tmp/screenshot.png && rm /tmp/hems-tft.py'
scp -q "$HOST":/tmp/screenshot.png docs/screenshot.png
echo "saved docs/screenshot.png"
