#!/bin/bash
# Keep the rollback-journal reader from blocking a scheduled collector commit.
set -euo pipefail
cd "$(dirname "$0")"
unit=anylist-mirror-tvdb-capture.service
feed=anylist-feed@tvdb.titles.service
grep -Fxq 'ExecStart=/usr/bin/python3 /home/ubuntu/.local/share/anylist-mirror/3.1.2-tvdb-capture-v1/launch.py 240' "/etc/systemd/system/$unit"
cmp anylist-feed@.service /etc/systemd/system/anylist-feed@.service
install -d -m 755 /opt/anylist-delivery/tvdb-lock
runuser -u anylist-feed -- /usr/bin/flock -w 2 /opt/anylist-delivery/tvdb-lock /usr/bin/true
install -D -m 644 tvdb-capture.conf "/etc/systemd/system/$unit.d/delivery.conf"
install -D -m 644 tvdb-publisher.conf "/etc/systemd/system/$feed.d/delivery.conf"
systemctl daemon-reload
