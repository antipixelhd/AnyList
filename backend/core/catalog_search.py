"""Shared catalogue filters, release evidence and conservative remote typo recovery."""

import re
import math
import asyncio
import hashlib
import unicodedata
from difflib import SequenceMatcher
from functools import lru_cache

from sqlalchemy import Float, func
from core.result_categories import AWARDS_SHOW, CATEGORY_ALIASES, default_excluded_categories
from core import tmdb

# A budget-exhausted batch must not impose the same wait on every keystroke.
# This is retry scheduling, never evidence that a title fails the runtime rule.
_runtime_retry = tmdb._TTLCache(maxsize=512)
_RUNTIME_RETRY_SECONDS = 30
_category_retry = tmdb._TTLCache(maxsize=512)
_CATEGORY_RETRY_SECONDS = 30
_category_evidence = tmdb._TTLCache(maxsize=512, budget_name="catalog_category_evidence")
_CATEGORY_EVIDENCE_SECONDS = 1800


# Search spelling is deliberately kept separate from provider identity keys.
# It is used only for matching and ranking user-entered text.
_ROMAN_NUMERALS = {
    'i': 1, 'ii': 2, 'iii': 3, 'iv': 4, 'v': 5, 'vi': 6, 'vii': 7,
    'viii': 8, 'ix': 9, 'x': 10, 'xi': 11, 'xii': 12, 'xiii': 13,
    'xiv': 14, 'xv': 15, 'xvi': 16, 'xvii': 17, 'xviii': 18,
    'xix': 19, 'xx': 20, 'xxi': 21, 'xxii': 22, 'xxiii': 23,
    'xxiv': 24, 'xxv': 25, 'xxvi': 26, 'xxvii': 27, 'xxviii': 28,
    'xxix': 29, 'xxx': 30,
}
_LEADING_ARTICLES = {'the', 'a', 'an'}


def _search_token(value: str) -> str:
    value = ''.join(char for char in unicodedata.normalize('NFKD', value.casefold())
                    if not unicodedata.combining(char))
    if value.isdecimal():
        return str(int(value))
    if value in _ROMAN_NUMERALS:
        return str(_ROMAN_NUMERALS[value])
    return value


@lru_cache(maxsize=8192)
def search_normalize(value) -> str:
    """Normalize display text for intent matching without changing identities.

    Leading articles and punctuation are presentation differences. Standalone
    Roman and Arabic numerals are equivalent, which lets ``Witcher 4`` match
    ``The Witcher IV`` while leaving the stored title untouched.
    """
    if not value:
        return ''
    folded = unicodedata.normalize('NFKD', str(value).casefold())
    folded = ''.join(char for char in folded if not unicodedata.combining(char))
    tokens = [_search_token(token) for token in re.findall(r'[^\W_]+', folded)]
    while tokens and tokens[0] in _LEADING_ARTICLES:
        tokens.pop(0)
    return ' '.join(token for token in tokens if token)


def search_token_similarity(left: str, right: str) -> float:
    """Return a conservative near-spelling score for one search token."""
    left, right = search_normalize(left), search_normalize(right)
    if not left or not right:
        return 0.0
    if left.isdecimal() or right.isdecimal():
        return 1.0 if left == right else 0.0
    if left == right or right.startswith(left):
        return 1.0
    if left[0] != right[0] or abs(len(left) - len(right)) > 3:
        return 0.0
    return SequenceMatcher(None, left, right).ratio()


def fuzzy_name_match(query: str, name: str, *, threshold: float = .72) -> bool:
    """Match every query token against a distinct-ish name token.

    The first-letter and length guards make the slightly lower threshold useful
    for ordinary close misspellings such as Patterson/Pattinson without turning
    short prefixes into broad matches.
    """
    query_tokens = search_normalize(query).split()
    name_tokens = search_normalize(name).split()
    if not query_tokens or not name_tokens:
        return False
    options = [[index for index, part in enumerate(name_tokens)
                if search_token_similarity(token, part) >= threshold]
               for token in query_tokens]
    if any(not choices for choices in options):
        return False
    matched = [-1] * len(name_tokens)
    def augment(query_index, seen):
        for name_index in options[query_index]:
            if seen[name_index]:
                continue
            seen[name_index] = True
            if matched[name_index] == -1 or augment(matched[name_index], seen):
                matched[name_index] = query_index
                return True
        return False
    return all(augment(query_index, [False] * len(name_tokens))
               for query_index in range(len(query_tokens)))


