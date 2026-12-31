"""Paged discovery with matching local filters and private viewer list state."""

import asyncio
import time
from datetime import date, timedelta

from sqlalchemy import Boolean, Enum as SAEnum, Float, Integer, String, Text, and_, case, column, func, inspect, literal, or_, select, table, text, type_coerce
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import JSONB

from core import mdblist_discovery, tmdb, tracking_projection
from core.browse_programming import exclude_wrestling_programs, wrestling_program
from core.browse_series_seasons import attach_ranked_seasons, shows_seasons
from core.catalog_search import matches_result_filters, apply_result_filters, exact_title_match, has_release, release_clause, enrich_release_evidence
from core.cinema_releases import theatrical_dates, theatrical_country_dates, has_cinema_release
from core.discovery_policy import DiscoveryPolicy, numeric, screen_thresholds
from core.result_categories import AWARDS_SHOW, CATEGORY_ALIASES
from models import Media
from models.base import MediaType

GENRES = {
    28: "Action",
    12: "Adventure",
    16: "Animation",
    35: "Comedy",
    80: "Crime",
    99: "Documentary",
    18: "Drama",
    10751: "Family",
    14: "Fantasy",
    36: "History",
    27: "Horror",
    10402: "Music",
    9648: "Mystery",
    10749: "Romance",
    878: "Science Fiction",
    10770: "TV Movie",
    53: "Thriller",
    10752: "War",
    37: "Western",
    10759: "Action & Adventure",
    10762: "Kids",
    10763: "News",
    10764: "Reality",
    10765: "Sci-Fi & Fantasy",
    10766: "Soap",
    10767: "Talk",
    10768: "War & Politics",
}
TV_GENRES = {
    16,
    35,
    80,
    99,
    18,
    10751,
    9648,
    37,
    10759,
    10762,
    10763,
    10764,
    10765,
    10766,
    10767,
    10768,
}

# This deliberately remains a lightweight SQL table expression. The migration
# owns the physical read model, while local-query tests and older databases can
# continue using the original Media JSONB path when the optimization is not
# requested.
MEDIA_SEARCH_FACTS = table(
    'media_search_facts',
    column('id', Integer), column('media_type', SAEnum(MediaType, name='mediatype')), column('adult', Boolean),
    column('is_anime', Boolean), column('title', String), column('original_title', String),
    column('title_lower', String), column('original_title_lower', String),
    column('release_date', String), column('status', String), column('runtime', Float),
    column('tmdb_popularity', Float), column('tmdb_vote_count', Float),
    column('tmdb_vote_average', Float), column('imdb_votes', Float), column('imdb_rank', Float),
    column('imdb_rating', Float), column('genre_ids', ARRAY(Integer)),
    column('genre_names', ARRAY(Text)), column('has_awards_show', Boolean),
    column('has_release', Boolean),
)
MOVIE_GENRES = set(GENRES) - (TV_GENRES - {16, 35, 80, 99, 18, 10751, 9648, 37})
STATUSES = {
    "airing": ["Returning Series"],
    "returning": ["Returning Series"],
    "finished": ["Ended"],
    "cancelled": ["Canceled"],
    "upcoming": ["Planned", "In Production", "Post Production"],
    "released": ["Released"],
}
TV_STATUS = {"airing": "0", "returning": "0", "finished": "3", "cancelled": "4"}
SORTS = {
    "trending": "popularity.desc",
    "popular": "popularity.desc",
    "score": "vote_average.desc",
    "newest": "primary_release_date.desc",
    "oldest": "primary_release_date.asc",
    "upcoming": "primary_release_date.asc",
    "title": "title.asc",
}
IMDB_SORTS = {"trending", "popular", "score"}
PAGE_SIZE = 24


def series_airing_clause():
    """SQL counterpart of current_airing_details, including cached episodes."""
    return type_coerce(text("""EXISTS (
      SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(media.tmdb_data->'seasons')='array'
        THEN media.tmdb_data->'seasons' ELSE '[]'::jsonb END) season
      WHERE (season->>'season_number')::int > 0 AND (season->>'episode_count')::int > 0
        AND season->>'air_date' <= :airing_today AND season->>'air_date' <> ''
        AND (
          (media.tmdb_data->'next_episode_to_air'->>'season_number' = season->>'season_number'
            AND media.tmdb_data->'next_episode_to_air'->>'air_date' >= :airing_today
            AND ((media.tmdb_data->'last_episode_to_air'->>'season_number')::int IS NULL OR
              ((media.tmdb_data->'next_episode_to_air'->>'season_number')::int,
               (media.tmdb_data->'next_episode_to_air'->>'episode_number')::int) >
              ((media.tmdb_data->'last_episode_to_air'->>'season_number')::int,
               (media.tmdb_data->'last_episode_to_air'->>'episode_number')::int)))
          OR EXISTS (SELECT 1 FROM media episode JOIN shows ON shows.id=episode.show_id
            WHERE (shows.tmdb_id=media.tmdb_id OR shows.tvdb_id=media.tvdb_id)
              AND episode.season_number=(season->>'season_number')::int
              AND episode.release_date > :airing_today)
        )
        AND (SELECT count(*) FROM media episode JOIN shows ON shows.id=episode.show_id
          WHERE (shows.tmdb_id=media.tmdb_id OR shows.tvdb_id=media.tvdb_id)
            AND episode.season_number=(season->>'season_number')::int
            AND episode.release_date <= :airing_today) < (season->>'episode_count')::int
    )""").bindparams(airing_today=date.today().isoformat()), Boolean)


def section_specs(today=None):
    today = today or date.today()
    return [
        ("Trending now", {"sort": "trending"}),
        (
            "Newest",
            {
                "sort": "newest",
                "end": today.isoformat(),
            },
        ),
        ("All-time popular", {"sort": "popular"}),
        ("Highest rated", {"sort": "score"}),
    ]


def section_filters(region, min_score, min_runtime, excluded_genres, **values):
    return dict(genres=[], start=None, end=None, status='', provider=None, region=region,
                min_score=min_score, min_runtime=min_runtime, excluded_genres=excluded_genres,
                min_votes=0, min_popularity=0, require_release=False, require_poster=False) | values


async def browse_sections(
    db, viewer, **kwargs,
):
    updates = [update async for update in iter_browse_sections(db, viewer, **kwargs)]
    updates.sort(key=lambda update: update['index'])
    from core.tracking_editor import attach_editor_context
    await attach_editor_context(db, viewer, [row for update in updates for row in update['section']['results']])
    return {'sections': [update['section'] for update in updates],
            'notice': next((update['notice'] for update in updates if update.get('notice')), None)}


async def iter_browse_sections(
    db, viewer, *, media_type, region, show_anime, key, mdblist_key=None,
    min_score=0, min_runtime=0, excluded_genres=(), min_votes=0, min_popularity=0, require_release=False, require_poster=False, unfiltered=False, progressive=False,
    full_newest=False, include_rereleases=False, refresh=False,
):
    specs = section_specs()
    filters = [section_filters(region, min_score, min_runtime, excluded_genres,
        min_votes=min_votes, min_popularity=min_popularity, require_release=require_release,
        require_poster=require_poster, **values) for _, values in specs]
    for values in filters:
        values.update(screen_thresholds(values['sort'], unfiltered=unfiltered))
        if values['sort'] == 'newest':
            values['include_rereleases'] = include_rereleases
    timeline_key = None
    prepared = None
    if full_newest:
        from core import browse_snapshot_cache
        timeline_key = browse_snapshot_cache.identity(dict(filters[1], page=1, key=key,
            media_type=media_type, show_anime=show_anime, audience_curation=not unfiltered), timeline=True)
        if not refresh:
            prepared = await browse_snapshot_cache.read_saved(timeline_key)
    # The feeds use the resolved policy values while the request waits.
    await db.commit()
    # Fetch remote feeds concurrently, but use the shared database session sequentially.
    semaphore = asyncio.Semaphore(2)

    async def prefetch(index, values):
        async with semaphore:
            try:
                if timeline_key and values['sort'] == 'newest':
                    if prepared:
                        return index, None
                    from core.chronological_discovery import page as release_page
                    return index, await release_page(media_type, key, values, show_anime=show_anime, persist=True)
                if progressive and values['sort'] == 'newest' and key:
                    from core.chronological_discovery import page as release_page
                    remote = await release_page(media_type, key, values, show_anime=show_anime, size=6, preview=True)
                else:
                    remote = await remote_page('', media_type, key, values, 1,
                        mdblist_key=mdblist_key, show_anime=show_anime) if key or mdblist_key else None
                return index, remote
            except Exception as cause:
                return index, cause

    tasks = [asyncio.create_task(prefetch(index, values)) for index, values in enumerate(filters)]
    try:
        for ready in asyncio.as_completed(tasks):
            index, remote = await ready
            title, values = specs[index]
            newest = full_newest and values['sort'] == 'newest'
            page = prepared if newest and prepared else await browse_page(
                db,
                viewer,
                term="",
                media_type=media_type,
                page=1,
                source="",
                show_anime=show_anime,
                key=key,
                mdblist_key=mdblist_key,
                prefetched=remote,
                attach_context=False,
                season_context_size=6 if values['sort'] in ('trending', 'newest') else 0,
                ranked_limit=6,
                **filters[index],
            )
            if newest and not prepared:
                await browse_snapshot_cache.save(timeline_key, page)
            section = {"title": title, "filters": {**values, "min_score": f'{min_score:g}'}, "results": page["results"][:6]}
            # The session is used sequentially; only the ready shelf gets private state.
            from core.tracking_editor import attach_editor_context
            if progressive:
                await attach_editor_context(db, viewer, section['results'])
            await db.commit()
            yield {'index': index, 'section': section, 'notice': page.get('notice'),
                   **({'timeline': page} if newest and timeline_key and browse_snapshot_cache.valid_payload(page) else {})}
    finally:
        for task in tasks:
            if not task.done(): task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def metadata_fields(data):
    """Stored in existing JSONB so imports and refreshes retain discovery fields."""
    fields = {
        "popularity": data.get("popularity"),
        "vote_count": data.get("vote_count"),
        "watch_providers": (data.get("watch/providers") or {}).get("results", {}),
    }
    releases=data.get('release_dates')
    if isinstance(data.get('theatrical_release_dates'),list) or (
        isinstance(releases,dict) and isinstance(releases.get('results'),list)):
        fields['theatrical_release_dates']=theatrical_dates(data)
    countries=theatrical_country_dates(data)
    if isinstance(countries,dict):fields['theatrical_release_dates_by_country']=countries
    return fields


