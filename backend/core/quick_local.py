"""Bounded first paint. Complete search handles aliases, broader matches and providers."""
import asyncio
import logging
import time
from functools import lru_cache
from types import SimpleNamespace

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from core.browse import anime_visible, matches
from core.catalog_search import (alternate_numerals, known_result_visible, media_search_rank, result_filter_values,
                                 title_ends_with_world_premiere)
from core.config import settings
from core.contributor_evidence import verification_policy
from core.discovery_policy import screen_thresholds
from core.discovery_policy import numeric
from core.game_access import allowed
from core.game_discovery import mapped_results
from core.game_local_browse import ranked_preview_cards
from core.game_search import matches_partial, normalized
from core.local_contributor_search import local_results, prefix_bounds
from core.quick_search_intent import score_screen_item
from core.screen_local_search import _normalize_origin_countries, _normalize_production_countries
from models.base import MediaType

_CTS_FALLBACK_COOLDOWN_SECONDS = 60.0
_cts_fallback_until = 0.0


@lru_cache(maxsize=24)
def title_query(kinds, size, *, equivalents=False):
    branches = []
    for kind in kinds:
        predicate = (f'left(lower(name),{size})=:term' if size <= 4 else
                     'lower(name) ~>=~ :term AND lower(name) ~<~ :upper')
        conditions = ((('lower(name)=ANY(CAST(:names AS text[]))', 6),) if equivalents
                      else (('lower(name)=:term', 2), (predicate, 6)))
        for condition, limit in conditions:
            branches.append(f"""(SELECT id FROM catalogue_entities
                WHERE kind='{kind}' AND {condition}
                ORDER BY quick_title_weight(kind,attributes) DESC,id LIMIT {limit})""")
    return text(f"""
        WITH candidates AS MATERIALIZED ({' UNION '.join(branches)})
        SELECT e.id,e.kind,e.name,e.image_url,e.attributes,
           (SELECT external_id FROM catalogue_identities WHERE entity_id=e.id
              AND namespace=CASE WHEN e.kind='game' THEN 'igdb.game' ELSE 'tmdb.'||e.kind END
            ORDER BY id LIMIT 1) AS native
        FROM candidates c JOIN catalogue_entities e USING(id)
    """)


# One read for this viewer and both kinds of legacy visibility evidence.
# Keep TMDB ids scoped by type. The same number can identify a movie and a series.
_VISIBILITY = text("""
    WITH saved AS (
        SELECT id,CAST(media_type AS text) AS media_type,tmdb_id,adult,runtime,release_date,tmdb_data
        FROM media
        WHERE (media_type='movie' AND tmdb_id=ANY(CAST(:movies AS integer[])))
           OR (media_type='series' AND tmdb_id=ANY(CAST(:series AS integer[])))
    )
    SELECT s.*,p.minimum_movie_runtime,p.excluded_categories,
        (SELECT show_anime FROM global_settings WHERE id=1) AS show_anime,
        (SELECT preferences->'hide_erotic_games' FROM user_settings WHERE user_id=:viewer) AS hide_erotic
    FROM (SELECT CAST(:viewer AS integer) AS id) v
    LEFT JOIN user_profiles p ON p.user_id=v.id LEFT JOIN saved s ON true
""")


async def prepare_search(factory):
    """Prepare policy queries on one pool connection without reading any account or titles."""
    try:
        async with asyncio.timeout(1), factory() as db:
            await verification_policy(db, None)
            await db.execute(_VISIBILITY, {'viewer':None, 'movies':[], 'series':[]})
    except (TimeoutError, SQLAlchemyError, OSError):
        logging.getLogger(__name__).warning('Local search will initialize on first use', exc_info=True)


async def visibility(db, viewer, rows):
    ids = {kind: [int(r.native) for r in rows if r.kind == kind] for kind in ('movie', 'series')}
    evidence = (await db.execute(_VISIBILITY, {'viewer':viewer.id, 'movies':ids['movie'],
                                               'series':ids['series']})).all()
    prefs = evidence[0]
    policy = {'show_anime':prefs.show_anime is not False,
              'filters':result_filter_values(prefs.minimum_movie_runtime, prefs.excluded_categories)}
    saved = {(r.media_type, r.tmdb_id): SimpleNamespace(
        id=r.id, media_type=MediaType(r.media_type), adult=r.adult, runtime=r.runtime,
        release_date=r.release_date, tmdb_data=r.tmdb_data) for r in evidence if r.id is not None}
    return policy, saved, not allowed(viewer) or prefs.hide_erotic is not False


