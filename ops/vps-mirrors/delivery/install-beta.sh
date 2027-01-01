#!/bin/bash
# Invoke after shadow comparison and migration. Only beta-specific units are edited.
set -euo pipefail
cd "$(dirname "$0")"
conf=/etc/anylist-delivery/beta.conf
app=/srv/anylist-preview/beta/checkout/backend
test -f "$app/scripts/import_mirror.py"
grep -q MIRROR_STREAMS "$app/scripts/publish_igdb_media.py"
runuser -u postgres -- psql anylist_preview_beta -XAtc "select to_regclass('mirror_delivery')" | grep -qx mirror_delivery
install -d -m 700 -o anylist-beta -g anylist-beta /var/lib/anylist-beta-index
install -m 644 beta.conf "$conf"
for unit in anylist-import-beta@.{timer,service}; do
    install -m 644 "$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload
systemctl start anylist-import-beta@index.service
systemctl stop anylist-igdb-media.timer
trap 'systemctl start anylist-igdb-media.timer' EXIT
while systemctl is-active --quiet anylist-igdb-media.service; do sleep 1; done
for unit in anylist-igdb-media anylist-preview-beta-backend; do
    dir=/etc/systemd/system/$unit.service.d
    install -d -m 755 "$dir"
    printf '[Service]\nEnvironmentFile=%s\n' "$conf" > "$dir/delivery.conf"
done
systemctl daemon-reload
systemctl enable --now anylist-feed@{igdb.media,igdb.editions,tmdb.titles,tvdb.titles}.timer
systemctl enable --now anylist-import-beta@{gallery,steam,index,tmdb,tvdb,editions}.timer
systemctl start --no-block anylist-import-beta@{gallery,steam,tmdb,tvdb,editions}.service
# The API reads its drop-in on its next ordinary beta deployment.
