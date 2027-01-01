#!/bin/bash
# Give the isolated publisher read access to explicitly selected files only.
# Re-run after source file replacement if the collector did not preserve ACLs.
set -euo pipefail
scope=${1:?choose one source}
base=/home/ubuntu/.local/share/anylist-mirror
inbox=
case "$scope" in
    igdb.media|igdb.bundles|igdb.editions|igdb.admissions)
        capture=/var/lib/anylist-mirror/shared/igdb-capture.sqlite3
        inbox=/var/lib/anylist-igdb-inbox/receipts.db ;;
    tmdb.titles|tmdb.films) capture=$base/3.1.2-tmdb-inventory-v1/authorized-details.sqlite3 ;;
    tvdb.titles) capture=$base/3.1.2-tvdb-capture-v1/capture.sqlite3 ;;
    *) exit 2 ;;
esac
for path in "$capture" $inbox; do
    dir=$(dirname "$path")
    while [[ $dir != / && $dir != /var && $dir != /home ]]; do
        if ! runuser -u anylist-feed -- test -x "$dir"; then
            setfacl -m u:anylist-feed:--x "$dir"
        fi
        dir=$(dirname "$dir")
    done
    for file in "$path" "$path-wal" "$path-shm"; do
        if [[ -f $file && ! -L $file ]]; then
            setfacl -m u:anylist-feed:r-- "$file"
        fi
    done
done
conf=/etc/anylist-delivery/$scope.conf
if [[ ! -e $conf ]]; then
    printf 'OWNER=1\nCAPTURE=%s\nINBOX=%s\n' "$capture" "${inbox:+--inbox $inbox}" > "$conf"
fi
install -d -m 2750 -o anylist-feed -g anylist-beta "/var/lib/anylist-delivery/$scope"