def title_ends_with_world_premiere(item: dict) -> bool:
    """Return true for a title/name whose final words are World Premiere."""
    # TMDB occasionally appends punctuation or whitespace to display names.
    return any(re.search(r"\bworld\s+premiere[^\w]*$", str(item.get(field) or ""), re.IGNORECASE)
               for field in ("title", "name", "original_title", "original_name"))


def media_is_world_premiere(media) -> bool:
    """Return true when a stored Media row represents a disallowed World Premiere."""
    if media is None:
        return False
    tmdb_data = getattr(media, 'tmdb_data', None) or {}
    return title_ends_with_world_premiere({
        'title': getattr(media, 'title', None),
        'original_title': getattr(media, 'original_title', None),
    }) or (isinstance(tmdb_data, dict) and title_ends_with_world_premiere(tmdb_data))


async def result_filters(db, viewer):
    """Read all account result filters together; never partition provider caches."""
    from sqlalchemy import select
    from models.profile import UserProfileData
    if viewer is None:
        return result_filter_values(None, None)
    row = (await db.execute(select(UserProfileData.minimum_movie_runtime,
                                  UserProfileData.excluded_categories).where(UserProfileData.user_id == viewer.id))).first()
    return result_filter_values(row.minimum_movie_runtime, row.excluded_categories) if row else result_filter_values(None, None)


def browse_result_filters(minimum_runtime, excluded_categories, *, surface, unfiltered=False):
    from core.discovery_policy import BROWSE_MIN_RUNTIME, screen_thresholds

    filters = {'min_runtime': 0, 'excluded_genres': []}
    if not unfiltered:
        filters = result_filter_values(minimum_runtime, excluded_categories)
        if surface != 'search':
            filters['min_runtime'] = 0 if surface == 'upcoming' else BROWSE_MIN_RUNTIME
    return {**filters, **screen_thresholds(surface, unfiltered=unfiltered)}


def result_filter_values(minimum_runtime, excluded_categories):
    if minimum_runtime is None:
        return dict(min_runtime=30, excluded_genres=default_excluded_categories())
    return dict(min_runtime=minimum_runtime, excluded_genres=excluded_categories or [])


def title_runtime(item):
    try:
        value = float(item.get('runtime') or 0)
        return value if value > 0 and math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def known_result_metadata(item, media):
    saved = media.tmdb_data or {}
    merged = {**saved, **item, 'runtime': title_runtime(item) or media.runtime or saved.get('runtime')}
    released = 'first_air_date' if media.media_type.value == 'series' else 'release_date'
    if not merged.get(released):
        merged[released] = media.release_date
    if item.get('genre_ids') is not None and 'genres' not in item:
        merged.pop('genres', None)
    return merged


def known_result_visible(item, media, media_type, *, show_anime, min_runtime=0, excluded_genres=()):
    """A partial provider row cannot erase restrictions on an existing title."""
    from core.browse import anime_visible
    saved = {**(media.tmdb_data or {}), 'runtime': media.runtime or (media.tmdb_data or {}).get('runtime')}
    merged = known_result_metadata(item, media)
    if media.adult or saved.get('adult') or merged.get('adult'):
        return False
    return all(anime_visible(metadata, show_anime) and matches_result_filters(metadata, media_type,
        min_runtime=min_runtime, excluded_genres=excluded_genres) for metadata in (saved, merged))


