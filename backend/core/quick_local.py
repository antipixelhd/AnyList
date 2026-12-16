"""Bounded first paint. Complete search handles aliases, broader matches and providers."""
from functools import lru_cache

from sqlalchemy import text

from core.browse import anime_visible, known_screen_titles, matches
from core.catalog_search import known_result_visible, media_search_rank
from core.config import settings
from core.contributor_evidence import verification_policy
from core.discovery_policy import screen_thresholds
from core.game_access import allowed
from core.game_content import hide_erotic_games
from core.game_discovery import mapped_results
from core.game_local_browse import entity_to_card, _verified_expansion_entity_ids
from core.game_search import matches_partial, normalized
from core.local_contributor_search import local_results, prefix_bounds
from core.screen_local_search import _normalize_origin_countries, _normalize_production_countries


@lru_cache(maxsize=24)
def title_query(kinds, size):
    branches = []
    for kind in kinds:
        predicate = (f'left(lower(name),{size})=:term' if size <= 4 else
                     'lower(name) ~>=~ :term AND lower(name) ~<~ :upper')
        for condition, limit in (('lower(name)=:term', 2), (predicate, 6)):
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


async def screen_cards(db, term, kind, rows, policy):
    if not rows:
        return []
    saved = await known_screen_titles(db, kind, {int(r.native) for r in rows})
    visible = []
    for r in rows:
        attrs = r.attributes or {}
        if attrs.get('source_active') is False or attrs.get('adult'):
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
        media = saved.get(native)
        if media and not known_result_visible(item, media, kind, show_anime=policy['show_anime'],
                                             **policy['filters']):
            continue
        released = item.get('release_date') or item.get('first_air_date') or ''
        visible.append(dict(id=media.id if media else None, tmdb_id=native, type=kind, title=r.name,
                            poster=r.image_url, year=released[:4], release_date=released or None,
                            search_rank=media_search_rank(term, item, kind)))
    return sorted(visible, key=lambda row: (-row['search_rank'], row['tmdb_id']))[:4]


async def game_cards(db, viewer, term, rows):
    if not rows:
        return []
    hide = await hide_erotic_games(db, viewer.id) if allowed(viewer) else True
    verified = await _verified_expansion_entity_ids(db, [
        r for r in rows if (r.attributes or {}).get('game_class') == 'expansion'])
    cards = []
    for r in rows:
        card = entity_to_card(r, r.native, expansions=True, verified_expansions=verified)
        if card:
            cards.append(dict(external_id=r.native, name=r.name, image_url=r.image_url,
                              release_date=card['release_date'], game_class=card['game_class'],
                              is_erotic=card['is_erotic'], ratings=card.get('rating_count') or 0))
    cards.sort(key=lambda c: (normalized(c['name']) != normalized(term), -c['ratings'], c['external_id']))
    return (await mapped_results(db, cards, 4, hide))['results']


async def suggestions(db, viewer, term, screen, games, area):
    if len(term) < 2 or not (screen or games):
        return {}
    if area == 'contributors':
        credits = games and allowed(viewer)
        if not settings.local_contributor_search_enabled or not (screen or credits):
            return {}
        domain = 'all' if screen and credits else 'movies_series' if screen else 'game'
        names = await local_results(db, viewer, term, 'all', domain, True, preview=True)
        return names['results'] if names else {}

    kinds = ('movie', 'series') if screen and settings.local_screen_search_enabled else ()
    if games and settings.local_igdb_available:
        kinds += ('game',)
    if not kinds:
        return {}

    async def lookup(value):
        value, upper = prefix_bounds(value)
        return (await db.execute(title_query(kinds, min(5, len(value))),
                                 {'term': value, 'upper': upper})).all()

    rows = await lookup(term)
    if not rows and len(term) >= 5:
        rows = [r for r in await lookup(term[:3]) if matches_partial(term, r.name)]
    results = {}
    policy = await verification_policy(db, viewer) if any(r.kind != 'game' for r in rows) else None
    for kind in kinds:
        candidates = [r for r in rows if r.kind == kind and r.native and r.native.isdecimal()]
        if kind == 'game':
            results[kind] = await game_cards(db, viewer, term, candidates)
        else:
            results[kind] = await screen_cards(db, term, kind, candidates, policy)
    return results