def screen_cards(term, kind, rows, policy, saved):
    visible = []
    for r in rows:
        attrs = dict(r.attributes or {})
        attrs['vote_average'] = numeric(attrs.get('vote_average'))
        for field in ('release_date', 'first_air_date'):
            if attrs.get(field) is not None and not isinstance(attrs[field], str):
                attrs[field] = None
        for field in ('genre_ids', 'genres'):
            if not isinstance(attrs.get(field), list):
                attrs[field] = []
        attrs['genre_ids'] = [value for value in attrs['genre_ids']
                              if isinstance(value, (int, str))]
        if (attrs.get('source_active') is False or attrs.get('adult')
                or title_ends_with_world_premiere({**attrs, 'title': r.name, 'name': r.name})):
            continue
        item = {**attrs, 'title' if kind == 'movie' else 'name': r.name,
                'origin_country': _normalize_origin_countries(attrs),
                'production_countries': _normalize_production_countries(attrs)}
        exact = normalized(term) == normalized(r.name)
        if not anime_visible(item, policy['show_anime']) or not matches(
            item, media_type=kind, genres=[], start=None, end=None, status='', provider=None,
            region='US', **policy['filters'], **screen_thresholds('search', unfiltered=exact)):
            continue
        native = int(r.native)
        media = saved.get((kind, native))
        if media and not known_result_visible(item, media, kind, show_anime=policy['show_anime'],
                                             **policy['filters']):
            continue
        released = item.get('release_date') or item.get('first_air_date') or ''
        visible.append(dict(id=media.id if media else None, tmdb_id=native, type=kind, title=r.name,
                            poster=r.image_url, year=released[:4], release_date=released or None,
                            search_rank=media_search_rank(term, item, kind),
                            intent_score=score_screen_item(term, item)))
    return sorted(visible, key=lambda row: (-row['search_rank'], row['tmdb_id']))[:4]


async def game_cards(db, term, rows, hide):
    if not rows:
        return []
    cards = [dict(external_id=str(card['igdb_id']), name=card['title'], image_url=card['poster'],
                  release_date=card['release_date'], game_class=card['game_class'],
                  is_erotic=card['is_erotic'],
                  rating_count=card.get('rating_count'), hypes=card.get('hypes'),
                  total_rating=card.get('total_rating'))
             for card in await ranked_preview_cards(db, term, rows)]
    return (await mapped_results(db, cards, 4, hide, query=term))['results']