def remote_params(
    media_type, *, page, genres, start, end, status, provider, region, sort,
    min_score=0, min_runtime=0, excluded_genres=(), cinema=False, cinema_country=None,
    min_votes=0, min_popularity=0, require_release=False, require_poster=False, audience_curation=True, include_returning=True, include_rereleases=False,
):
    params = {"page": page, "include_adult": "false", "sort_by": SORTS[sort]}
    params["vote_average.gte"] = min_score
    # TMDB cannot express votes OR popularity. Do not eliminate the popular arm.
    if min_votes and not min_popularity:
        params["vote_count.gte"] = min_votes
    if media_type == "series":
        params["sort_by"] = (
            params["sort_by"]
            .replace("primary_release_date", "first_air_date")
            .replace("title", "name")
        )
    if excluded_genres:
        allowed = MOVIE_GENRES if media_type == "movie" else TV_GENRES
        excluded = sorted(set(excluded_genres) & allowed)
        if excluded: params["without_genres"] = ",".join(map(str, excluded))
    if media_type == "movie" and min_runtime:
        params["with_runtime.gte"] = min_runtime
    if genres:
        params["with_genres"] = ",".join(map(str, genres))
    field = "primary_release_date" if media_type == "movie" else "first_air_date"
    if start:
        params[f"{field}.gte"] = start
    if end:
        params[f"{field}.lte"] = end
    if media_type == "series" and status in TV_STATUS:
        params["with_status"] = TV_STATUS[status]
    if media_type == 'series' and status == 'upcoming':
        params[f'{field}.gte'] = max(start or '', (date.today() + timedelta(days=1)).isoformat())
    if media_type == "movie" and status:
        if status == "upcoming":
            params[f"{field}.gte"] = max(
                start or "", (date.today() + timedelta(days=1)).isoformat()
            )
        else:
            params[f"{field}.lte"] = min(end or "9999-12-31", date.today().isoformat())
    if provider:
        params.update(
            watch_region=region,
            with_watch_monetization_types="flatrate|free|ads",
        )
    if provider:
        params['with_watch_providers'] = provider
    if sort == 'upcoming' or status == 'upcoming':
        params[f'{field}.gte'] = max(start or '', (date.today() + timedelta(days=1)).isoformat())
        if sort in ('popular', 'trending', 'newest', 'upcoming'):
            params['sort_by'] = 'primary_release_date.asc' if media_type == 'movie' else 'first_air_date.asc'
    elif sort == 'newest' and not end:
        params[f'{field}.lte'] = date.today().isoformat()
    if cinema and media_type == 'movie':
        params['with_release_type'] = '2|3'
        if cinema_country:
            params['region'] = cinema_country
        for bound in ('gte', 'lte'):
            value = params.get(f'primary_release_date.{bound}')
            if value:
                params[f'release_date.{bound}'] = value
        if status != 'upcoming' and sort != 'upcoming' and not start:
            params.setdefault('release_date.lte', date.today().isoformat())
    return params


def local_query(
    media_type,
    *,
    term,
    genres,
    start,
    end,
    status,
    provider,
    region,
    sort,
    show_anime,
    mdblist_key=None,
    min_score=0, min_runtime=0, excluded_genres=(), cinema=False, cinema_country=None,
    min_votes=0, min_popularity=0, require_release=False, require_poster=False, audience_curation=True, include_returning=True, include_rereleases=False,
    ids_only=False, fuzzy=True, use_facts=None,
):
    use_facts = (
        bool(term) and not provider and not cinema
        and status not in ('airing', 'returning')
        and not (sort in IMDB_SORTS and mdblist_discovery.cached_rows(media_type, sort, mdblist_key))
        if use_facts is None else bool(use_facts)
    )
    facts = MEDIA_SEARCH_FACTS.alias('msf') if use_facts else None
    if facts is not None and ids_only:
        query = select(facts.c.id).select_from(facts).where(
            facts.c.media_type == MediaType(media_type), facts.c.adult.is_(False),
        )
    elif facts is not None:
        query = select(Media).select_from(facts).join(Media, Media.id == facts.c.id).where(
            facts.c.media_type == MediaType(media_type), facts.c.adult.is_(False),
        )
    else:
        query = select(Media).where(Media.media_type == MediaType(media_type), Media.adult.is_(False))
    # Keep the presentation exclusion indexed with the other local filters so
    # discarded premiere rows do not consume a page slot.
    title_exclusion_column = facts.c.title if facts is not None else Media.title
    query = query.where(~title_exclusion_column.op('~*')(r'\yworld\s+premiere[^[:alnum:]_]*$'))
    if not term:
        query = exclude_wrestling_programs(query, Media)
    data = Media.tmdb_data
    if require_release:
        query = query.where(facts.c.has_release.is_(True) if facts is not None else release_clause(data, media_type))
    if min_votes or min_popularity:
        audience = (or_(facts.c.tmdb_vote_count >= min_votes if min_votes else literal(False),
                        facts.c.tmdb_popularity >= min_popularity if min_popularity else literal(False))
                    if facts is not None else DiscoveryPolicy(min_votes, min_popularity).sql_clause(data))
        if term:
            normalized = term.lower()
            audience = or_(audience,
                facts.c.title_lower == normalized if facts is not None else func.lower(Media.title) == normalized,
                facts.c.original_title_lower == normalized if facts is not None else func.lower(Media.original_title) == normalized)
        query = query.where(audience)
    if sort == 'upcoming':
        query = query.where((facts.c.release_date if facts is not None else Media.release_date) > date.today().isoformat())
    elif sort == 'newest' and not end:
        query = query.where((facts.c.release_date if facts is not None else Media.release_date) <= date.today().isoformat())
    if cinema and media_type=='movie':
        dates=data['theatrical_release_dates_by_country'][cinema_country] if cinema_country else data['theatrical_release_dates']
        query=query.where(dates[0].astext > date.today().isoformat() if status == 'upcoming' or sort == 'upcoming' else dates[0].astext <= date.today().isoformat())
    if not show_anime and facts is not None:
        query = query.where(facts.c.is_anime.is_(False))
    elif not show_anime:
        query = query.where(Media.is_anime.is_(False))
    for genre in genres:
        if isinstance(genre, str):
            label = genre[5:]
            query = query.where(facts.c.genre_names.contains([label]) if facts is not None else
                                or_(data["genres"].contains([label]), data["genres"].contains([{"name": label}])))
            continue
        query = query.where(or_(facts.c.genre_ids.contains([genre]), facts.c.genre_names.contains([GENRES[genre]]))
                            if facts is not None else or_(data["genres"].contains([GENRES[genre]]),
                                data["genres"].contains([{"id": genre}]), data["genres"].contains([{"name": GENRES[genre]}])))
    if start:
        query = query.where((facts.c.release_date if facts is not None else Media.release_date) >= start)
    if end:
        query = query.where((facts.c.release_date if facts is not None else Media.release_date) <= end)
    if status:
        if media_type == "movie":
            rel_col = facts.c.release_date if facts is not None else Media.release_date
            query = query.where(
                rel_col > date.today().isoformat()
                if status == "upcoming"
                else rel_col <= date.today().isoformat()
            )
        elif status in ('airing', 'returning'):
            active = series_airing_clause()
            query = query.where(or_(Media.status == 'Returning Series', data['status'].astext == 'Returning Series'),
                                active if status == 'airing' else ~active,
                                Media.release_date <= date.today().isoformat())
        elif status == 'upcoming':
            if facts is not None:
                query = query.where(or_(facts.c.release_date > date.today().isoformat(),
                                        facts.c.status.in_(STATUSES[status])))
            else:
                query = query.where(or_(Media.release_date > date.today().isoformat(),
                                        Media.status.in_(STATUSES[status]),
                                        data['status'].astext.in_(STATUSES[status])))
        else:
            if facts is not None:
                query = query.where(facts.c.status.in_(STATUSES[status]))
            else:
                query = query.where(
                    or_(
                        Media.status.in_(STATUSES[status]),
                        data["status"].astext.in_(STATUSES[status]),
                    )
                )
    if provider:
        providers = data["watch_providers"][region]
        query = query.where(
            or_(
                *(
                    providers[k].contains([{"provider_id": provider}])
                    for k in ("flatrate", "free", "ads")
                )
            )
        )
    if term:
        title_column = facts.c.title if facts is not None else Media.title
        original_column = facts.c.original_title if facts is not None else Media.original_title
        similarity = case(
            (or_(original_column.is_(None), original_column == title_column), func.similarity(title_column, term)),
            else_=func.greatest(func.similarity(title_column, term), func.similarity(original_column, term)),
        )
        escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        title_matches = [
            title_column.ilike(f"%{escaped}%", escape="\\"),
            and_(original_column.is_not(None), original_column != title_column,
                 original_column.ilike(f"%{escaped}%", escape="\\")),
        ]
        if fuzzy:
            title_matches.extend((
                title_column.op('%')(term),
                and_(original_column.is_not(None), original_column != title_column,
                     original_column.op('%')(term)),
            ))
        query = query.where(or_(*title_matches))
        exact = or_(facts.c.title_lower == term.lower() if facts is not None else func.lower(Media.title) == term.lower(),
                    facts.c.original_title_lower == term.lower() if facts is not None else func.lower(Media.original_title) == term.lower())
        prefix = or_(title_column.ilike(f'{escaped}%', escape='\\'), original_column.ilike(f'{escaped}%', escape='\\'))
        substring = or_(title_column.ilike(f'%{escaped}%', escape='\\'), original_column.ilike(f'%{escaped}%', escape='\\'))
        query = query.order_by(case((exact, 0), (prefix, 1), (substring, 2), else_=3))
        if fuzzy:
            query = query.order_by(similarity.desc())
    ordering = {
        "score": (facts.c.imdb_rating if facts is not None else Media.imdb_rating).desc().nulls_last(),
        "newest": (facts.c.release_date if facts is not None else Media.release_date).desc().nulls_last(),
        "oldest": (facts.c.release_date if facts is not None else Media.release_date).asc().nulls_last(),
        "upcoming": (facts.c.release_date if facts is not None else Media.release_date).asc().nulls_last(),
        "title": facts.c.title.asc() if facts is not None else Media.title.asc(),
    }
    imdb_id = func.coalesce(Media.imdb_id, data["external_ids"]["imdb_id"].astext)
    cached = (
        mdblist_discovery.cached_rows(media_type, sort, mdblist_key)
        if sort in IMDB_SORTS
        else []
    )
    from core.browse_metrics import ImdbVotes, ImdbRank
    votes = facts.c.imdb_votes if facts is not None else ImdbVotes(data)
    rank = facts.c.imdb_rank if facts is not None else ImdbRank(data)
    score = facts.c.imdb_rating if facts is not None else Media.imdb_rating
    if cached:
        # One JSON parameter per mapping keeps broad feeds below PostgreSQL's
        # bind-parameter limit, even for catalogues containing 10,000 titles.
        def cached_value(mapping, fallback):
            return func.coalesce(
                literal(mapping, type_=JSONB)[imdb_id].astext.cast(Float), fallback
            )

        votes = cached_value(
            {row["imdb_id"]: row["votes"] for row in cached if row.get("imdb_id")},
            votes,
        )
        rank = cached_value(
            {
                row["imdb_id"]: index
                for index, row in enumerate(cached, 1)
                if row.get("imdb_id")
            },
            rank,
        )
        ratings = {
            row["imdb_id"]: row["rating"]
            for row in cached
            if row.get("imdb_id") and row["rating"] is not None
        }
        if ratings:
            score = cached_value(ratings, score)
    ordering.update(
        score=score.desc().nulls_last(),
        popular=votes.desc().nulls_last(),
        trending=rank.asc().nulls_last(),
    )
    if min_score:
        query = query.where((func.coalesce(facts.c.tmdb_vote_average, 0) if facts is not None else
                             func.coalesce(data["vote_average"].astext.cast(Float), Media.tmdb_rating, 0)) >= min_score)
    if facts is not None:
        if media_type == 'movie' and min_runtime:
            query = query.where(or_(facts.c.runtime.is_(None), facts.c.runtime >= min_runtime))
        if excluded_genres:
            excluded_names = [name for native in excluded_genres for name in (GENRES.get(native), *CATEGORY_ALIASES.get(native, ())) if name]
            excluded = [facts.c.genre_ids.overlap(list(excluded_genres)), facts.c.genre_names.overlap(excluded_names)]
            if AWARDS_SHOW in excluded_genres:
                excluded.append(facts.c.has_awards_show.is_(True))
            query = query.where(~or_(*excluded))
    else:
        query = apply_result_filters(query, data, media_type, min_runtime=min_runtime,
                                     excluded_genres=excluded_genres, runtime=Media.runtime)
    if not term and status != 'upcoming':
        if sort == "score":
            query = query.where(score > 0)
        elif sort == "popular":
            query = query.where(votes > 0)
        elif sort == "trending":
            query = query.where(rank > 0)
    return query.order_by(ordering['upcoming' if status == 'upcoming' and sort in ('popular', 'trending', 'newest') else sort], facts.c.id if facts is not None else Media.id)


