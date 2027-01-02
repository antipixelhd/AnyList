#!/bin/sh
set -e
started=$(date +%s%3N)
phase() {
    now=$(date +%s%3N)
    echo "ANYLIST_STARTUP phase=$1 elapsed_ms=$((now - started))"
}

PUID=${PUID:-1000}
PGID=${PGID:-1000}
BACKEND_PORT=${BACKEND_PORT:-7331}
export BACKEND_PORT

if [ -n "$TZ" ] && [ "$(readlink /etc/localtime 2>/dev/null || true)" != "/usr/share/zoneinfo/$TZ" ]; then
    ln -snf /usr/share/zoneinfo/"$TZ" /etc/localtime
    echo "$TZ" > /etc/timezone
fi

existing_group=$(getent group scrob 2>/dev/null | cut -d: -f3 || true)
[ "$existing_group" = "$PGID" ] || groupadd -g "$PGID" scrob 2>/dev/null || true
existing_user=$(id -u scrob 2>/dev/null || true)
existing_user_group=$(id -g scrob 2>/dev/null || true)
if [ "$existing_user" != "$PUID" ] || [ "$existing_user_group" != "$PGID" ]; then
    useradd -u "$PUID" -g "$PGID" -M -s /bin/false scrob 2>/dev/null || true
fi

# gosu rebuilds supplementary groups from /etc/group. The production feed
# mount is read-only and its publisher assigns the reader GID on the host.
if [ "${MIRROR_ROOT:-}" = /var/lib/anylist-delivery ] && [ -n "${MIRROR_STREAMS:-}" ] &&
    [ -d "$MIRROR_ROOT/igdb.media" ] && ! gosu scrob test -x "$MIRROR_ROOT/igdb.media"; then
    reader_gid=$(stat -c '%g' "$MIRROR_ROOT/igdb.media")
    if [ "$reader_gid" != 0 ] && groupadd -g "$reader_gid" anylist-mirror; then
        usermod -aG anylist-mirror scrob
    else
        echo "Mirror reader group unavailable, check mirror delivery health" >&2
    fi
fi

mkdir -p /app/backend/data
owner_marker=/app/backend/data/.anylist-owner
wanted_owner="$PUID:$PGID"
actual_owner=$(stat -c '%u:%g' /app/backend/data 2>/dev/null || true)
marker_owner=$(cat "$owner_marker" 2>/dev/null || true)
if [ "$actual_owner" != "$wanted_owner" ] || [ "$marker_owner" != "$wanted_owner" ]; then
    chown -R "$wanted_owner" /app/backend/data
    printf '%s\n' "$wanted_owner" > "$owner_marker"
    chown "$wanted_owner" "$owner_marker"
fi
chmod o+w /dev/stdout /dev/stderr

cd /app/backend
phase permissions
online_migration_slot=$(cat /run/anylist/online-migration 2>/dev/null || true)
if ! gosu scrob .venv/bin/python check_migrations.py; then
    if [ -n "$ANYLIST_SLOT" ] && { [ -e /run/anylist/handover ] || [ "$(cat /run/anylist/active)" != "$ANYLIST_SLOT" ]; } && [ "$online_migration_slot" != "$ANYLIST_SLOT" ]; then
        echo "Standby refused to migrate the live database" >&2
        exit 1
    fi
    echo "Running database migrations..."
    gosu scrob .venv/bin/python -m alembic upgrade head
else
    echo "Database already at Alembic head"
fi

phase migrations
echo "Starting AnyList (frontend :7330, backend 127.0.0.1:${BACKEND_PORT})..."
exec gosu scrob /usr/bin/supervisord -n -c /etc/supervisor/supervisord.conf
