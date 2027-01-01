#!/bin/bash
# Run as root against an extracted, reviewed release. Does not enable subscriptions.
set -euo pipefail
cd "$(dirname "$0")/../../.."
release=${1:?release id required}
[[ $release =~ ^[0-9a-f]{12,64}$ ]]
command -v setfacl >/dev/null
id anylist-feed >/dev/null 2>&1 || useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin anylist-feed
prefix=/opt/anylist-delivery
target=$prefix/$release
data=/var/lib/anylist-delivery
conf=/etc/anylist-delivery
install -d -m 755 "$prefix" "$conf"
install -d -m 711 -o anylist-feed -g anylist-feed "$data"
if [[ ! -e $target ]]; then
    mkdir "$target"
    for file in core/{__init__,game_types,game_content,game_release_dates,igdb_editions,igdb_bundles,igdb_assets,igdb_publication,mirror/{__init__,feed,admissions,films,store_platforms}}.py scripts/{publish_mirror,publish_igdb_links}.py; do
        install -D -m 644 "backend/$file" "$target/backend/$file"
    done
    (cd "$target/backend"; find . -name '*.py' -type f -print0 | sort -z | xargs -0 sha256sum > ../SHA256SUMS)
fi
(cd "$target/backend"; sha256sum --quiet -c ../SHA256SUMS)
install -m 644 ops/vps-mirrors/systemd/anylist-mirrors.slice /etc/systemd/system/
for unit in anylist-feed@.{service,timer}; do
    install -m 644 "ops/vps-mirrors/delivery/$unit" "/etc/systemd/system/$unit"
done
ln -sfn "$target" "$prefix/current.new"
mv -Tf "$prefix/current.new" "$prefix/current"
systemctl daemon-reload