async def fetch_local_rows(db, media_type, *, term, show_anime, mdblist_key=None, offset=0, limit=PAGE_SIZE + 1, **filters):
    """Rank compact search facts first so PostgreSQL never joins or sorts wide Media rows."""
    dialect = getattr(getattr(db, 'bind', None), 'dialect', None)
    sort = filters.get('sort', 'popular')
    use_facts = (bool(term) and not filters.get('provider') and not filters.get('cinema')
                 and filters.get('status', '') not in ('airing', 'returning')
                 and not (sort in IMDB_SORTS and mdblist_discovery.cached_rows(media_type, sort, mdblist_key))
                 and (dialect is None or dialect.name == 'postgresql'))
    if not use_facts:
        query = local_query(media_type, term=term, show_anime=show_anime, mdblist_key=mdblist_key,
                            use_facts=False, **filters)
        if offset:
            query = query.offset(offset)
        return (await db.execute(query.limit(limit))).scalars().all()
    id_query = local_query(media_type, term=term, show_anime=show_anime, mdblist_key=mdblist_key,
                           ids_only=True, fuzzy=offset != 0, use_facts=True, **filters)
    if offset:
        id_query = id_query.offset(offset)
        ids = (await db.execute(id_query.limit(limit))).scalars().all()
    else:
        # The substring/prefix stage can use the existing GIN indexes without
        # evaluating similarity for every row. Only fill the remainder with a
        # bounded KNN scan over the partial GiST indexes.
        stage1_ids = (await db.execute(id_query.limit(limit))).scalars().all()
        ids = list(stage1_ids)
        if len(ids) < limit:
            need = limit - len(ids)
            knn_limit = max(60, need * 4)
            title_facts = MEDIA_SEARCH_FACTS.alias('msf_knn_title')
            original_facts = MEDIA_SEARCH_FACTS.alias('msf_knn_original')
            title_knn = select(title_facts.c.id).where(
                title_facts.c.media_type == MediaType(media_type),
                title_facts.c.adult.is_(False),
            ).order_by(title_facts.c.title.op('<->')(term)).limit(knn_limit)
            original_knn = select(original_facts.c.id).where(
                original_facts.c.media_type == MediaType(media_type),
                original_facts.c.adult.is_(False),
                original_facts.c.original_title.is_not(None),
                original_facts.c.original_title != original_facts.c.title,
            ).order_by(original_facts.c.original_title.op('<->')(term)).limit(knn_limit)
            candidates = title_knn.union_all(original_knn).subquery('screen_search_knn')
            stage2 = local_query(
                media_type, term=term, show_anime=show_anime, mdblist_key=mdblist_key,
                ids_only=True, fuzzy=True, use_facts=True, **filters,
            )
            fact_from = stage2.get_final_froms()[0]
            stage2 = stage2.where(fact_from.c.id.in_(select(candidates.c.id)))
            if stage1_ids:
                stage2 = stage2.where(~fact_from.c.id.in_(stage1_ids))
            title_column = fact_from.c.title
            original_column = fact_from.c.original_title
            similarity = case(
                (or_(original_column.is_(None), original_column == title_column),
                 func.similarity(title_column, term)),
                else_=func.greatest(func.similarity(title_column, term),
                                    func.similarity(original_column, term)),
            )
            stage2 = stage2.order_by(
                None,
            ).order_by(similarity.desc(), fact_from.c.imdb_votes.desc().nulls_last(), fact_from.c.id).limit(need)
            ids.extend((await db.execute(stage2)).scalars().all())
    if not ids:
        return []
    by_id = {row.id: row for row in (await db.execute(select(Media).where(Media.id.in_(ids)))).scalars().all()}
    return [by_id[row_id] for row_id in ids if row_id in by_id]


