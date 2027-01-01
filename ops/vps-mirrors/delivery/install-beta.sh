#!/bin/bash
# Invoke after read-only comparison and migration. Only beta-specific units are edited.
set -euo pipefail
cd "$(dirname "$0")"
exec 9>/run/anylist-delivery-beta.lock
flock -n 9
conf=/etc/anylist-delivery/beta.conf
app=/srv/anylist-preview/beta/checkout/backend
test -f "$app/scripts/import_mirror.py"
grep -q MIRROR_STREAMS "$app/scripts/publish_igdb_media.py"
grep -q tmdb.films "$app/core/mirror/contracts.py"
runuser -u postgres -- psql anylist_preview_beta -XAtc "select to_regclass('mirror_delivery')" | grep -qx mirror_delivery
install -d -m 700 -o anylist-beta -g anylist-beta /var/lib/anylist-beta-index
# Verify every complete inventory with the deployed reader before changing writers.
(cd "$app"; runuser -u anylist-beta -- /srv/anylist-preview/beta/.venv/bin/python -B - <<'PY'
from pathlib import Path
from core.mirror.feed import SCOPES,snapshot
for scope in sorted(SCOPES):
    with snapshot(Path('/var/lib/anylist-delivery') / scope,scope):
        print(scope, "verified")
PY
)
for unit in anylist-import-beta@.{timer,service}; do
    install -m 644 "$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl enable --now anylist-feed@{igdb.media,igdb.editions,igdb.admissions,igdb.bundles,tmdb.films,tmdb.titles,tvdb.titles}.timer
streams=(anylist-import-beta@{gallery,steam,index,tmdb,tvdb,editions,admissions,bundles,films})
# Both an upgrade and the first install must fence old jobs before swapping config.
systemctl stop "${streams[@]/%/.timer}"
systemctl stop anylist-igdb-media.timer anylist-igdb-admission.timer
trap 'systemctl start anylist-igdb-media.timer' EXIT
for job in anylist-igdb-media anylist-igdb-admission "${streams[@]}"; do
    for ((i=0;i<400;i++)); do
        case $(systemctl show -p ActiveState --value "$job.service") in
            inactive|failed) break ;;
        esac
        sleep 1
    done
    (( i < 400 )) || exit 1
done
systemctl disable anylist-igdb-admission.timer
install -m 644 beta.conf "$conf.next"
mv -Tf "$conf.next" "$conf"
for unit in anylist-igdb-media anylist-preview-beta-backend; do
    dir=/etc/systemd/system/$unit.service.d
    install -d -m 755 "$dir"
    install -m 644 delivery.conf "$dir/delivery.conf"
done
systemctl daemon-reload
systemctl start anylist-import-beta@index.service
systemctl enable --now "${streams[@]/%/.timer}"
systemctl start --no-block "${streams[@]/%/.service}"
# The API reads its drop-in on its next ordinary beta deployment.
