#!/bin/bash
# Install only on hosts opting in to bounded public storefront checks.
set -euo pipefail
cd "$(dirname "$0")"
id anylist-store >/dev/null 2>&1 || useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin anylist-store
install -d -m 2750 -o anylist-feed -g anylist-store /var/lib/anylist-delivery/store-requests
install -d -m 2750 -o anylist-store -g anylist-feed /var/lib/anylist-store-platforms
install -m 644 anylist-store-platforms.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now anylist-store-platforms.timer
