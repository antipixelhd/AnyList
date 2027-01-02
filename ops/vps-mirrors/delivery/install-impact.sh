#!/bin/bash
# Keep the same inbox, scheduler and receipt cursor. Refuse unreviewed host changes.
set -euo pipefail
cd "$(dirname "$0")"
target=/opt/anylist-igdb-local-323/impact_publish.py
src=../installed/anylist-igdb-local-323/impact_publish.py
if cmp -s "$src" "$target"; then exit 0; fi
old=$(sha256sum "$target" | cut -d' ' -f1)
case "$old" in
    e96471f4101f0ed0557dbccf00647a1a784ba7db6833da4e6248488608dbae1d|\
    1b0a07a2af094f5b00a71be8c41ef56a2ffcf625eaf336361b864b782f495b7f|\
    ec699d8745629066b4f548dbef47b9368dbd6d9a9731626e5318f3f8f73f75a4|\
    c9fc8b2dab4017b158c4c66c86187320264260bbdaaaaf1aca45e70a2d07c1d4) ;;
    *) echo "Unexpected installed impact publisher checksum" >&2; exit 1 ;;
esac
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
