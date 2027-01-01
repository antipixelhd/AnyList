#!/bin/bash
# Keep the last published catalogue, checkpoints, review queue and all evidence.
set -euo pipefail
exec 9>/run/anylist-delivery-beta.lock
flock -n 9
systemctl disable --now anylist-import-beta@{gallery,steam,index,tmdb,tvdb,editions,admissions,bundles,films}.timer
systemctl stop anylist-import-beta@{gallery,steam,index,tmdb,tvdb,editions,admissions,bundles,films}.service
systemctl stop anylist-igdb-media.timer
trap 'systemctl start anylist-igdb-media.timer' EXIT
while [[ $(systemctl show -p ActiveState --value anylist-igdb-media.service) =~ ^(active|activating|deactivating)$ ]]; do sleep 1; done
# Revisit every IGDB identity incrementally from the retained evidence. Persist
# the old bookmark in the same transaction, leaving webhook history untouched.
runuser -u anylist-beta -- python3 -IB - <<'PY'
import fcntl,sqlite3
from pathlib import Path
root=Path('/var/lib/anylist-igdb-inbox')
with (root/'gallery.lock').open('a') as lock:
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    with sqlite3.connect((root/'gallery-state.db').as_uri()+'?mode=rw',uri=True) as db:
        db.execute("INSERT OR IGNORE INTO progress SELECT 'before_delivery_rollback',value FROM progress WHERE name='identity'")
        db.execute("UPDATE progress SET value='0' WHERE name='identity'")
PY
rm -f /etc/systemd/system/{anylist-igdb-media,anylist-preview-beta-backend}.service.d/delivery.conf
systemctl daemon-reload
systemctl enable --now anylist-igdb-admission.timer
# Restart the beta API during its next deploy to drop the optional index override.