def matches(item, *, media_type, genres, start, end, status, provider, region, min_score=0, min_runtime=0, excluded_genres=(), cinema=False, cinema_country=None, min_votes=0, min_popularity=0, require_release=False, require_poster=False, audience_curation=True, include_returning=True, include_rereleases=False):
    if item.get("adult"):
        return False
    if not DiscoveryPolicy(min_votes, min_popularity).accepts(item):
        return False
    if require_release and not has_release(item, media_type):
        return False
    if cinema and media_type=='movie' and not (any(value > date.today().isoformat() for value in theatrical_dates(item, cinema_country)) if status == 'upcoming' else has_cinema_release(item,cinema_country)):
        return False
    if (numeric(item.get("vote_average")) or 0) < min_score:
        return False
    if not matches_result_filters(item, media_type, min_runtime=min_runtime, excluded_genres=excluded_genres):
        return False
    ids = set(item.get("genre_ids", [])) | {
        g["id"] for g in item.get("genres", []) if isinstance(g, dict) and g.get("id")
    }
    if not set(genres).issubset(ids):
        return False
    released = item.get("release_date") or item.get("first_air_date") or ""
    if (start and released < start) or (end and (not released or released > end)):
        return False
    if status:
        if media_type == "movie":
            from core.release_events import future
            if not released or future(released, upcoming=item.get('release_upcoming', False) or item.get('status') in STATUSES['upcoming']) != (
                status == "upcoming"
            ):
                return False
        elif status == 'upcoming':
            from core.release_events import future
            if not future(released, upcoming=item.get('release_upcoming', False) or item.get('status') in STATUSES[status]):
                return False
        elif status in ('airing', 'returning'):
            from core.season_releases import current_airing_details
            active, _ = current_airing_details(item, ())
            if item.get('status') != 'Returning Series' or (released and released > date.today().isoformat()) or active != (status == 'airing'):
                return False
        elif item.get('status') not in STATUSES[status]:
            return False
    if provider:
        providers = (
            (item.get("watch/providers") or {}).get("results", {}).get(region, {})
        )
        if not any(
            p.get("provider_id") == provider
            for kind in ("flatrate", "free", "ads")
            for p in providers.get(kind, [])
        ):
            return False
    return True


def anime_visible(item, show_anime):
    if show_anime:
        return True
    from types import SimpleNamespace

    return not tracking_projection.is_anime(
        SimpleNamespace(
            tmdb_data={
                **item,
                "genres": [
                    {"name": GENRES.get(i, "")} for i in item.get("genre_ids", [])
                ]
                or item.get("genres", []),
            }
        )
    )


