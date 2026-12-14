#!/usr/bin/env bash
# Installs the weekly timer. Run once:  sudo deploy/install.sh
set -euo pipefail
cd "$(dirname "$0")"
[ -f ../.env ] || { echo "Create .env first (see README)."; exit 1; }
install -m 644 pf-scraper.service pf-scraper.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now pf-scraper.timer
systemctl list-timers pf-scraper.timer --no-pager
