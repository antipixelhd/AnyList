#!/bin/bash
# Install isolated production (main) mirror consumer units and retire legacy beta-coupled links job.
# Run as root after production runs a release with mt172_mirror_delivery, compose.slots.yaml is updated,
# MIRROR_STREAMS is configured in /opt/anylist/.env.production, and read-only rehearsal has passed.
set -euo pipefail
cd "$(dirname "$0")"
streams=(gallery steam index tmdb tvdb editions admissions bundles films)
for unit in anylist-import-main@.{service,timer}; do
    install -m 644 "$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl disable --now anylist-igdb-links.timer 2>/dev/null || true
for stream in "${streams[@]}"; do
    systemctl enable --now "anylist-import-main@${stream}.timer"
done
