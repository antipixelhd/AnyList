#!/bin/bash
# Drain beta's writer before taking its one-time, transactional receipt copy.
set -euo pipefail
cd "$(dirname "$0")"
base=/var/lib/anylist-impact-beta
unit=anylist-igdb-impact
worker=/opt/anylist-delivery/impact_subscriber.py
cmp ../installed/anylist-igdb-local-323/impact_publish.py /opt/anylist-igdb-local-323/impact_publish.py
systemctl stop "$unit.timer"
trap 'systemctl start "$unit.timer"' EXIT
for ((i=0;i<200;i++)); do
    case $(systemctl show -p ActiveState --value "$unit.service") in
        inactive|failed) break ;;
    esac
    sleep 1
done
(( i < 200 ))
install -d -o anylist-beta -g anylist-feed -m 2750 "$base"
install -m 644 impact_subscriber.py "$worker.next"
mv -Tf "$worker.next" "$worker"
if [[ ! -e $base/subscriber.db ]]; then
    test ! -e "/etc/systemd/system/$unit.service.d/private.conf"
    runuser -u anylist-beta -- python3 -IB "$worker" --ledger "$base/subscriber.db" \
        --database anylist_preview_beta --initialize beta
fi
runuser -u anylist-beta -- chmod 640 "$base/subscriber.db"
runuser -u anylist-feed -- test -r "$base/subscriber.db"
install -D -m 644 impact-private.conf "/etc/systemd/system/$unit.service.d/private.conf"
systemctl daemon-reload
systemctl start "$unit.service"
