"""One pending echo per outbound Jellyfin/Emby watched write.

These webhooks carry no durable play identity. A per-user/title queue suppresses
one echo for each peer write while allowing a later genuine rewatch.
"""
from datetime import datetime, timedelta

_recently_pushed_watched: dict[tuple[int, int], list[datetime]] = {}
_PUSHED_WATCHED_TTL = timedelta(minutes=10)
_MAX_PENDING_PER_KEY = 64


def mark_pushed_watched(user_id: int, media_id: int) -> None:
    now = datetime.utcnow()
    cutoff = now - _PUSHED_WATCHED_TTL
    if len(_recently_pushed_watched) > 5000:
        for key, queue in list(_recently_pushed_watched.items()):
            fresh = [pushed_at for pushed_at in queue if pushed_at >= cutoff]
            if fresh:
                _recently_pushed_watched[key] = fresh[-_MAX_PENDING_PER_KEY:]
            else:
                del _recently_pushed_watched[key]
    key = (user_id, media_id)
    queue = [pushed_at for pushed_at in _recently_pushed_watched.get(key, ()) if pushed_at >= cutoff]
    queue.append(now)
    if len(queue) > _MAX_PENDING_PER_KEY:
        queue = queue[-_MAX_PENDING_PER_KEY:]
    _recently_pushed_watched[key] = queue


def consume_recently_pushed_watched(user_id: int, media_id: int) -> bool:
    key = (user_id, media_id)
    queue = _recently_pushed_watched.get(key)
    if not queue:
        return False
    now = datetime.utcnow()
    cutoff = now - _PUSHED_WATCHED_TTL
    while queue:
        pushed_at = queue.pop(0)
        if pushed_at >= cutoff:
            if not queue:
                del _recently_pushed_watched[key]
            return True
    del _recently_pushed_watched[key]
    return False
