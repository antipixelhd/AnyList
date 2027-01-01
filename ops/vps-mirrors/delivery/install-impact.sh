#!/bin/bash
# Keep the same inbox, scheduler and receipt cursor. Refuse unreviewed host changes.
set -euo pipefail
cd "$(dirname "$0")"
target=/opt/anylist-igdb-local-323/impact_publish.py
src=../installed/anylist-igdb-local-323/impact_publish.py
old=1b0a07a2af094f5b00a71be8c41ef56a2ffcf625eaf336361b864b782f495b7f
if cmp -s "$src" "$target"; then exit 0; fi
if ! echo "$old  $target" | sha256sum --status -c -; then
    old=ec699d8745629066b4f548dbef47b9368dbd6d9a9731626e5318f3f8f73f75a4
    if ! echo "$old  $target" | sha256sum --status -c -; then
        old=c9fc8b2dab4017b158c4c66c86187320264260bbdaaaaf1aca45e70a2d07c1d4
        echo "$old  $target" | sha256sum --quiet -c -
    fi
fi
systemctl stop anylist-igdb-impact.timer
trap 'systemctl start anylist-igdb-impact.timer' EXIT
for ((i=0;i<200;i++)); do
    case $(systemctl show -p ActiveState --value anylist-igdb-impact.service) in
        inactive|failed) break ;;
    esac
    sleep 1
done
(( i < 200 ))
install -m 644 "$target" "$target.$old"
install -m 644 "$src" "$target.next"
mv -Tf "$target.next" "$target"
