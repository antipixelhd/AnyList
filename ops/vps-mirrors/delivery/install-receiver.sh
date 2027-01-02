#!/bin/bash
# Keep the existing systemd listening socket, credential, database and work queues.
set -euo pipefail
cd "$(dirname "$0")/../../.."
release=${1:?release id required}
[[ $release =~ ^[0-9a-f]{12,64}$ ]]
base=/opt/anylist-receipts
target=$base/$release
src=ops/vps-mirrors/installed
ops=ops/vps-mirrors/delivery
systemctl is-active --quiet anylist-igdb-inbox.socket
id anylist-feed >/dev/null
install -d -m 755 "$base" "$target"/{core,receiver,overlay}
if [[ ! -f $target/SHA256SUMS ]]; then
    install -m 644 "$src"/anylist-local-igdb-v1/{receive,staging}.py "$ops/sidecars.py" "$target/receiver/"
    install -m 644 "$src"/anylist-igdb-local-323/{edges,local,pending,projection}.py "$target/overlay/"
    install -m 644 backend/core/{__init__,game_types,game_content}.py "$target/core/"
    uv venv --python /usr/bin/python3 "$target/venv"
    uv pip install --python "$target/venv/bin/python" --require-hashes -r "$ops/receiver-requirements.txt"
    (cd "$target/receiver"; sha256sum ../{core,receiver,overlay}/*.py > ../SHA256SUMS)
fi
(cd "$target/receiver"; sha256sum --quiet -c ../SHA256SUMS
 "$target/venv/bin/python" -Bs -c 'import uvicorn, receive, staging')
(cd "$target/overlay"; PYTHONPATH=$target /usr/bin/python3 -Bs -c 'import local, projection')
old=$(readlink "$base/current" || true)
set_release() {
    ln -sfn "$1" "$base/next"
    mv -Tf "$base/next" "$base/current"
}
rollback() {
    if [[ -n $old ]]; then set_release "$old"; else
        rm -f /etc/systemd/system/anylist-igdb-{inbox,local}.service.d/release.conf
    fi
    systemctl daemon-reload
    systemctl restart anylist-igdb-inbox.service
    runuser -u anylist-beta -- /usr/bin/python3 -Bs "$target/receiver/sidecars.py"
}
set_release "$target"
trap rollback ERR
install -D -m 644 "$ops/receiver.conf" /etc/systemd/system/anylist-igdb-inbox.service.d/release.conf
install -D -m 644 "$ops/overlay.conf" /etc/systemd/system/anylist-igdb-local.service.d/release.conf
systemctl daemon-reload
systemctl restart anylist-igdb-inbox.service
socket=/var/lib/docker/volumes/public-gateway_caddy_config/_data/anylist-igdb.sock
code=$(curl --unix-socket "$socket" -sS -m 10 -o /dev/null -w '%{http_code}' -X POST http://localhost/hooks/igdb/games/update)
test "$code" = 401
runuser -u anylist-feed -- /usr/bin/python3 -B -c "import sqlite3; sqlite3.connect('file:/var/lib/anylist-igdb-inbox/receipts.db?mode=ro', uri=True).execute('SELECT epoch FROM generation').fetchone()"
trap - ERR