async def enrich_search_runtimes(items, known, api_key, *, min_runtime=0, db=None):
    """Fill missing movie runtimes only when needed by saved search policy.

    When supplied, db belongs to the search request: its read transaction is
    committed before provider I/O. This service is not a write-unit-of-work helper.

    Reuse known catalogue metadata first and TMDB's shared request/cache layer.
    Unknown provider runtimes stay unknown; failures do not erase usable data.
    """
    if not min_runtime or not api_key:
        return
    semaphore = asyncio.Semaphore(4)
    credential = hashlib.sha256(api_key.encode()).hexdigest()
    retry_key = lambda item: (credential, item['id'])
    if db is not None:
        from datetime import datetime, timezone
        from sqlalchemy import select
        from models.catalogue import MetadataSnapshot
        missing = [str(item['id']) for item in items if title_runtime(item) is None
                   and not (item['id'] in known and (known[item['id']].runtime or title_runtime(known[item['id']].tmdb_data or {})))]
        if missing:
            snapshots = await db.execute(select(MetadataSnapshot.external_id, MetadataSnapshot.payload['runtime']).where(
                MetadataSnapshot.provider == 'tmdb', MetadataSnapshot.kind == 'movie',
                MetadataSnapshot.external_id.in_(missing),
                MetadataSnapshot.expires_at > datetime.now(timezone.utc).replace(tzinfo=None)))
            runtimes = {native: title_runtime({'runtime': runtime}) for native, runtime in snapshots}
            for item in items:
                if title_runtime(item) is None and runtimes.get(str(item['id'])):
                    item['runtime'] = runtimes[str(item['id'])]
            if any(not runtimes.get(native) for native in missing):
                await db.commit()

    async def load(item):
        if title_runtime(item) is not None:
            return
        media = known.get(item['id'])
        if media:
            runtime = title_runtime({'runtime': media.runtime}) or title_runtime(media.tmdb_data or {})
            if runtime is not None:
                item['runtime'] = runtime
                return
        if _runtime_retry.get(retry_key(item)):
            return
        async with semaphore:
            try:
                data = await tmdb.get_movie_light(item['id'], api_key=api_key)
                if title_runtime(data) is not None:
                    item['runtime'] = data['runtime']
            except Exception:
                _runtime_retry.set(retry_key(item), {'deferred': True}, _RUNTIME_RETRY_SECONDS)

    try:
        await asyncio.wait_for(asyncio.gather(*(load(item) for item in {item['id']: item for item in items}.values())), timeout=.9)
    except TimeoutError:
        # Include queued work: another request should not immediately start the
        # remaining fan-out after this batch exhausted its latency budget.
        for item in items:
            if title_runtime(item) is None:
                _runtime_retry.set(retry_key(item), {'deferred': True}, _RUNTIME_RETRY_SECONDS)


def exact_title_match(term, item):
    """Identify exact titles when reserving search enrichment slots."""
    query = search_normalize(term)
    return bool(query) and any(
        search_normalize(item.get(field)) == query
        for field in ('title', 'name', 'original_title', 'original_name')
    )


def has_streaming_offer(item: dict, region: str | None = None) -> bool:
    providers = ((item.get('watch/providers') or {}).get('results')
                 if 'watch/providers' in item else item.get('watch_providers')) or {}
    if not isinstance(providers, dict):
        return False
    territories = [providers.get(region)] if region else providers.values()
    return any(isinstance(offers, dict) and any(offers.get(kind) for kind in ('flatrate', 'free', 'ads'))
               for offers in territories)


def matches_result_filters(item, media_type, *, min_runtime=0, excluded_genres=()):
    from core.browse import GENRES
    if title_ends_with_world_premiere(item):
        return False
    runtime = title_runtime(item)
    if media_type == 'movie' and runtime is not None and runtime < min_runtime:
        return False
    ids = set(item.get('genre_ids') or [])
    names = set()
    for genre in item.get('genres') or []:
        if isinstance(genre, dict):
            if AWARDS_SHOW in excluded_genres and genre.get('slug') == 'awards-show':
                return False
            ids.add(genre.get('id'))
            genre = genre.get('name')
        if isinstance(genre, str):
            names.add(genre.casefold())
    item_type = item.get('type')
    if isinstance(item_type, str):
        names.add(item_type.casefold())
    return not any(native in ids or any(label.casefold() in names for label in
                   (GENRES.get(native, ''), *CATEGORY_ALIASES.get(native, ()))) for native in excluded_genres)