async def imdb_page(
    media_type, key, filters, page, *, mdblist_key=None, show_anime=True, feed_offset=None, cached_only=False
):
    if cached_only:
        rows = await asyncio.to_thread(mdblist_discovery.cached_rows, media_type, filters["sort"], mdblist_key, shared=True)
        if not rows:
            return None
        stale = False
    else:
        rows, stale = await mdblist_discovery.ranked_rows(media_type, filters["sort"], mdblist_key)
    semaphore = asyncio.Semaphore(6)
    needs_details = filters["provider"] or filters.get('status') in ('airing', 'returning') or (media_type=='movie' and filters.get('cinema'))
    get = tmdb.get_movie if media_type == "movie" else tmdb.get_show
    # Apply TMDB evidence where present without treating IMDb votes as TMDB
    # votes or missing evidence as a below-threshold vote or popularity.
    policy = DiscoveryPolicy(filters.get('min_votes', 0), filters.get('min_popularity', 0))
    predicate = {**{k: v for k, v in filters.items() if k != "sort"},
                 'min_popularity': 0, 'min_votes': 0}
    if (needs_details or filters.get('require_release')) and not key:
        raise ValueError("A TMDB key is needed for streaming filters")

    # Apply cached date/genre/status/adult/anime filters across the full feed first.
    basic = {**predicate, "provider": None, 'cinema':False, 'require_release':False}
    if filters.get('status') in ('airing', 'returning'):
        basic['status'] = ''  # The ranked feed lacks season/episode evidence.
    candidates = [
        dict(row)
        for row in rows
        if not wrestling_program(row)
        and policy.could_accept(row)
        and matches(row, media_type=media_type, **basic)
        and anime_visible(row, show_anime)
        and (filters.get('status') not in ('airing', 'returning') or row.get('status') in (None, 'Returning Series'))
    ]

    async def detail(row):
        async with semaphore:
            raw = await get(row["id"], api_key=key)
            item = {**row, **raw}
            item = {**item, "imdb_votes": row["imdb_votes"]}
            if wrestling_program(item) or not policy.could_accept(item) or not matches(
                item, media_type=media_type, **{**predicate, 'require_release': False}
            ) or not anime_visible(item, show_anime):
                return None
            return {
                **item,
                "imdb_id": row["imdb_id"],
                "imdb_score": row["imdb_score"],
                "imdb_votes": row["imdb_votes"],
            }

    if filters.get('require_release'):
        # Keep provider work bounded even when most ranked titles have no release.
        # A cursor resumes after the last consumed candidate without rescanning.
        offset = max(0, feed_offset if feed_offset is not None and feed_offset >= 0 else (page - 1) * PAGE_SIZE)
        items, next_offset = [], offset
        for start in range(offset, min(len(candidates), offset + PAGE_SIZE * 4), PAGE_SIZE):
            batch = candidates[start:start + PAGE_SIZE]
            if needs_details:
                batch = [item for item in await asyncio.gather(*(detail(row) for row in batch)) if item is not None]
            if filters.get('require_release'):
                await enrich_release_evidence(batch, media_type, key)
            accepted = {item['id']: item for item in batch if not filters.get('require_release') or has_release(item, media_type)}
            for index, row in enumerate(candidates[start:start + PAGE_SIZE], start):
                next_offset = index + 1
                if row['id'] in accepted:
                    items.append(accepted[row['id']])
                if len(items) == PAGE_SIZE:
                    break
            if len(items) == PAGE_SIZE:
                break
        return {'has_more': next_offset < len(candidates), 'scan_next': next_offset,
                'notice': 'Showing cached MDBList rankings.' if stale else None}, items
    if needs_details:
        # Scan in rank order until this page plus one matching title is found.
        # No empty intermediate pages, and no per-title MDBList requests.
        items = []
        target = page * PAGE_SIZE + 1
        for start in range(0, len(candidates), PAGE_SIZE):
            batch = await asyncio.gather(
                *(detail(row) for row in candidates[start : start + PAGE_SIZE])
            )
            items.extend(item for item in batch if item is not None)
            if len(items) >= target:
                break
        has_more = len(items) > page * PAGE_SIZE
        selected = items[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    else:
        offset = feed_offset if feed_offset is not None and feed_offset >= 0 else (page - 1) * PAGE_SIZE
        selected = candidates[offset:offset + PAGE_SIZE]
        has_more = len(candidates) > offset + PAGE_SIZE
        return {'has_more': has_more, 'ranked_offset': offset,
                'lookahead': candidates[offset + PAGE_SIZE] if has_more else None,
                'ranked_more': len(candidates) > offset + PAGE_SIZE + 1,
                'notice': 'Showing cached MDBList rankings.' if stale else None}, selected
    return {
        "has_more": has_more,
        "notice": "Showing cached MDBList rankings." if stale else None,
    }, selected


async def remote_page(
    term, media_type, key, filters, page, *, mdblist_key=None, show_anime=True, feed_offset=None
):
    if not term and (filters['sort'] in ('newest', 'upcoming') or filters.get('status') == 'upcoming'):
        from core.chronological_discovery import page as release_page
        return await release_page(media_type, key, filters,
            offset=feed_offset if feed_offset is not None and feed_offset >= 0 else (page - 1) * PAGE_SIZE,
            show_anime=show_anime, size=PAGE_SIZE)
    kind = "movie" if media_type == "movie" else "tv"
    if not term and filters["sort"] in IMDB_SORTS and filters.get('status') != 'upcoming' and not (filters.get('cinema') or filters.get('provider')):
        from core import screen_browse_cache

        async def load_ranked():
            return await imdb_page(media_type, key, filters, page, mdblist_key=mdblist_key,
                                   show_anime=show_anime, feed_offset=feed_offset)

        if (mdblist_key and not filters.get('require_release')
                and not filters.get('status')):
            offset = feed_offset if feed_offset is not None and feed_offset >= 0 else (page - 1) * PAGE_SIZE
            return await screen_browse_cache.ranked_page(media_type, filters, offset, mdblist_key, show_anime, load_ranked)
        return await load_ranked()
    if not key:
        raise ValueError("A TMDB key is needed for title search and discovery")
    if not term:
        async def discover(number):
            return await tmdb._get(
                f"{tmdb.TMDB_BASE}/discover/{kind}", headers=tmdb.get_headers(key),
                params=remote_params(media_type, page=number, **filters))

        # Discover applies regional availability without per-title requests.
        predicate = {**{k: v for k, v in filters.items() if k != 'sort'},
                     'provider': None, 'cinema': False}
        needs_details = media_type == 'series' and filters.get('status') in ('airing', 'returning', 'finished', 'cancelled')
        cheap = {**predicate, 'require_release': False}
        if needs_details:
            cheap['status'] = ''
        semaphore = asyncio.Semaphore(6)
        async def detail(item):
            async with semaphore:
                return await tmdb.get_show(item['id'], api_key=key)

        offset = feed_offset if feed_offset is not None and feed_offset >= 0 else (page - 1) * 2
        items, seen = [], set()
        data = {'has_more': False}
        # Fetch pairs concurrently and fill sparse pages before returning them.
        # The cursor consumes provider pages once, even after local exclusions.
        for _ in range(3):
            numbers = range(offset + 1, min(offset + 3, 501))
            if not numbers:
                break
            batches = await asyncio.gather(*(discover(number) for number in numbers))
            offset += len(batches)
            data = {**batches[0], 'has_more': offset < min(batches[0].get('total_pages', 1), 500), 'scan_next': offset}
            batch = []
            for response in batches:
                for item in response.get('results', []):
                    if item['id'] in seen:
                        continue
                    seen.add(item['id'])
                    if not wrestling_program(item) and matches(item, media_type=media_type, **cheap) and anime_visible(item, show_anime):
                        batch.append(dict(item))
            if needs_details:
                batch = await asyncio.gather(*(detail(item) for item in batch))
            if filters.get('require_release'):
                await enrich_release_evidence(batch, media_type, key)
            items.extend(item for item in batch if not wrestling_program(item) and matches(item, media_type=media_type, **predicate))
            if len(items) >= PAGE_SIZE or not data['has_more']:
                break
        return data, items
    from core.title_search import candidates
    # Curated search evaluates a bounded candidate selection, rather than
    # advertising hundreds of unverified pages that mostly fail the floor.
    # Broad Show all searches have zero floors and retain provider pagination.
    candidate_limit = 6 if filters.get('min_popularity') or filters.get('min_votes') else 500
    if page > candidate_limit:
        return {'page': candidate_limit, 'provider_more': False, 'has_more': False,
                'feed_next': -1, 'partial': True}, []
    data, items = await candidates(term, media_type, key, page)
    from core.catalog_search import enrich_search_categories
    await enrich_search_categories(items, media_type, key, filters.get('excluded_genres', ()), term=term)
    data = {**data, 'page': page,
            'provider_more': page < min(data.get('total_pages', 1), candidate_limit),
            'partial': data.get('total_pages', 1) > candidate_limit, 'feed_next': -1}
    data['has_more'] = data['provider_more']
    needs_details = filters['status'] in ('airing', 'returning', 'finished', 'cancelled') or filters['provider'] or (media_type == 'movie' and filters.get('cinema'))
    if needs_details:
        # Reject only known violations before paying for details. Missing fields
        # remain eligible for enrichment; explicit filters still run afterwards.
        from core.catalog_search import media_search_rank
        policy = DiscoveryPolicy(filters.get('min_votes', 0), filters.get('min_popularity', 0))
        selected = [item for item in items if not item.get('adult')
            and matches_result_filters(item, media_type, min_runtime=filters.get('min_runtime', 0),
                excluded_genres=filters.get('excluded_genres', ()))
            and anime_visible(item, show_anime)
            and (exact_title_match(term, item) or policy.could_accept(item))]
        # Corrections can append stronger matches beyond the original provider
        # page. Spend the detail budget on ranked, cheaply eligible candidates.
        selected = sorted(selected, key=lambda item: media_search_rank(term, item, media_type), reverse=True)[:20]
        semaphore = asyncio.Semaphore(4)
        async def detail(item):
            async with semaphore:
                return await (tmdb.get_movie if media_type == 'movie' else tmdb.get_show)(item['id'], api_key=key)
        items = await asyncio.gather(*(detail(item) for item in selected))
    predicate = {k: v for k, v in filters.items() if k != 'sort'}
    exact_filters = {**predicate, 'min_votes': 0, 'min_popularity': 0}
    return data, [item for item in items if matches(item, media_type=media_type,
                  **(exact_filters if exact_title_match(term, item) else predicate))]


async def known_screen_titles(db, media_type, ids):
    if not ids:
        return {}
    rows = (await db.execute(select(Media).where(
        Media.media_type == MediaType(media_type), Media.tmdb_id.in_(ids)))).scalars().all()
    return {row.tmdb_id: row for row in rows}


async def visible_ranked_page(db, media_type, filters, show_anime, header, rows, fetch, limit):
    from core.catalog_search import known_result_visible

    policy = DiscoveryPolicy(filters.get('min_votes', 0), filters.get('min_popularity', 0))
    selected, known = [], {}
    for batch in range(4):
        lookahead = header['lookahead']
        batch_rows = [*rows, lookahead] if lookahead else rows
        mapped = await known_screen_titles(db, media_type, {item['id'] for item in batch_rows})
        known.update(mapped)
        next_offset = header['ranked_offset']
        for item in batch_rows:
            next_offset += 1
            saved = mapped.get(item['id'])
            if saved is not None and (not policy.could_accept({**(saved.tmdb_data or {}), **item})
                    or not known_result_visible(item, saved, media_type, show_anime=show_anime,
                        min_runtime=filters.get('min_runtime', 0), excluded_genres=filters.get('excluded_genres', ()))):
                continue
            if len(selected) == limit:
                return {**header, 'has_more': True, 'scan_next': next_offset - 1}, selected, known
            selected.append(item)
        if not header['ranked_more'] or batch == 3:
            break
        await db.commit()
        try:
            header, rows = await fetch(next_offset)
        except mdblist_discovery.DiscoveryUnavailable:
            return {**header, 'has_more': True, 'scan_next': next_offset,
                    'notice': 'More ranked titles are temporarily unavailable.'}, selected, known
    return {**header, 'has_more': header['ranked_more'], 'scan_next': next_offset}, selected, known


def _legacy_allowed_by_catalogue(
    auth_vis,
    tmdb_id,
    media_type,
    *,
    show_anime,
    min_runtime=0,
    excluded_genres=(),
):
    av = auth_vis.get(tmdb_id) if tmdb_id else None
    if av is None:
        return True
    if av['adult'] or not av['source_active'] or not anime_visible(av, show_anime):
        return False
    return matches_result_filters(av, media_type, min_runtime=min_runtime, excluded_genres=excluded_genres)


async def _unified_local_screen_search(
    db,
    viewer,
    *,
    term,
    media_type,
    page,
    filters,
    show_anime,
    mdblist_key,
    keyset_bound,
    scope_digest,
    attach_context,
    context_media,
    membership_current,
    show_season,
    season_context_size,
    preview=False,
):
    """Single-session, zero-write, deduplicated CatalogueEntity + legacy Media search
    with live authoritative visibility checks and HMAC-signed keyset pagination."""
    from core import local_search_ram
    from core.browse_cursor import encode_keyset_cursor
    from core.catalog_search import known_result_visible, media_search_rank
    from core.quick_search_intent import score_screen_item
    from core.screen_local_search import (
        FIXED_CANDIDATE_WINDOW,
        authoritative_catalogue_visibility,
        local_screen_candidates,
    )

    public_page_key = None
    if not preview and context_media is None and local_search_ram.enabled(db):
        public_page_key = local_search_ram.make_key(
            db, 'browse_local_page', media_type, (term or '').strip().casefold(),
            int(page), keyset_bound, bool(show_anime), bool(show_season),
            int(season_context_size or 0), filters,
        )
        cached_page = local_search_ram.get(public_page_key)
        if cached_page is not None:
            # The cache contains only the viewer-neutral candidate projection.
            # Re-sign the cursor for this viewer and apply the small editor
            # overlay from the current request without repeating catalogue joins.
            cached_results = [dict(row) for row in cached_page.get('results', ())]
            cursor_key = cached_page.get('_cursor_key')
            cursor = (
                encode_keyset_cursor(scope_digest or '', tuple(cursor_key))
                if cursor_key and cached_page.get('has_more') else None
            )
            response_page = {
                key: value for key, value in cached_page.items()
                if not key.startswith('_')
            }
            response_page['cursor'] = cursor
            for row in cached_results:
                row.update(list_status=None, score=None, rating_mode='manual')
            membership_reused = False
            if viewer is not None and attach_context and cached_results:
                media_ids = {row['id'] for row in cached_results if row.get('id')}
                media_rows = list(await db.scalars(select(Media).where(Media.id.in_(media_ids)))) if media_ids else []
                membership_reused = await attach_browse_editor(
                    db, viewer, cached_results, media_rows,
                    membership_current=membership_current,
                )
            response_page['results'] = cached_results
            if membership_reused:
                response_page['membership_reused'] = True
            return response_page

    predicate = {k: v for k, v in filters.items() if k != 'sort'}
    exact_filters = {**predicate, 'min_votes': 0, 'min_popularity': 0}

    def _local_visible(item):
        if not anime_visible(item, show_anime):
            return False
        is_exact = exact_title_match(term, item) or bool(item.get('_exact_alias_match'))
        return matches(item, media_type=media_type, **(exact_filters if is_exact else predicate))

    sql_filters = {
        'min_runtime': filters.get('min_runtime', 0),
        'min_popularity': filters.get('min_popularity', 0),
        'min_votes': filters.get('min_votes', 0),
        'min_score': filters.get('min_score', 0),
        'genres': filters.get('genres'),
        'start': filters.get('start'),
        'end': filters.get('end'),
    }
    cat_items, cat_partial = await local_screen_candidates(
        db,
        term,
        media_type,
        min_runtime=filters.get('min_runtime', 0),
        excluded_genres=filters.get('excluded_genres'),
        tier1_only=bool(filters.get('min_popularity') or filters.get('min_votes')),
        predicate=_local_visible,
        sql_filters=sql_filters, preview=preview,
    )
    verified_no_uningested = False
    if not cat_items and keyset_bound is None:
        if preview:
            return None
        from core.tmdb_daily_export import has_uningested_candidates
        uningested = await has_uningested_candidates(
            db,
            term,
            media_type,
            min_popularity=float(filters.get('min_popularity') or 0.0),
        )
        if uningested is not False:
            return None
        verified_no_uningested = True

    # The first response only needs legacy visibility for the indexed candidates.
    # The complete page also searches legacy-only titles and owns pagination.
    legacy_all = []
    if not preview:
        legacy_all = await fetch_local_rows(db, media_type, term=term, show_anime=show_anime,
                                            mdblist_key=None, limit=FIXED_CANDIDATE_WINDOW + 1, **filters)
    legacy_partial = len(legacy_all) > FIXED_CANDIDATE_WINDOW
    legacy_rows = legacy_all[:FIXED_CANDIDATE_WINDOW]

    legacy_tmdb_ids = {m.tmdb_id for m in legacy_rows if m.tmdb_id}
    auth_vis = await authoritative_catalogue_visibility(db, media_type, legacy_tmdb_ids)

    media_by_tmdb = {m.tmdb_id: m for m in legacy_rows if m.tmdb_id}
    missing_cat_tmdb = {item['id'] for item in cat_items} - set(media_by_tmdb)
    preview_entries = {}
    if preview and missing_cat_tmdb:
        # Use the same deferred editor contract as browser membership snapshots.
        # Keep visibility, artwork and viewer status in a single bounded read.
        from models.tracking import TrackedEntry
        statement = select(Media.id, Media.media_type, Media.tmdb_id, Media.adult, Media.runtime,
            Media.release_date, Media.tmdb_data, Media.original_title, Media.poster_path).where(
            Media.media_type == MediaType(media_type), Media.tmdb_id.in_(missing_cat_tmdb))
        if viewer and not membership_current:
            statement = statement.outerjoin(TrackedEntry, and_(TrackedEntry.media_id == Media.id,
                TrackedEntry.user_id == viewer.id)).add_columns(TrackedEntry.status,
                TrackedEntry.rating_mode, TrackedEntry.manual_score, TrackedEntry.season_scores)
        for saved in await db.execute(statement):
            media_by_tmdb[saved.tmdb_id] = saved
            if viewer and not membership_current and saved.status:
                preview_entries[saved.id] = saved
    elif missing_cat_tmdb:
        media_by_tmdb.update(await known_screen_titles(db, media_type, missing_cat_tmdb))

    min_rt = filters.get('min_runtime', 0)
    excl_genres = filters.get('excluded_genres', ())

    unified = {}
    rejected_tmdb = set()

    for item in cat_items:
        tid = item['id']
        if item.get('adult') or not anime_visible(item, show_anime):
            rejected_tmdb.add(tid)
            continue
        media = media_by_tmdb.get(tid)
        if media is not None and not known_result_visible(
            item,
            media,
            media_type,
            show_anime=show_anime,
            min_runtime=min_rt,
            excluded_genres=excl_genres,
        ):
            rejected_tmdb.add(tid)
            continue
        row = {
            "id": media.id if media is not None else None,
            "release_event": item.get("release_event"),
            "release_season": item.get("release_season"),
            "release_country": item.get("release_country"),
            "tmdb_id": tid,
            "type": media_type,
            "title": item.get("title") or item.get("name"),
            "poster": item.get("poster_path"),
            "release_date": item.get("release_date") or item.get("first_air_date") or None,
            "year": (item.get("release_date") or item.get("first_air_date") or "")[:4],
            "tmdb_score": item.get("vote_average"),
            "imdb_score": item.get("imdb_score"),
            "imdb_id": item.get("imdb_id"),
            "genres": [GENRES.get(i, "") for i in item.get("genre_ids", [])]
                or [g.get('name', '') for g in item.get('genres', []) if isinstance(g, dict)],
        }
        metadata = {**(media.tmdb_data or {})} if media is not None else {}
        metadata.update(item)
        metadata.update(
            title=row.get('title'),
            original_title=(media.original_title or metadata.get('original_title')) if media is not None else metadata.get('original_title'),
            poster_path=row.get('poster'),
        )
        rank = media_search_rank(term, metadata, media_type)
        pop = numeric(metadata.get('popularity')) or 0.0
        votes = int(numeric(metadata.get('vote_count')) or 0)
        row['search_rank'] = rank
        row['intent_score'] = score_screen_item(term, metadata)
        row['_k'] = (int(round(rank * 1000)), int(round(pop * 1000)), votes, int(tid))
        unified[('tmdb', tid)] = (row, media, item)

    for media in legacy_rows:
        tid = media.tmdb_id
        ident = ('tmdb', tid) if tid else ('media', media.id)
        if ident in unified or (tid and tid in rejected_tmdb):
            continue
        if tid and not _legacy_allowed_by_catalogue(
            auth_vis,
            tid,
            media_type,
            show_anime=show_anime,
            min_runtime=min_rt,
            excluded_genres=excl_genres,
        ):
            continue
        row = tracking_projection.media_data(media)
        metadata = {**(media.tmdb_data or {})}
        metadata.update(
            title=row.get('title'),
            original_title=media.original_title or metadata.get('original_title'),
            poster_path=row.get('poster'),
        )
        rank = media_search_rank(term, metadata, media_type)
        pop = numeric(metadata.get('popularity')) or 0.0
        votes = int(numeric(metadata.get('vote_count')) or 0)
        tie = int(tid) if tid else -int(media.id)
        row['search_rank'] = rank
        row['intent_score'] = score_screen_item(term, metadata)
        row['_k'] = (int(round(rank * 1000)), int(round(pop * 1000)), votes, tie)
        unified[ident] = (row, media, None)

    if not unified and keyset_bound is None:
        if preview:
            return None
        if not verified_no_uningested:
            from core.tmdb_daily_export import has_uningested_candidates
            uningested = await has_uningested_candidates(
                db,
                term,
                media_type,
                min_popularity=float(filters.get('min_popularity') or 0.0),
            )
            verified_no_uningested = uningested is False
        if verified_no_uningested:
            return {
                "results": [],
                "page": page,
                "cursor": None,
                "has_more": False,
                "source": "local",
                "notice": None,
                "partial": False,
            }
        return None

    entries = sorted(unified.values(), key=lambda entry: entry[0]['_k'], reverse=True)
    if keyset_bound is not None:
        entries = [entry for entry in entries if entry[0]['_k'] < keyset_bound]

    has_more = len(entries) > PAGE_SIZE
    page_entries = entries[:PAGE_SIZE]
    next_key = page_entries[-1][0]['_k'] if has_more and page_entries else None
    next_cursor = (
        encode_keyset_cursor(scope_digest or '', next_key)
        if has_more and page_entries
        else None
    )

    results = []
    context_rows = []
    media_by_id = {}
    remote_by_id = {}
    for row, media, item in page_entries:
        row.pop('_k', None)
        results.append(row)
        if media is not None and media.id not in media_by_id:
            media_by_id[media.id] = media
            context_rows.append(media)
        if item is not None:
            remote_by_id[item['id']] = item

    if context_media is not None:
        context_media.update((media.id, media) for media in context_rows)
    if show_season:
        # Season context is public metadata, so include it in the shared page
        # before any viewer-specific editor state is attached.
        await attach_ranked_seasons(db, results[:season_context_size], media_by_id, remote_by_id, None)

    public_results = [dict(row) for row in results]
    response_results = [dict(row) for row in public_results]
    for row in response_results:
        row.update(list_status=None, score=None, rating_mode="manual")
    if preview:
        from core.tracking_rules import effective_score
        membership_reused = bool(viewer and membership_current)
        for row in response_results:
            saved = media_by_id.get(row['id'])
            if saved is not None:
                row['poster'] = row['poster'] or saved.poster_path
                row['editorDeferred'] = True
            entry = preview_entries.get(row['id'])
            if entry is not None:
                row.update(list_status=entry.status, rating_mode=entry.rating_mode,
                    score=effective_score(entry.rating_mode, entry.manual_score, entry.season_scores))
    else:
        membership_reused = attach_context and await attach_browse_editor(
            db, viewer, response_results, context_rows, membership_current=membership_current
        )

    response_page = {
        "results": response_results,
        "page": page,
        "cursor": next_cursor,
        "has_more": has_more,
        "source": "local",
        "notice": None,
        "partial": bool(cat_partial or legacy_partial),
        **({'membership_reused': True} if membership_reused else {}),
    }
    if public_page_key is not None:
        local_search_ram.set_result(
            public_page_key,
            {
                **{key: value for key, value in response_page.items()
                   if key not in {'results', 'membership_reused'}},
                'results': public_results,
                '_cursor_key': next_key,
            },
            is_empty=not public_results,
        )
    return response_page


async def browse_page(
    db,
    viewer,
    *,
    term,
    media_type,
    page,
    source,
    show_anime,
    key,
    mdblist_key=None,
    prefetched=None,
    cursor=None,
    event_view=False,
    attach_context=True,
    context_media=None,
    membership_current=False,
    season_context_size=0,
    ranked_limit=PAGE_SIZE,
    preview=False,
    **filters,
):
    """Compose one discovery response using a request-owned metadata session.

    This service commits before provider waits and after metadata publication;
    callers must finish unrelated writes before entering discovery.
    """
    from core.browse_cursor import (
        InvalidSearchCursor,
        encode_search_cursor,
        screen_search_scope,
        verify_keyset_cursor,
    )

    if filters['sort'] == 'upcoming':
        filters = {**filters, 'status': 'upcoming'}
    if term:
        filters = {**filters, 'require_release': False, 'require_poster': False}

    if preview:
        from core.config import settings as app_settings
        if (not app_settings.local_screen_search_enabled or len(term) < 2 or page != 1
                or cursor or source or event_view or not filters.get('audience_curation', True)
                or filters.get('status') or filters.get('provider') or filters.get('cinema')):
            return {'results': []}
        # No continuation or provider calls from the speculative read.
        result = await _unified_local_screen_search(db, viewer, term=term, media_type=media_type,
            page=1, filters=filters, show_anime=show_anime, mdblist_key=None, keyset_bound=None,
            scope_digest=None, attach_context=attach_context, context_media=None,
            membership_current=membership_current, show_season=False, season_context_size=0, preview=True)
        return result or {'results': []}

    is_keyset_cursor = isinstance(cursor, tuple) and len(cursor) == 5 and cursor[0] == 'keyset'
    scope_digest = None
    keyset_bound = None
    if is_keyset_cursor:
        scope_digest = screen_search_scope(
            term=term,
            media_type=media_type,
            filters=filters,
            show_anime=show_anime,
            viewer_id=viewer.id if viewer else None,
            event_view=event_view,
        )
        keyset_bound = verify_keyset_cursor(cursor, scope_digest)

    # A shelf only needs context for its visible six cards. None covers a full page.
    show_season = shows_seasons(media_type, filters) if season_context_size != 0 and media_type == 'series' else None
    if (not term and filters['sort'] in ('newest', 'upcoming')) or filters.get('status') == 'upcoming' or (term and event_view):
        if is_keyset_cursor:
            raise InvalidSearchCursor('Invalid search cursor')
        from core.release_browse import page as release_page
        if term and filters.get('status') != 'upcoming':
            filters = {**filters, 'audience_curation': False}
        if any(isinstance(value, str) for value in filters.get('genres', [])):
            source = 'local'
        return await release_page(db, viewer, media_type=media_type, filters=filters, key=key,
            show_anime=show_anime, page_number=page, cursor=cursor, source=source, prefetched=prefetched,
            term=term, event_view=event_view, attach_context=attach_context, show_season=show_season,
            context_media=context_media)
    notice = None
    remote = None
    named_genre = any(isinstance(value, str) for value in filters.get("genres", []))
    if named_genre:
        source = "local"  # Provider-specific names cannot become TMDB genre IDs.
    imdb_sort = not term and filters["sort"] in IMDB_SORTS and filters.get('status') != 'upcoming' and not (filters.get('cinema') or filters.get('provider'))
    available = bool(mdblist_key) if imdb_sort else bool(key)
    if source == "remote" and not available:
        raise ValueError("The metadata key is no longer available")
    can_unified_local = (
        bool(term)
        and source != "remote"
        and prefetched is None
        and filters.get('audience_curation', True)
        and not filters.get('provider')
        and not filters.get('cinema')
        and not filters.get('status')
        and ((page == 1 and cursor is None) or keyset_bound is not None)
    )
    if is_keyset_cursor and not can_unified_local:
        raise InvalidSearchCursor('Invalid search cursor')
    if can_unified_local:
        from core.config import settings as app_settings
        if is_keyset_cursor and not app_settings.local_screen_search_enabled:
            raise InvalidSearchCursor('Invalid search cursor')
        if app_settings.local_screen_search_enabled:
            unified_response = await _unified_local_screen_search(
                db,
                viewer,
                term=term,
                media_type=media_type,
                page=page,
                filters=filters,
                show_anime=show_anime,
                mdblist_key=mdblist_key,
                keyset_bound=keyset_bound,
                scope_digest=scope_digest or screen_search_scope(
                    term=term,
                    media_type=media_type,
                    filters=filters,
                    show_anime=show_anime,
                    viewer_id=viewer.id if viewer else None,
                    event_view=event_view,
                ),
                attach_context=attach_context,
                context_media=context_media,
                membership_current=membership_current,
                show_season=show_season,
                season_context_size=season_context_size,
            )
            if unified_response is not None:
                return unified_response
    screen_deep_cursor = cursor[1] if isinstance(cursor, tuple) and len(cursor) == 2 and cursor[0] == 'screen_deep' else None
    remote_position, local_position, feed_position = (
        (page, (page - 1) * PAGE_SIZE, 0 if page == 1 else -1)
        if screen_deep_cursor is not None or cursor is None
        else cursor
    )
    can_local_browse = (
        not term
        and source != "remote"
        and prefetched is None
        and not named_genre
        and filters.get('sort') in ('oldest', 'title')
        and filters.get('audience_curation', True)
        and not filters.get('provider')
        and not filters.get('cinema')
        and not filters.get('status')
    )
    if screen_deep_cursor is not None and not term:
        from core.screen_local_search import local_screen_keyset_browse
        local_items, next_deep, local_has_more = await local_screen_keyset_browse(
            db, media_type, sort=filters['sort'], filters=filters, show_anime=show_anime,
            cursor=screen_deep_cursor, limit=PAGE_SIZE,
        )
        remote = {
            '_local_catalogue': True,
            'has_more': local_has_more,
            'deep_cursor': next_deep,
        }
        items = local_items
    elif can_local_browse:
        from core.config import settings as app_settings
        if app_settings.local_screen_search_enabled:
            from core.screen_local_search import local_screen_keyset_browse
            local_items, next_deep, local_has_more = await local_screen_keyset_browse(
                db, media_type, sort=filters['sort'], filters=filters, show_anime=show_anime,
                cursor=None, limit=PAGE_SIZE,
            )
            if local_items or page > 1 or cursor is not None:
                remote = {
                    '_local_catalogue': True,
                    'has_more': local_has_more,
                    'deep_cursor': next_deep,
                }
                items = local_items
    if remote is None and source != "local" and available:
        if prefetched is None:
            await db.commit()
        try:
            if isinstance(prefetched, BaseException):
                raise prefetched
            remote, items = prefetched or await remote_page(
                term,
                media_type,
                key,
                filters,
                remote_position if term else page,
                mdblist_key=mdblist_key,
                show_anime=show_anime,
                feed_offset=feed_position,
            )
        except Exception:
            # Once a remote stream starts, don't silently change its pagination source.
            if source == "remote" or page > 1:
                raise
            notice = (
                "MDBList discovery is unavailable. Showing titles with cached IMDb data."
                if imdb_sort
                else "Discovery is unavailable. Showing the local catalogue."
            )
    elif not available and not named_genre:
        notice = (
            "Showing the local catalogue. Add an MDBList key in Settings to discover more."
            if imdb_sort
            else "Showing the local catalogue. Add a TMDB key in Settings to discover more."
        )
    if remote is None:
        # A feed may have been cached even when a metadata lookup failed.
        rows = await fetch_local_rows(
            db, media_type, term=term, show_anime=show_anime, mdblist_key=mdblist_key,
            offset=(page - 1) * PAGE_SIZE, limit=PAGE_SIZE + 1, **filters,
        )
        has_more = len(rows) > PAGE_SIZE
        page_rows = rows[:PAGE_SIZE]
        if page_rows:
            from core.screen_local_search import authoritative_catalogue_visibility
            auth_vis = await authoritative_catalogue_visibility(
                db, media_type, {m.tmdb_id for m in page_rows if m.tmdb_id}
            )
            page_rows = [
                m for m in page_rows
                if _legacy_allowed_by_catalogue(
                    auth_vis,
                    m.tmdb_id,
                    media_type,
                    show_anime=show_anime,
                    min_runtime=filters.get('min_runtime', 0),
                    excluded_genres=filters.get('excluded_genres', ()),
                )
            ]
        results = [tracking_projection.media_data(m) for m in page_rows]
        source = "local"
    else:
        ranked = 'ranked_offset' in remote
        if ranked:
            async def fetch_ranked(offset):
                return await remote_page('', media_type, key, filters, page, mdblist_key=mdblist_key,
                                         show_anime=show_anime, feed_offset=offset)

            remote, items, known_titles = await visible_ranked_page(
                db, media_type, filters, show_anime, remote, items, fetch_ranked, ranked_limit)
            known_titles = {item['id']: known_titles[item['id']] for item in items if item['id'] in known_titles}
        notice = remote.get("notice")
        source = "local" if remote.get("_local_catalogue") else "remote"
        has_more = remote.get("has_more", page < min(remote.get("total_pages", 1), 500))
        # Each stream advances independently; provider scans cannot skip local
        # matches or force the entire cached catalogue into one response.
        local = []
        if term and local_position >= 0:
            local = await fetch_local_rows(db, media_type, term=term, show_anime=show_anime,
                                           mdblist_key=mdblist_key, offset=local_position, limit=PAGE_SIZE + 1, **filters)
        local_more = len(local) > PAGE_SIZE
        local = local[:PAGE_SIZE]
        if local:
            from core.screen_local_search import authoritative_catalogue_visibility
            auth_vis = await authoritative_catalogue_visibility(
                db, media_type, {m.tmdb_id for m in local if m.tmdb_id}
            )
            local = [
                m for m in local
                if _legacy_allowed_by_catalogue(
                    auth_vis,
                    m.tmdb_id,
                    media_type,
                    show_anime=show_anime,
                    min_runtime=filters.get('min_runtime', 0),
                    excluded_genres=filters.get('excluded_genres', ()),
                )
            ]
        has_more = has_more or local_more
        local_ids = {m.tmdb_id for m in local if m.tmdb_id}
        results = [tracking_projection.media_data(m) for m in local]
        seen = set(local_ids)
        from core.catalog_search import title_ends_with_world_premiere
        for item in items:
            if (
                item.get("adult")
                or title_ends_with_world_premiere(item)
                or (item.get('release_event') or item['id']) in seen
                or not anime_visible(item, show_anime)
            ):
                continue
            seen.add(item.get('release_event') or item['id'])
            results.append(
                {
                    "id": None,
                    "release_event": item.get("release_event"),
                    "release_season": item.get("release_season"),
                    "release_country": item.get("release_country"),
                    "tmdb_id": item["id"],
                    "type": media_type,
                    "title": item.get("title") or item.get("name"),
                    "poster": item.get("poster_path"),
                    "release_date": item.get("release_date") or item.get("first_air_date") or None,
                    "year": (
                        item.get("release_date") or item.get("first_air_date") or ""
                    )[:4],
                    "tmdb_score": item.get("vote_average"),
                    "imdb_score": item.get("imdb_score"),
                    "imdb_id": item.get("imdb_id"),
                    "genres": [GENRES.get(i, "") for i in item.get("genre_ids", [])]
                        or [g.get('name','') for g in item.get('genres',[]) if isinstance(g,dict)],
                }
            )
        if not ranked:
            known_titles = {m.tmdb_id: m for m in local if m.tmdb_id}
            missing_ids = {r["tmdb_id"] for r in results if r.get("tmdb_id")} - known_titles.keys()
            if missing_ids:
                known_titles.update(await known_screen_titles(db, media_type, missing_ids))
        known = list(known_titles.values())
        remote_metadata = {item['id']: item for item in items}
        from core.catalog_search import known_result_visible
        if term and media_type == 'movie' and filters.get('min_runtime') and not remote.get('_local_catalogue'):
            from core.catalog_search import enrich_search_runtimes
            await enrich_search_runtimes(items, known_titles, key, min_runtime=filters['min_runtime'], db=db)
            rejected = {item['id'] for item in items if not matches_result_filters(item, media_type,
                min_runtime=filters['min_runtime'], excluded_genres=filters.get('excluded_genres', ()))}
            results = [row for row in results if row.get('tmdb_id') not in rejected]
        if not ranked:
            results = [row for row in results if row['tmdb_id'] not in known_titles or known_result_visible(
                remote_metadata.get(row['tmdb_id'], {}), known_titles[row['tmdb_id']], media_type,
                show_anime=show_anime, min_runtime=filters.get('min_runtime', 0), excluded_genres=filters.get('excluded_genres', ()))]
        mapping = {m.tmdb_id: m.id for m in known}
        for row in results:
            row["id"] = row.get("id") or mapping.get(row["tmdb_id"])
    for row in results:
        row.update(list_status=None, score=None, rating_mode="manual")
    context_rows = known if remote is not None else [media for media in rows if any(row.get('id') == media.id for row in results)]
    if context_media is not None:
        context_media.update((media.id, media) for media in context_rows)
    membership_reused = attach_context and await attach_browse_editor(
        db, viewer, results, context_rows, membership_current=membership_current)
    media_by_id = {media.id: media for media in context_rows} if term or show_season else {}
    remote_by_id = {item['id']: item for item in items} if remote is not None and (term or show_season) else {}
    if term:
        from core.catalog_search import media_search_rank
        from core.quick_search_intent import score_screen_item
        for row in results:
            media = media_by_id.get(row.get('id'))
            metadata = {**(media.tmdb_data or {})} if media else {}
            metadata.update(remote_by_id.get(row.get('tmdb_id'), {}))
            metadata.update(title=row.get('title'), original_title=(media.original_title or metadata.get('original_title')) if media else metadata.get('original_title'),
                            poster_path=row.get('poster'))
            row['search_rank'] = media_search_rank(term, metadata, media_type)
            row['intent_score'] = score_screen_item(term, metadata)
        results.sort(key=lambda row: row['search_rank'], reverse=True)
    if show_season:
        await attach_ranked_seasons(db, results[:season_context_size], media_by_id, remote_by_id,
                                    key if remote is not None else None)
    deep_cursor = remote.get('deep_cursor') if remote is not None else None
    # Seamless spillover from remote TMDB/MDBList feeds into local keyset SQL
    # when the remote provider hits its page/list ceiling and local search is enabled.
    if (
        not has_more
        and not term
        and remote is not None
        and not remote.get('_local_catalogue')
        and items
        and filters.get('sort') in ('popular', 'newest', 'score', 'trending')
        and not filters.get('provider')
        and not filters.get('cinema')
        and not filters.get('status')
        and not named_genre
    ):
        from core.config import settings as app_settings
        if app_settings.local_screen_search_enabled:
            from core.screen_local_search import screen_deep_cursor_from_item
            handoff = screen_deep_cursor_from_item(
                media_type, filters['sort'], filters, show_anime, PAGE_SIZE, items[-1], 0,
            )
            if handoff:
                has_more = True
                deep_cursor = handoff
    return {
        "results": results,
        "page": page,
        "cursor": deep_cursor if deep_cursor and has_more else (
            encode_search_cursor(
                remote.get('page',remote_position)+1 if remote.get('provider_more',False) else 501,
                local_position+PAGE_SIZE if local_more else -1,remote.get('feed_next',-1)
            ) if term and remote is not None and has_more else (
                encode_search_cursor(501, remote['local_browse_next'], -1)
                if remote is not None and 'local_browse_next' in remote and has_more else (
                    encode_search_cursor(1, -1, remote['scan_next'])
                    if remote is not None and 'scan_next' in remote and has_more else None
                )
            )
        ),
        "has_more": has_more,
        "source": source,
        "notice": notice,
        "partial": remote.get('partial', False) if remote else False,
        **({'membership_reused': True} if membership_reused else {}),
    }


async def attach_browse_editor(db, viewer, results, media_rows, *, membership_current):
    from core.tracking_editor import apply_editor_artwork, attach_editor_context

    if membership_current and results:
        by_id = {media.id: media for media in media_rows}
        if all(row.get('id') in by_id for row in results):
            for row in results:
                apply_editor_artwork(row, by_id[row['id']], include_background=True)
            return True
    await attach_editor_context(db, viewer, results, media_rows=media_rows)
    return False


async def browse_window(db, viewer, *, target, disconnected, membership_current=False, **options):
    """Deliver the same ordered viewport with one viewer-context read."""
    from core.browse_cursor import decode_search_cursor

    if await disconnected():
        return None
    media_by_id = {}
    first = await browse_page(db, viewer, **options, attach_context=False, context_media=media_by_id)
    last = first
    merged = {}
    notice = first.get('notice')
    incomplete = False
    for step in range(6):
        merged.update((row.get('release_event') or (row['type'], row.get('tmdb_id') or row.get('id')), row)
                      for row in last['results'])
        if step == 5 or not last['has_more'] or len(merged) >= target or last['page'] >= 500:
            break
        if await disconnected():
            return None
        next_options = {**options, 'page': last['page'] + 1, 'source': last['source'],
                        'cursor': decode_search_cursor(last.get('cursor'))}
        try:
            last = await browse_page(db, viewer, **next_options, attach_context=False, context_media=media_by_id)
        except Exception:
            if not merged:
                raise
            await db.rollback()
            notice = 'More titles are temporarily unavailable.'
            incomplete = True
            break
        notice = last.get('notice') or notice
    if await disconnected():
        return None
    results = sorted(merged.values(), key=lambda row: row.get('search_rank', 0), reverse=True)
    # A rollback expires ORM rows. Re-read only the returned titles on a
    # failed continuation so the last good window still carries editor state.
    if incomplete:
        if viewer is not None and 'id' in inspect(viewer).expired_attributes:
            await db.refresh(viewer, ['id'])
        ids = {row['id'] for row in results if row.get('id')}
        media_by_id = {media.id: media for media in await db.scalars(select(Media).where(Media.id.in_(ids)))} if ids else {}
    media_rows = [media_by_id[identity] for identity in
                  dict.fromkeys(row.get('id') for row in results) if identity in media_by_id]
    reused = await attach_browse_editor(db, viewer, results, media_rows, membership_current=membership_current)
    return {**last, 'results': results, 'notice': notice, 'windowed': True, 'window_incomplete': incomplete,
            **({'membership_reused': True} if reused else {})}


async def local_providers(db, region):
    now = time.monotonic()
    cached = _LOCAL_PROVIDER_CACHE.get(region)
    if cached and cached[0] > now:
        return [dict(row) for row in cached[1]]
    lock = _LOCAL_PROVIDER_LOCKS.setdefault(region, asyncio.Lock())
    if lock.locked():
        await db.commit()
    async with lock:
        now = time.monotonic()
        cached = _LOCAL_PROVIDER_CACHE.get(region)
        if cached and cached[0] > now:
            return [dict(row) for row in cached[1]]
        rows = await db.execute(
            text("""
            SELECT DISTINCT (provider->>'provider_id')::integer AS id, provider->>'provider_name' AS name
            FROM media, LATERAL jsonb_path_query(tmdb_data->'watch_providers', CAST(:path AS jsonpath)) AS provider
            WHERE media_type IN ('movie', 'series')
              AND tmdb_data ? 'watch_providers'
              AND provider->>'provider_id' ~ '^[0-9]+$'
              AND provider->>'provider_name' IS NOT NULL
            ORDER BY name
        """),
            {"path": f"$.{region}.** ? (@.provider_id != null && @.provider_name != null)"},
        )
        result = [dict(row) for row in rows.mappings()]
        _LOCAL_PROVIDER_CACHE[region] = (now + 1800, result)
        return [dict(row) for row in result]


_LOCAL_PROVIDER_CACHE: dict[str, tuple[float, list[dict]]] = {}
_LOCAL_PROVIDER_LOCKS: dict[str, asyncio.Lock] = {}


def clear_local_providers_cache() -> None:
    _LOCAL_PROVIDER_CACHE.clear()