async def title_candidates(db, term, kinds, *, typo_only=False):
    """Share prefix, exact, acronym and token-checked typo retrieval across both search surfaces."""
    from core import local_search_ram, ram_warmer
    from core.title_search_index import cts_available, fetch_quick_titles_cts, fetch_screen_candidates_fast

    cache_key = local_search_ram.make_key(
        db, 'quick_titles', (term or '').strip().casefold(), tuple(kinds), bool(typo_only),
    )
    if cache_key is not None:
        if not typo_only:
            ram_warmer.record_touch('search_quick', (term or '').strip().casefold())
        cached = local_search_ram.get(cache_key)
        if cached is not None:
            return [SimpleNamespace(**row) for row in cached]

    global _cts_fallback_until
    use_cts = await cts_available(db) and time.monotonic() >= _cts_fallback_until
    screen_kinds = tuple(kind for kind in kinds if kind in ('movie', 'series'))

    async def entity_lookup(value):
        rows = []
        if screen_kinds:
            compact_rows, _ = await fetch_screen_candidates_fast(
                db, value, list(screen_kinds), branch_limit=12, sql_filters={}
            )
            for entity, ids in compact_rows:
                native = ids.get(f'tmdb.{entity.kind}', '')
                rows.append(SimpleNamespace(
                    id=entity.id, kind=entity.kind, name=entity.name,
                    image_url=entity.image_url, attributes=entity.attributes,
                    native=native,
                ))
        game_kinds = tuple(kind for kind in kinds if kind == 'game')
        if game_kinds:
            game_value, game_upper = prefix_bounds(value)
            rows.extend((await db.execute(title_query(game_kinds, min(5, len(game_value))),
                                          {'term': game_value, 'upper': game_upper})).all())
        return rows

    async def lookup(value):
        global _cts_fallback_until
        nonlocal use_cts
        if use_cts:
            try:
                return await fetch_quick_titles_cts(db, value, kinds)
            except SQLAlchemyError:
                # The compact projection is an optimization. Fall back to the
                # existing entity query if its schema or indexes are stale.
                logging.getLogger(__name__).warning(
                    "Compact quick title search failed; using entity fallback", exc_info=True
                )
                await db.rollback()
                use_cts = False
                _cts_fallback_until = time.monotonic() + _CTS_FALLBACK_COOLDOWN_SECONDS
        return await entity_lookup(value)

    if typo_only:
        rows = []
    else:
        try:
            rows = await lookup(term)
        except (SQLAlchemyError, TypeError, ValueError, AttributeError):
            logging.getLogger(__name__).warning(
                "Local quick title search failed; returning an empty title preview", exc_info=True
            )
            _cts_fallback_until = time.monotonic() + _CTS_FALLBACK_COOLDOWN_SECONDS
            rows = []
    # Prefix indexes cannot reach a leading article or another numeral spelling.
    # Try exact equivalent names together before falling back to a broad stem.
    if not rows and (alternate := alternate_numerals(term)):
        names = {alternate.lower(), term.lower()}
        names.update('the ' + name for name in tuple(names) if not name.startswith('the '))
        if use_cts:
            try:
                rows = await fetch_quick_titles_cts(db, term, kinds, equivalents=sorted(names))
            except SQLAlchemyError:
                logging.getLogger(__name__).warning(
                    "Compact quick title search failed; using entity fallback", exc_info=True
                )
                await db.rollback()
                use_cts = False
                _cts_fallback_until = time.monotonic() + _CTS_FALLBACK_COOLDOWN_SECONDS
                rows = await entity_lookup(term)
        else:
            rows = (await db.execute(title_query(kinds, 5, equivalents=True),
                                     {'names': sorted(names)})).all()
    if not rows and len(term) >= 5:
        rows = [r for r in await lookup(term[:3]) if matches_partial(term, r.name)]
    result = [r for r in rows if r.native and r.native.isdecimal() and 0 < int(r.native) <= 2147483647]
    if cache_key is not None:
        serialized = [
            {
                'id': r.id,
                'kind': r.kind,
                'name': r.name,
                'image_url': r.image_url,
                'attributes': r.attributes,
                'native': r.native,
            }
            for r in result
        ]
        local_search_ram.set_result(cache_key, serialized, is_empty=not serialized)
    return result


async def suggestions(db, viewer, term, screen, games, area):
    if len(term) < 2 or not (screen or games):
        return {}

    results = {}
    title_policy = None

    if area in ('titles', 'all'):
        kinds = ('movie', 'series') if screen and settings.local_screen_search_enabled else ()
        if games and settings.local_igdb_available:
            kinds += ('game',)
        if kinds:
            rows = await title_candidates(db, term, kinds)
            if rows:
                title_policy, saved, hide = await visibility(db, viewer, rows)
                for kind in kinds:
                    candidates = [r for r in rows if r.kind == kind]
                    if kind == 'game':
                        results[kind] = await game_cards(db, term, candidates, hide)
                    else:
                        results[kind] = screen_cards(term, kind, candidates, title_policy, saved)

    if area in ('contributors', 'all'):
        credits = games and allowed(viewer)
        if settings.local_contributor_search_enabled and (screen or credits):
            domain = 'all' if screen and credits else 'movies_series' if screen else 'game'
            names = await local_results(
                db, viewer, term, 'all', domain, True, preview=True,
                policy=title_policy if area == 'all' else None,
            )
            if names and names.get('results'):
                results.update(names['results'])

    return results
