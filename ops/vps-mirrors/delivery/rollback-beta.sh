#!/bin/bash
# Keep the last published catalogue, checkpoints, review queue and all evidence.
set -euo pipefail
systemctl disable --now anylist-import-beta@{gallery,steam,index,tmdb,tvdb,editions}.timer
systemctl stop anylist-import-beta@{gallery,steam,index,tmdb,tvdb,editions}.service
systemctl stop anylist-igdb-media.timer
trap 'systemctl start anylist-igdb-media.timer' EXIT
while systemctl is-active --quiet anylist-igdb-media.service; do sleep 1; done
rm -f /etc/systemd/system/{anylist-igdb-media,anylist-preview-beta-backend}.service.d/delivery.conf
systemctl daemon-reload
# Re-project skipped epochs from the retained capture before finalizing rollback.
# Restart the beta API during its next deploy to drop the optional index override.
