from datetime import datetime

import httpx

from core.jellyfin import (
    validate_connection,
    get_libraries,
    get_movies,
    get_shows,
    get_episodes,
    get_item,
    get_items_batch,
    get_items_watched_state,
    extract_quality,
    find_movie_by_tmdb_id,
    find_episode_by_ids,
    find_episode_in_series,
    build_tmdb_index,
    build_tvdb_index,
    _post_played_item,
    mark_unwatched,
    set_rating,
    scan_libraries,
)


async def mark_watched(
    url: str, token: str, user_id: str, item_id: str,
    client: httpx.AsyncClient | None = None, played_at: datetime | None = None,
) -> bool:
    # Emby 4.9 returns HTTP 500 for ISO dates. It requires compact UTC seconds.
    date = played_at.strftime("%Y%m%d%H%M%S") if played_at else None
    return await _post_played_item(url, token, user_id, item_id, client, date)


__all__ = [
    "validate_connection",
    "get_libraries",
    "get_movies",
    "get_shows",
    "get_episodes",
    "get_item",
    "get_items_batch",
    "get_items_watched_state",
    "extract_quality",
    "find_movie_by_tmdb_id",
    "find_episode_by_ids",
    "find_episode_in_series",
    "build_tmdb_index",
    "build_tvdb_index",
    "mark_watched",
    "mark_unwatched",
    "set_rating",
    "scan_libraries",
]