async def enrich_search_categories(items: list[dict], media_type: str, api_key: str | None,
                                   excluded_genres=(), *, term='', limit=8, timeout=.7) -> None:
    """Fill missing category evidence for a small remote text-search prefix.

    Search rows normally carry genre IDs. Only genreless rows are enriched, and
    TMDB's shared light-detail cache makes repeated searches request-free. A
    failed lookup remains unknown and is retried after a short cooldown.
    """
    if not api_key or not excluded_genres:
        return
    candidates = [item for item in items if not title_ends_with_world_premiere(item)
                  and not item.get('genre_ids') and not item.get('genres')]
    if not candidates:
        return
    candidates = sorted(candidates, key=lambda item: (not exact_title_match(term, item),
                                                       -(item.get('popularity') or 0)))[:limit]
    semaphore = asyncio.Semaphore(4)
    kind = 'movie' if media_type == 'movie' else 'show'
    credential = hashlib.sha256(api_key.encode()).hexdigest()

    async def load(item):
        evidence_key = (kind, str(item['id']))
        retry_key = (credential, *evidence_key)
        cached = _category_evidence.get(evidence_key)
        if cached is not None:
            item.update(cached)
            return
        if _category_retry.get(retry_key):
            return
        async with semaphore:
            try:
                loader = tmdb.get_movie_light if media_type == 'movie' else tmdb.get_show_light
                data = await loader(item['id'], api_key=api_key)
                if isinstance(data, dict):
                    for field in ('genres', 'genre_ids', 'type'):
                        if field in data:
                            item[field] = data[field]
                    _category_evidence.set(evidence_key, {field: item[field] for field in ('genres', 'genre_ids', 'type')
                                                          if field in item}, _CATEGORY_EVIDENCE_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception:
                _category_retry.set(retry_key, {'deferred': True}, _CATEGORY_RETRY_SECONDS)

    try:
        await asyncio.wait_for(asyncio.gather(*(load(item) for item in candidates)), timeout=timeout)
    except TimeoutError:
        for item in candidates:
            evidence_key = (kind, str(item['id']))
            if _category_evidence.get(evidence_key) is None:
                _category_retry.set((credential, *evidence_key), {'deferred': True}, _CATEGORY_RETRY_SECONDS)


def apply_result_filters(query, data, media_type, *, min_runtime=0, excluded_genres=(), runtime=None):
    from sqlalchemy import or_
    if media_type == 'movie' and min_runtime:
        duration = func.nullif(func.coalesce(runtime, data['runtime'].astext.cast(Float)), 0)
        query = query.where(or_(duration.is_(None), duration >= min_runtime))
    if excluded_genres:
        # One NULL-safe exclusion preserves missing metadata and avoids multiplying
        # opaque COALESCE selectivities, which hid bounded ranking index scans.
        query = query.where(~func.coalesce(category_exclusion(data, excluded_genres), False))
    return query


def category_exclusion(data, excluded_genres):
    from sqlalchemy import or_
    from core.browse import GENRES

    excluded = []
    for native in excluded_genres:
        if native == AWARDS_SHOW:
            excluded.append(data['genres'].contains([{'slug': 'awards-show'}]))
        else:
            excluded.extend((data['genre_ids'].contains([native]), data['genres'].contains([{'id': native}])))
        for label in (GENRES.get(native), *CATEGORY_ALIASES.get(native, ())):
            if label:
                excluded.extend((data['genres'].contains([label]), data['genres'].contains([{'name': label}])))
    return or_(*excluded)


def title_vote_count(item: dict) -> int:
    """Prefer IMDb votes when available, otherwise use the TMDB count."""
    votes = item.get("imdb_votes")
    if votes is None:
        votes = (item.get("imdb") or {}).get("votes")
    if votes is None:
        votes = item.get("vote_count")
    return int(votes or 0)


def alternate_numerals(term: str) -> str:
    """Return one equivalent numbered title for indexed and provider lookups."""
    roman = {str(value): key.upper() for key, value in _ROMAN_NUMERALS.items()}
    tokens = re.findall(r'[^\W_]+', term)
    converted = [str(_ROMAN_NUMERALS.get(token.casefold(), roman.get(token, token)))
                 for token in tokens]
    return ' '.join(converted) if converted != tokens else ''


def fuzzy_remote_terms(term: str) -> list[str]:
    """Return a small, conservative set of useful typo corrections for TMDB.

    PostgreSQL's trigram search handles titles already in AnyList, but a title
    not imported yet has to be found by TMDB. TMDB treats a misspelling as a
    literal query, so recover the common cases without a wide edit-distance
    search against the remote API.
    """
    candidates: list[str] = []
    original = term.strip()

    def add(value: str) -> None:
        value = value.strip()
        if value and value.casefold() != original.casefold() and value not in candidates:
            candidates.append(value)

    # Providers frequently index sequel numbers in a different notation. Keep
    # this to one alternate spelling and retain the original word order.
    if alternate := alternate_numerals(original):
        add(alternate)
    # Correct one repeated run at a time: “Thee Odyssey” should produce
    # “The Odyssey”, not also strip the legitimate double-s in “Odyssey”.
    for match in re.finditer(r"(.)\1+", term, flags=re.IGNORECASE):
        add(f"{term[: match.start()]}{match.group(1)}{term[match.end() :]}")
    # These reciprocal substitutions cover ordinary keyboard/vowel slips such
    # as Mutany -> Mutiny. Generated results are checked against the original
    # spelling before they reach the user.
    substitutions = (
        ("a", "i"),
        ("i", "a"),
        ("e", "a"),
        ("a", "e"),
        ("o", "u"),
        ("u", "o"),
        ("e", "i"),
        ("i", "e"),
    )
    for wrong, right in substitutions:
        for match in re.finditer(wrong, term, flags=re.IGNORECASE):
            add(f"{term[: match.start()]}{right}{term[match.end() :]}")
    # Article variants are useful, but should never consume the bounded typo
    # budget before actual spelling repairs.
    words = original.split()
    if words and words[0].casefold() in _LEADING_ARTICLES:
        add(' '.join(words[1:]))
    elif words:
        add('The ' + original)
    return candidates[:8]


def is_close_title_match(query: str, title: str) -> bool:
    """Avoid showing unrelated results from a generated fallback query."""
    query_norm, title_norm = search_normalize(query), search_normalize(title)
    if query_norm == title_norm or fuzzy_name_match(query_norm, title_norm, threshold=.64):
        return True
    compact = lambda value: re.sub(r"[^\w]", "", search_normalize(value))
    return SequenceMatcher(None, compact(query), compact(title)).ratio() >= 0.6


def predictive_titles(rows, term):
    """Search the already cached public catalogue off the request event loop."""
    query = ' '.join(re.findall(r'\w+', term.casefold()))
    if not query:
        return []
    def grams(value):
        value = '  ' + value + ' '
        return {value[i:i+3] for i in range(len(value)-2)}
    query_grams = grams(query)
    matches = []
    for row in rows:
        title = ' '.join(re.findall(r'\w+', (row.get('title') or '').casefold()))
        original = ' '.join(re.findall(r'\w+', (row.get('original_title') or row.get('original_name') or '').casefold()))
        if not title:
            title = ' '.join(re.findall(r'\w+', (row.get('name') or '').casefold()))
        if query in title or query in original:
            matches.append(row)
        elif len(query) >= 5:
            # Cheap trigram candidate selection avoids edit-distance work over
            # the whole catalogue, and still tolerates ordinary typing slips.
            tokens = title.split() + original.split()
            if (len(query_grams & grams(title)) / max(1,len(query_grams | grams(title))) >= .3
                and SequenceMatcher(None,query,title).ratio() >= .7) or any(len(query_grams & grams(token)) / max(1, len(query_grams | grams(token))) >= .3
                   and SequenceMatcher(None, query, token).ratio() >= .7 for token in tokens):
                matches.append(row)
    return matches


def title_match_rank(term, title):
    query, value = search_normalize(term), search_normalize(title)
    return (0 if query == value else 1 if value.startswith(query) else 2 if query in value else 3,
            -SequenceMatcher(None, query, value).ratio())


def search_rank(term: str, item: dict, *, streaming_available: bool = False,
                theatrical: bool = False) -> float:
    """One comparable search score for movies and series, using list metadata only."""
    from core.discovery_policy import numeric
    normalize = search_normalize
    query = normalize(term)
    names = [normalize(item.get(field)) for field in ('title', 'name', 'original_title', 'original_name')]
    for alias in item.get('aliases') or ():
        alias_name = alias.get('name') if isinstance(alias, dict) else alias
        if alias_name:
            names.append(normalize(alias_name))
    names = [name for name in names if name]
    if not query or not names:
        return 0.0
    def match(name):
        numeric_query = any(token.isdecimal() for token in query.split())
        if name == query: return 1.0, 4
        if name.startswith(query) and (not numeric_query or name[len(query):].startswith(' ')):
            return .97, 3
        if re.search(r'(?<!\w)' + re.escape(query) + r'(?!\w)', name): return .92, 2
        if query in name and not numeric_query: return .85, 1
        # A shared franchise token is insufficient evidence for a specific
        # sequel query. Require fuzzy support for each token before prominence
        # can amplify a result whose complete phrase did not match.
        words = name.split()
        coverage = sum(any(search_token_similarity(token, word) >= .72 for word in words)
                       for token in query.split()) / len(query.split())
        return SequenceMatcher(None, query, name).ratio() * .9 * coverage, 0
    relevance, match_kind = max(map(match, names), key=lambda pair: (pair[0], pair[1]))
    if normalize(item.get('_provider_query')) == query and not any(
            token in name.split() for token in query.split() for name in names):
        relevance, match_kind = max((relevance, match_kind), (.92, 0))
    # Popularity assists intent recovery while lexical intent keeps literal
    # targets above fuzzy matches. This also makes ranking stable across media
    # kinds without provider or streaming lookups.
    popularity = numeric(item.get('popularity')) or 0
    votes = numeric(item.get('vote_count')) or numeric(item.get('imdb_votes')) or 0
    recognition = min(30, 12 * math.log10(1 + popularity) + min(3, math.log10(1 + votes)))
    lexical = {4: 80, 3: 65, 2: 52, 1: 45}.get(match_kind, 50 * relevance)
    popularity_weight = {4: .2, 3: .45, 2: 2.5, 1: 2.5}.get(match_kind, 1.0)
    score = lexical + recognition * popularity_weight * (relevance ** 2)
    if match_kind in (1, 2):
        score = min(score + (.1 if streaming_available or theatrical else 0), 79.9)
    else:
        score += .1 if streaming_available or theatrical else 0
    return round(score, 3)


def media_search_rank(term: str, item: dict, media_type: str) -> float:
    from core.cinema_releases import theatrical_dates
    return search_rank(term, item,
        streaming_available=has_streaming_offer(item),
        theatrical=bool(theatrical_dates(item)) if media_type == 'movie' else False)


def has_release(item: dict, media_type: str) -> bool:
    """A streaming offer anywhere, or an actual movie theatrical release anywhere."""
    from core.cinema_releases import has_cinema_release
    return has_streaming_offer(item) or (media_type == 'movie' and has_cinema_release(item))


def release_clause(data, media_type):
    """SQL equivalent of has_release for stored public provider metadata."""
    from datetime import date, timedelta
    from sqlalchemy import or_, literal, cast
    from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
    offers = [func.jsonb_path_exists(source, cast(f'$.*.{kind}[*] ? (@ != null)', JSONPATH))
              for source in (data['watch_providers'], data['watch/providers']['results'])
              for kind in ('flatrate', 'free', 'ads')]
    clauses = [func.coalesce(offer, False) for offer in offers]
    if media_type == 'movie':
        today = date.today()
        clauses.extend([
            data['theatrical_release_dates'][0].astext <= today.isoformat(),
            func.jsonb_path_exists(data['theatrical_release_dates_by_country'], cast('$.*[*] ? (@ <= $today)', JSONPATH),
                                  literal({'today': today.isoformat()}, type_=JSONB)),
            func.jsonb_path_exists(data['release_dates'],
                cast('$.results[*].release_dates[*] ? ((@.type == 2 || @.type == 3) && @.release_date < $tomorrow)', JSONPATH),
                literal({'tomorrow': (today + timedelta(days=1)).isoformat()}, type_=JSONB)),
        ])
    return or_(*clauses)


async def enrich_release_evidence(items, media_type, api_key):
    """Read only missing public release evidence, bounded to six concurrent calls."""
    if not api_key:
        return
    from core import tmdb
    from core.cinema_releases import has_cinema_release
    semaphore = asyncio.Semaphore(6)

    async def load(item):
        async with semaphore:
            if has_release(item, media_type):
                return
            if 'watch/providers' not in item and 'watch_providers' not in item:
                provider = tmdb.get_movie_watch_providers if media_type == 'movie' else tmdb.get_show_watch_providers
                item['watch/providers'] = await provider(item['id'], api_key=api_key)
            if media_type == 'movie' and not has_streaming_offer(item) and not has_cinema_release(item):
                if not any(name in item for name in ('release_dates', 'theatrical_release_dates', 'theatrical_release_dates_by_country')):
                    item['release_dates'] = await tmdb.get_movie_release_dates(item['id'], api_key=api_key)

    await asyncio.gather(*(load(item) for item in items))


async def enrich_search_evidence(items: list[dict], term: str, media_type: str,
                                 api_key: str | None, region: str, *, theatrical=False,
                                 streaming=True, limit=8, timeout=.9) -> None:
    """Check only the leading search candidates; reuse TMDB's shared TTL cache."""
    if not api_key or len(term) < 3 or not (streaming or theatrical):
        return
    from core import tmdb
    def needs_evidence(item):
        return ((streaming and 'watch/providers' not in item and 'watch_providers' not in item)
                or (theatrical and media_type == 'movie' and 'release_dates' not in item
                    and 'theatrical_release_dates_by_country' not in item))

    unique = {item['id']: item for item in items if isinstance(item.get('id'), int) and needs_evidence(item)}
    ranked = sorted(unique.values(),
                    key=lambda item: search_rank(term, item), reverse=True)
    # A low-vote exact title can fall below popular partial matches before its
    # release evidence arrives. Reserve two slots without increasing the budget.
    exact = [item for item in ranked if exact_title_match(term, item)][:2]
    exact_ids = {item['id'] for item in exact}
    candidates = (exact + [item for item in ranked if item['id'] not in exact_ids])[:limit]
    semaphore = asyncio.Semaphore(4)

    async def fetch(provider, identifier):
        async with semaphore:
            return await provider(identifier, api_key=api_key)

    async def load(item):
        identifier = item['id']
        calls = []
        if streaming and 'watch/providers' not in item and 'watch_providers' not in item:
            provider = tmdb.get_movie_watch_providers if media_type == 'movie' else tmdb.get_show_watch_providers
            calls.append(('watch/providers', provider))
        if theatrical and media_type == 'movie' and 'release_dates' not in item and 'theatrical_release_dates_by_country' not in item:
            calls.append(('release_dates', tmdb.get_movie_release_dates))
        responses = await asyncio.gather(*(fetch(provider, identifier) for _, provider in calls), return_exceptions=True)
        for (name, _), response in zip(calls, responses):
            if isinstance(response, dict):
                item[name] = response

    try:
        await asyncio.wait_for(asyncio.gather(*(load(item) for item in candidates)), timeout)
    except TimeoutError:
        pass


def title_substring(column, term):
    """Match literal text. Trigrams cannot narrow a two-character infix."""
    from sqlalchemy import func
    from sqlalchemy.dialects.postgresql import array
    if len(term) == 2:
        return func.anylist_title_pairs(column).bool_op('@>')(array([func.lower(term)]))
    escaped = term.replace('!', '!!').replace('%', '!%').replace('_', '!_')
    return column.ilike(f'%{escaped}%', escape='!')
