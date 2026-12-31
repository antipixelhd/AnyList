"""Ranked public game discovery pages with separately projected viewer state."""
import base64
import copy
import hashlib
import hmac
import json
import re
import time
from datetime import date, timedelta

from sqlalchemy import and_, bindparam, literal, select, text

from core.config import settings
from core.catalogue_providers import ProviderError
from core.game_browse_sources import GameBrowseSources
from core.game_browse_policy import accepts
from core.game_release_dates import in_range
from models.catalogue import CatalogueEntity, CatalogueIdentity
from models.games import GameChildState, GameEntry

CATEGORIES = {'trending':'Trending','most_played':'Most Played','sellers':'Top sellers',
    'newest':'Newest','popular':'All-time popular','score':'Highest rated'}
PAGE_AGE = timedelta(hours=2)
RELEASE_POLICY='game-content-v3-bundles-no-mobile'


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def encode_cursor(scope, key, expires):
    body = base64.urlsafe_b64encode(json.dumps([scope,key,expires],separators=(',',':')).encode()).decode().rstrip('=')
    signature = hmac.new(settings.secret_key.encode(),body.encode(),hashlib.sha256).hexdigest()
    return body+'.'+signature


def decode_cursor(value, scope):
    try:
        if len(value)>512:
            raise ValueError()
        body,signature = value.split('.')
        expected = hmac.new(settings.secret_key.encode(),body.encode(),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature,expected):
            raise ValueError()
        actual,key,expires = json.loads(base64.urlsafe_b64decode(body+'='*(-len(body)%4)))
        if actual!=scope or not isinstance(key,str) or not re.fullmatch(r'[0-9a-f]{64}',key):
            raise ValueError()
        if isinstance(expires,bool) or not isinstance(expires,int) or expires>time.time()+7500:
            raise ValueError()
        if expires<=time.time():
            raise ProviderError('cursor_expired')
        return key,expires
    except (ValueError,TypeError,UnicodeError):
        raise ProviderError('invalid_cursor') from None


def encode_prepared_cursor(scope, generation, index, expires):
    body = base64.urlsafe_b64encode(
        json.dumps(['p', scope, generation, index, expires], separators=(',', ':')).encode()
    ).decode().rstrip('=')
    signature = hmac.new(settings.secret_key.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + '.' + signature


def decode_prepared_cursor(value, scope):
    try:
        if len(value) > 512:
            raise ValueError()
        body, signature = value.split('.')
        expected = hmac.new(settings.secret_key.encode(), body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError()
        decoded = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
        if not isinstance(decoded, list) or len(decoded) != 5 or decoded[0] != 'p':
            return None
        _, actual, generation, index, expires = decoded
        if (actual != scope or not isinstance(generation, str) or not re.fullmatch(r'[0-9a-f]{32}', generation)
                or isinstance(index, bool) or not isinstance(index, int) or index < 0
                or isinstance(expires, bool) or not isinstance(expires, int) or expires > time.time() + 25200):
            raise ValueError()
        if expires <= time.time():
            raise ProviderError('cursor_expired')
        return generation, index, expires
    except ProviderError:
        raise
    except (ValueError, TypeError, UnicodeError):
        raise ProviderError('invalid_cursor') from None


async def prepared_page(db, query, *, limit=24, cursor=None):
    """Serve an unfiltered Games Browse tab directly from its prepared read model in one read."""
    from core import game_browse_read_model

    category = query['category']
    if not 1 <= limit <= 48 or category not in game_browse_read_model.PREPARED_CATEGORIES:
        return None
    scope = digest([RELEASE_POLICY, 'prepared-v1', query, limit])
    generation = None
    index = 0
    expires = int(time.time() + 6 * 60 * 60)
    if cursor:
        decoded = decode_prepared_cursor(cursor, scope)
        if decoded is None:
            return None
        generation, index, expires = decoded

    page_size = game_browse_read_model.PAGE_SIZE
    rows: list[dict] = []
    seen_igdb: set[int] = set()
    seen_canonical: set[int] = set()
    meta: dict | None = None
    total = 0
    pos = index
    pages_read = 0
    # Reading page 0 without a cursor already reads the manifest directly.
    checked_manifest = cursor is None

    while len(rows) < limit and pages_read < 4:
        page_offset = (pos // page_size) * page_size
        try:
            doc = await game_browse_read_model.read_page_document(
                db, category, page_offset, generation if (generation or page_offset > 0) else None
            )
        except Exception:
            return None
        if not doc:
            if cursor and not checked_manifest:
                checked_manifest = True
                try:
                    manifest = await game_browse_read_model.read_manifest(db, category)
                except Exception:
                    manifest = None
                if manifest and int(manifest.get('count') or 0) > pos and manifest.get('generation') != generation:
                    generation = manifest.get('generation')
                    total = int(manifest.get('count') or 0)
                    meta = manifest
                    continue
            if cursor and pages_read == 0:
                raise ProviderError('cursor_expired')
            if pages_read == 0:
                return None
            break
        pages_read += 1
        if meta is None:
            meta = doc
            generation = doc.get('generation') or generation
            total = int(doc.get('count') or 0)
        else:
            total = max(total, int(doc.get('count') or 0))
        page_rows = doc.get('rows') or []
        if not page_rows:
            break
        start_in_page = pos - page_offset
        consumed = start_in_page
        while consumed < len(page_rows) and len(rows) < limit:
            candidate = page_rows[consumed]
            consumed += 1
            if not matches(candidate, query):
                continue
            igdb_id = candidate.get('igdb_id')
            canonical_id = candidate.get('canonical_id')
            if igdb_id in seen_igdb or (canonical_id is not None and canonical_id in seen_canonical):
                continue
            if igdb_id is not None:
                seen_igdb.add(igdb_id)
            if canonical_id is not None:
                seen_canonical.add(canonical_id)
            rows.append(candidate)
        pos = page_offset + consumed
        if pos >= total or len(page_rows) < page_size:
            # Older page documents carry the count from when they were written.
            # Re-read the manifest once so in-place extensions are visible to
            # active viewers without breaking their cursor generation.
            if not checked_manifest and not bool(meta.get('exhausted')):
                checked_manifest = True
                try:
                    manifest = await game_browse_read_model.read_manifest(db, category)
                except Exception:
                    manifest = None
                if manifest and int(manifest.get('count') or 0) > total:
                    meta = manifest
                    generation = manifest.get('generation') or generation
                    total = int(manifest.get('count') or 0)
                    if pos < total and len(rows) < limit:
                        continue
            break

    if meta is None:
        return None
    # Refresh manifest metadata when nearing the end so extension decisions use
    # the current total/exhausted state rather than an older page snapshot.
    if not checked_manifest and pos + page_size * 10 >= total:
        try:
            manifest = await game_browse_read_model.read_manifest(db, category)
        except Exception:
            manifest = None
        if manifest and manifest.get('generation') == generation:
            meta = manifest
            total = max(total, int(manifest.get('count') or 0))
    pages_prepared = int(meta.get('pages_prepared') or 0) or ((total + page_size - 1) // page_size)
    exhausted = bool(meta.get('exhausted')) or pages_prepared >= game_browse_read_model.MAX_EXTENDED_PAGES
    can_extend = not exhausted and pages_prepared < game_browse_read_model.MAX_EXTENDED_PAGES
    has_more = pos < total
    next_cursor = encode_prepared_cursor(scope, generation, pos, expires) if has_more and generation else None
    # Seamless handoff from the 100-page prepared window into keyset-paginated
    # local SQL over the entire IGDB catalogue when local authority is active.
    if (
        not has_more
        and not can_extend
        and pages_prepared >= game_browse_read_model.MAX_EXTENDED_PAGES
        and rows
        and category in {'trending', 'popular', 'newest'}
    ):
        from core.local_authority import is_local
        if is_local('igdb'):
            from core.game_local_browse import game_keyset_cursor_from_row
            handoff_cursor = game_keyset_cursor_from_row(query, limit, rows[-1])
            if handoff_cursor:
                has_more = True
                next_cursor = handoff_cursor
    return {
        'rows': rows,
        'has_more': has_more,
        'cursor': next_cursor,
        'partial': bool(meta.get('partial')),
        'coverage_limited': False,
        'stale': False,
        'source': meta.get('source'),
        'source_at': meta.get('source_at'),
        'fetched_at': meta.get('published_at'),
        'prepared': True,
        'prepared_count': total,
        'prepared_pages': pages_prepared,
        'prepared_exhausted': exhausted,
        'prepared_position': pos,
        'can_extend': can_extend,
        # Start extending ~10 pages before the edge so viewers never wait.
        'prepare_more': can_extend and pos + page_size * 10 >= total,
    }


async def warm_continuation(query, cursor):
    """Warm the shared browse-page cache for the next filtered/search page."""
    if not cursor:
        return
    try:
        await GameBrowse().page(query, limit=24, cursor=cursor)
    except Exception:
        # The foreground request owns error reporting. Warming is opportunistic.
        return


async def prepared_sections(db, viewer_id, *, approved: bool, saved: dict, unfiltered: bool = False):
    """Load all Games Browse main-page shelves in one read-model query + one viewer projection."""
    from core import game_browse_policy, game_browse_read_model
    from core.local_authority import is_local

    hide_erotic = not approved or saved.get('hide_erotic_games') is not False
    sections_doc = None
    try:
        saved_sections = await game_browse_read_model.read_sections(db)
        if saved_sections and isinstance(saved_sections.get('sections'), dict):
            sections_doc = saved_sections['sections']
        else:
            manifests = await game_browse_read_model.read_all_manifests(db)
            if manifests:
                sections_doc = {
                    cat: manifest for cat, manifest in manifests.items()
                    if isinstance(manifest.get('rows'), list) and manifest['rows']
                }
    except Exception:
        sections_doc = None

    if not sections_doc:
        return {'sections': [{'key': cat, 'title': CATEGORIES[cat], 'payload': None}
                             for cat in game_browse_read_model.CATEGORY_ORDER]}

    selected_by_category: dict[str, tuple[dict, list[dict]]] = {}
    combined_rows: list[dict] = []
    for cat in game_browse_read_model.CATEGORY_ORDER:
        entry = sections_doc.get(cat)
        if not isinstance(entry, dict) or not isinstance(entry.get('rows'), list) or not entry['rows']:
            continue
        policy = game_browse_policy.policy(saved, released=(cat == 'newest'), unfiltered=unfiltered)
        query = {
            'category': cat, 'genres': [], 'platforms': [], 'start': None, 'end': None,
            'q': '', 'min_metacritic': 0, 'min_igdb_score': 0, 'timeline': False,
            'hide_erotic_games': hide_erotic,
            **({'policy': policy} if policy else {}),
        }
        chosen: list[dict] = []
        seen_igdb: set[int] = set()
        seen_canonical: set[int] = set()
        for row in entry['rows']:
            if not matches(row, query):
                continue
            igdb_id = row.get('igdb_id')
            canonical_id = row.get('canonical_id')
            if igdb_id in seen_igdb or (canonical_id is not None and canonical_id in seen_canonical):
                continue
            if igdb_id is not None:
                seen_igdb.add(igdb_id)
            if canonical_id is not None:
                seen_canonical.add(canonical_id)
            chosen.append(row)
            if len(chosen) >= 6:
                break
        selected_by_category[cat] = (entry, chosen)
        combined_rows.extend(chosen)

    projected = await project(
        db,
        viewer_id if approved else None,
        {'rows': combined_rows},
        check_local_visibility=is_local('igdb'),
        hide_erotic_games=hide_erotic,
    )
    by_igdb = {card['igdb_id']: card for card in projected['results']}

    output = []
    for cat in game_browse_read_model.CATEGORY_ORDER:
        if cat not in selected_by_category:
            output.append({'key': cat, 'title': CATEGORIES[cat], 'payload': None})
            continue
        entry, chosen = selected_by_category[cat]
        cards = []
        seen_ids: set[int] = set()
        for row in chosen:
            card = by_igdb.get(row['igdb_id'])
            if not card:
                continue
            if card['id'] is not None:
                if card['id'] in seen_ids:
                    continue
                seen_ids.add(card['id'])
            cards.append(card)
        if not cards:
            output.append({'key': cat, 'title': CATEGORIES[cat], 'payload': None})
            continue
        output.append({
            'key': cat,
            'title': CATEGORIES[cat],
            'payload': {
                'results': cards,
                'has_more': int(entry.get('count') or len(cards)) > len(cards),
                'cursor': None,
                'partial': bool(entry.get('partial')),
                'coverage_limited': False,
                'stale': False,
                'source': entry.get('source'),
                'source_at': entry.get('source_at'),
                'fetched_at': entry.get('published_at'),
            },
        })
    return {'sections': output}


async def filters(sources, *, category, genres='', platforms='', start=None, end=None, q='',
        min_metacritic=0, min_igdb_score=0, timeline=False, hide_erotic_games=True, status=None, today=None, policy=None, facet=None):
    if (category not in CATEGORIES or not 0<=min_metacritic<=100 or not 0<=min_igdb_score<=100
            or (min_metacritic or min_igdb_score) and category!='trending'):
        raise ProviderError('invalid_request')
    if timeline and category!='newest' or status not in (None, 'released', 'upcoming'):
        raise ProviderError('invalid_request')
    try:
        for value in (start,end,today):
            if value and (not re.fullmatch(r'\d{4}-\d{2}-\d{2}',value) or not 1900<=date.fromisoformat(value).year<=2200):
                raise ValueError()
        if start and end and start>end:
            raise ValueError()
    except ValueError:
        raise ProviderError('invalid_request') from None
    if len(genres)>1000 or len(platforms)>5000 or len(q)>100:
        raise ProviderError('invalid_request')
    chosen_genres = sorted({value for value in genres.split(',') if value})
    chosen = {value for value in platforms.split(',') if value}
    identifiers = set()
    if chosen_genres or chosen:
        if facet is None:
            facet = await sources.facets()
        genre_keys = {row['id'] for row in facet['genres']}
        if not set(chosen_genres)<=genre_keys:
            raise ProviderError('invalid_request')
        groups = {row['id']:row for row in facet['platform_groups']}
        devices = {device['id']:group['id'] for group in groups.values() for device in group['devices']}
        if not chosen<=set(groups)|set(devices):
            raise ProviderError('invalid_request')
        for group in groups.values():
            selected_devices = {value for value in chosen if devices.get(value)==group['id']}
            if group['id']=='pc' and 'pc' in chosen:
                identifiers.update([3,6,14])
            else:
                # Device refinements replace the broad selected console family.
                values = selected_devices or ({device['id'] for device in group['devices']} if group['id'] in chosen else set())
                identifiers.update(int(value.split(':')[1]) for value in values)
    query = {'category':category,'genres':chosen_genres,'platforms':sorted(identifiers),
        'start':start,'end':end,'q':q.strip(),'min_metacritic':min_metacritic,
        'min_igdb_score':min_igdb_score,'timeline':timeline,'hide_erotic_games':hide_erotic_games}
    # Newest is a released feed even when the caller uses the default grid
    # URL without an explicit status.  The provider/local SQL path already
    # applies this cutoff, so keep prepared read-model pages equivalent.
    if status or timeline or category == 'newest':
        today = today or date.today().isoformat()
        if status == 'upcoming':
            query.update(start=max(start or today, today), ascending=True)
        else:
            query.update(end=min(end or today, today), released_before=today)
    if policy and not query['q']:
        query['policy'] = {**policy, **({'score': min_igdb_score} if min_igdb_score else {})}
    return query


def matches(row, query):
    from core.game_types import mobile_only
    if mobile_only(row):return False
    if query.get('hide_erotic_games',True) and row.get('is_erotic'):return False
    if query['genres'] and not set(query['genres']).intersection(g['id'] for g in row.get('genres',[])):
        return False
    if query['platforms'] and not {f'igdb.platform:{p}' for p in query['platforms']}.intersection(row.get('platform_ids',[])):
        return False
    return (accepts(row, query.get('policy', {}))
        and in_range(row,query['start'],query['end'],released_before=query.get('released_before')))


class GameBrowse:
    def __init__(self, sources=None):
        self.sources = sources or GameBrowseSources()

    async def frame(self, query, position, snapshot, *, limit=24):
        source = self.sources
        category = query['category']
        start, end = query['start'], query['end']
        if start and end and start > end:
            return {'data': {'rows': [], 'source': 'IGDB release dates'}}
        release_options = {key: query[key] for key in ('ascending', 'released_before') if key in query}
        if query['timeline'] and query['q']:
            return await source.timeline_search(snapshot=snapshot,offset=position[0],q=query['q'],
                genres=[int(value.split(':')[1]) for value in query['genres']],platforms=query['platforms'],
                start=start,end=end,**release_options)
        if query['q'] or category in {'newest','popular'}:
            return await source.catalogue_feed(category if category in {'newest','popular'} else 'popular',
                offset=position[0],genres=[int(value.split(':')[1]) for value in query['genres']],
                platforms=query['platforms'],start=start,end=end,q=query['q'],**release_options,
                **({'policy':query['policy']} if 'policy' in query else {}),
                **({'search_mode':position[1]} if query['q'] else {}))
        if category=='most_played':
            return await source.most_played(offset=position[0], snapshot=position[1] or None, preview=limit<=6)
        if category=='score':
            return await source.highest_rated(page=position[0],start=position[1])
        return await source.attention(sellers=category=='sellers',offset=position[0])

    async def page(self, query, *, limit=24, cursor=None, wait_seconds=None, prepared_rows=None,
                   prepared_total=None, prepared_loader=None):
        if not 1<=limit<=48:
            raise ProviderError('invalid_request')
        policy = RELEASE_POLICY + ('-steam-segments-v2' if query['category']=='most_played' and not query['q'] else '')
        if query['q']:
            policy += '-release-bundles-v1'
        from core.local_authority import is_local
        if is_local('igdb'):
            policy += '-local-igdb'
        scope = digest([policy,query,limit])
        previous = None
        if cursor:
            parent,expires = decode_cursor(cursor,scope)
            previous = await self.sources.cache.peek('igdb','game_browse_pages',parent,max_age=PAGE_AGE)
            if previous.get('projection')!=2:
                raise ProviderError('cursor_expired')
            if previous.get('expires')!=expires or previous.get('scope')!=scope or not previous.get('has_more'):
                raise ProviderError('invalid_cursor')
            key = digest([scope,parent])
        else:
            key = digest([2,scope,int(time.time()//7200)])
        expires = previous['expires'] if previous else int(time.time()+7200)
        def draft(rows,state):
            return dict(projection=2,scope=scope,expires=expires,rows=rows,has_more=False,
                partial=True,coverage_limited=state.get('limited',False),stale=state.get('stale',False),
                source=state.get('source'),source_at=state.get('source_at'),fetched_at=state.get('fetched_at'),
                prepared=state.get('prepared',False),verification_pending=True)
        async def load(publish=None):
            loaded_prepared = None
            initial_rows, initial_total = prepared_rows, prepared_total
            if initial_rows is None and prepared_loader and cursor is None:
                loaded_prepared = await prepared_loader(0, None)
                if loaded_prepared:
                    initial_rows = loaded_prepared['rows']
                    initial_total = loaded_prepared['total']
            state = copy.deepcopy(previous['continuation']) if previous else dict(
                position=[1,0] if query['category']=='score' and not query['q'] else [0,0],
                buffer=[row for row in (initial_rows or []) if matches(row, query)],seen=[],
                exhausted=initial_rows is not None and (initial_total is None or len(initial_rows) >= initial_total),
                prepared_offset=len(initial_rows or []), partial=False,limited=False,
                prepared_total=initial_total,
                source_at=None,source='prepared Games feed' if initial_rows is not None else None,
                prepared=initial_rows is not None,
                generation=loaded_prepared.get('generation') if loaded_prepared else None,
                stale=False,fetched_at=None,
                window=int(time.time()//7200))
            seen = set(state['seen'])
            rows,frames,examined,scores = [],0,0,{}
            published=0
            if publish:await publish(draft([],state))
            while len(rows)<limit:
                if not state['buffer']:
                    if state['exhausted'] or frames>=2:
                        break
                    if state.get('prepared') and prepared_loader:
                        loaded = await prepared_loader(state['prepared_offset'], state.get('generation'))
                        raw = loaded['rows'] if loaded else None
                        state['prepared_offset'] += len(raw or [])
                        state['exhausted'] = not raw or (state.get('prepared_total') is not None and state['prepared_offset'] >= state['prepared_total'])
                        state['buffer'] = [row for row in (raw or []) if matches(row, query)]
                        frames += 1
                        if not state['buffer']:
                            continue
                        result = None
                    else:
                        result = await self.frame(query,state['position'],state['window'],limit=limit)
                    if result is None:
                        continue
                    frames+=1
                    data = result['data']
                    observed = data.get('source_at')
                    if state['source_at'] and observed:
                        # Primitive timestamps are per-record calculations, not
                        # a formal immutable-feed version. Never mistake small
                        # calculation differences for an expired cursor.
                        state['partial'] |= state['source_at']//86400!=observed//86400
                        state['source_at']=min(state['source_at'],observed)
                    else:
                        state['source_at']=observed or state['source_at']
                    state['source']='IGDB daily Steam top sellers' if query['category']=='sellers' and not query['q'] else data['source']
                    state['fetched_at']=result.get('fetched_at')
                    state['partial'] |= bool(data.get('partial'))
                    state['limited'] |= bool(data.get('coverage_limited'))
                    state['stale'] |= bool(result.get('stale'))
                    state['buffer']=[row for row in data['rows'] if matches(row,query)]
                    state['exhausted']=not bool(data.get('has_more',False))
                    if query['category']=='score' and not query['q']:
                        state['position']=[data.get('next_page',251),data.get('next_start',0)]
                        beyond = state['position'][0]>250
                    else:
                        state['position']=[data.get('next_offset',10001),data.get('snapshot',0) if query['category']=='most_played' and not query['q'] else data.get('search_mode',0)]
                        beyond = state['position'][0]>10000
                    if beyond and not state['exhausted']:
                        state['limited']=True;state['exhausted']=True
                    if not state['buffer']:
                        continue
                if query['min_metacritic'] and examined>=48:
                    break
                if query['min_metacritic'] and state['buffer'][0]['igdb_id'] not in scores:
                    batch = state['buffer'][:min(24,48-examined)]
                    async def progress(available):
                        nonlocal published
                        prefix=list(rows);included=set(seen)
                        for candidate in batch:
                            identifier=candidate['igdb_id']
                            if identifier in included:continue
                            if identifier not in available:break
                            included.add(identifier)
                            value=available[identifier]
                            if value is not None and value>=query['min_metacritic']:
                                prefix.append({**candidate,'metacritic':value})
                                if len(prefix)>=limit:break
                        if len(prefix)>published:
                            await publish(draft(prefix,state));published=len(prefix)
                    known = await self.sources.critic_scores(batch,**({'on_progress':progress} if publish else {}))
                    scores.update({row['igdb_id']:known.get(row['igdb_id']) for row in batch})
                value = state['buffer'].pop(0)
                identifier = value['igdb_id']
                if identifier in seen:
                    continue
                seen.add(identifier);examined+=1
                if query['min_metacritic']:
                    critic = scores[identifier]
                    if critic is None:
                        state['partial']=True
                        continue
                    if critic<query['min_metacritic']:
                        continue
                    value={**value,'metacritic':critic}
                rows.append(value)
            state['seen']=sorted(seen)
            return dict(projection=2,scope=scope,expires=expires,rows=rows,continuation=state,
                has_more=bool(state['buffer']) or not state['exhausted'],partial=state['partial'] or state['limited'],
                coverage_limited=state['limited'],stale=state['stale'],prepared=state.get('prepared',False),
                source=state['source'],source_at=state['source_at'],fetched_at=state['fetched_at'])
        # A recently cached page can contain a ranking that already aged out.
        # Retry from the current published chart rather than replaying a 503.
        freshness = {}
        if not cursor and not query['q'] and query['category'] in {'trending','sellers','most_played'}:
            maximum = 86400 if query['category'] == 'most_played' else 3 * 86400
            freshness['accept'] = lambda page: not page.get('source_at') or GameBrowseSources.current_source(page, maximum)
        if wait_seconds is not None and query['min_metacritic']:
            cached=await self.sources.cache.progressive('igdb','game_browse_pages',key,load,
                ttl=PAGE_AGE,max_stale=PAGE_AGE,wait_seconds=wait_seconds,**freshness)
            public=cached['data'] or draft([],{})
            if public.get('verification_pending') and cached.get('error'):
                public={**public,'verification_pending':False,'verification_error':cached['error']}
        elif is_local('igdb') and query['q'] and not cursor and not query['min_metacritic']:
            from core import local_search_ram

            ram_key = local_search_ram.make_key(
                self.sources.cache.sessions, 'game_browse_local_search_page',
                scope, int(limit), bool(query.get('hide_erotic_games', True)),
            )
            ram_hit = local_search_ram.get(ram_key) if ram_key is not None else None
            if ram_hit is not None and ram_hit['public'].get('expires', 0) > time.time() + 30:
                public = ram_hit['public']
                key = ram_hit['key']
                return ({name: public[name] for name in ('has_more', 'partial', 'coverage_limited', 'stale', 'source', 'source_at', 'fetched_at')} | {
                    'rows': public['rows'],
                    'cursor': encode_cursor(scope, key, public['expires']) if public['has_more'] else None,
                })
            # Local indexed text search reads fresh PostgreSQL directly (zero write
            # amplification and immediate visibility of inserts/renames/removals).
            public = await load()
            if public['has_more']:
                key = digest([2, scope, time.time_ns()])
                async def _keep():
                    return public
                await self.sources.cache.get('igdb', 'game_browse_pages', key, _keep, ttl=PAGE_AGE, max_stale=PAGE_AGE)
            if ram_key is not None and not public.get('verification_pending') and not public.get('verification_error'):
                local_search_ram.set_result(ram_key, {'public': public, 'key': key}, is_empty=not public.get('rows'))
        else:
            public=(await self.sources.cache.get('igdb','game_browse_pages',key,load,ttl=PAGE_AGE,max_stale=PAGE_AGE,**freshness))['data']
        if public['expires']<=time.time():
            raise ProviderError('cursor_expired')
        observed = public.get('source_at')
        if observed and not public.get('prepared') and not query['q'] and query['category'] in {'trending','sellers','most_played'}:
            age = 86400 if query['category']=='most_played' else 3*86400
            if not time.time()-age<=observed<=time.time()+300:
                raise ProviderError('unavailable')
        rows = public['rows']
        if is_local('igdb') and rows:
            # Always recheck current local visibility at delivery so games marked
            # removed, adult, or mobile-only after page 1 never leak on page 2+.
            ids = [str(row['igdb_id']) for row in rows]
            async with self.sources.cache.sessions() as db:
                current_rows = (
                    await db.execute(
                        select(CatalogueIdentity.external_id, CatalogueEntity.attributes)
                        .join(CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id)
                        .where(
                            CatalogueIdentity.namespace == 'igdb.game',
                            CatalogueIdentity.external_id.in_(ids),
                            CatalogueEntity.kind == 'game',
                        )
                    )
                ).all()
            current_by_id = {ext_id: (attrs or {}) for ext_id, attrs in current_rows}
            hide_erotic = query.get('hide_erotic_games', True)
            from core.game_local_browse import _is_inactive, _is_mobile_only
            filtered_rows = []
            for row in rows:
                attrs = current_by_id.get(str(row['igdb_id']))
                if attrs is None:
                    continue
                if _is_inactive(attrs) or _is_mobile_only(attrs):
                    continue
                if hide_erotic and attrs.get('is_erotic') is True:
                    continue
                filtered_rows.append(row)
            rows = filtered_rows
        return ({name:public[name] for name in ('has_more','partial','coverage_limited','stale','source','source_at','fetched_at')} | {
            'rows': rows,
            'cursor':encode_cursor(scope,key,public['expires']) if public['has_more'] else None,
            **({'verification_pending':True,'retry_after':2} if public.get('verification_pending') else {}),
            **({'verification_error':public['verification_error']} if public.get('verification_error') else {})})


async def project(db, viewer_id, page, *, check_local_visibility=False, hide_erotic_games=True):
    rows = page['rows']
    identifiers = list(dict.fromkeys(str(row['igdb_id']) for row in rows if row.get('igdb_id') is not None))
    if viewer_id is None and identifiers:
        from core import local_search_ram
        proj_key = local_search_ram.make_key(
            db,
            'game_browse_projected',
            tuple(identifiers),
            bool(check_local_visibility),
            bool(hide_erotic_games),
            page.get('source'),
            page.get('has_more'),
            page.get('next_offset'),
            page.get('search_mode'),
        )
        if proj_key is not None:
            return await local_search_ram.get_or_build(
                proj_key,
                lambda: _project_uncached(
                    db, None, page, identifiers=identifiers,
                    check_local_visibility=check_local_visibility, hide_erotic_games=hide_erotic_games,
                ),
                is_empty_fn=lambda value: not value.get('results'),
            )
    return await _project_uncached(
        db, viewer_id, page, identifiers=identifiers,
        check_local_visibility=check_local_visibility, hide_erotic_games=hide_erotic_games,
    )


async def _project_uncached(db, viewer_id, page, *, identifiers, check_local_visibility=False, hide_erotic_games=True):
    rows = page['rows']
    columns = [CatalogueIdentity.external_id, CatalogueIdentity.entity_id]
    if viewer_id is not None:
        columns.extend((GameEntry.status, GameEntry.score, GameChildState.status, GameChildState.score))
    else:
        columns.extend((literal(None), literal(None), literal(None), literal(None)))
    if check_local_visibility:
        columns.append(CatalogueEntity.attributes)
    known = {}
    if identifiers:
        missing_identifiers = identifiers
        if check_local_visibility:
            # The local game feed already comes from the compact title-search
            # projection. Reuse its narrow flags for delivery visibility so a
            # warm page does not fetch the multi-KB CatalogueEntity JSONB blob.
            from core.title_search_index import cts_available

            if await cts_available(db):
                if viewer_id is not None:
                    compact_query = text("""
                        SELECT i.external_id, i.entity_id,
                               ge.status AS entry_status, ge.score AS entry_score,
                               cs.status AS child_status, cs.score AS child_score,
                               s.adult, s.source_active, s.igdb_deleted,
                               s.mobile_only, s.has_version_parent,
                               (s.card->'themes' @> '[42]'::jsonb) AS is_erotic
                        FROM catalogue_identities i
                        JOIN catalogue_title_search s ON s.entity_id = i.entity_id
                        LEFT JOIN game_entries ge
                          ON ge.work_id = s.entity_id AND ge.user_id = :viewer_id
                        LEFT JOIN game_child_states cs
                          ON cs.work_id = s.entity_id AND cs.user_id = :viewer_id
                         AND cs.base_entry_id IS NOT NULL
                        WHERE i.namespace = 'igdb.game'
                          AND i.external_id IN :identifiers
                    """).bindparams(bindparam('identifiers', expanding=True))
                    compact_params = {'identifiers': identifiers, 'viewer_id': viewer_id}
                else:
                    compact_query = text("""
                        SELECT i.external_id, i.entity_id,
                               NULL::text AS entry_status, NULL::double precision AS entry_score,
                               NULL::text AS child_status, NULL::double precision AS child_score,
                               s.adult, s.source_active, s.igdb_deleted,
                               s.mobile_only, s.has_version_parent,
                               (s.card->'themes' @> '[42]'::jsonb) AS is_erotic
                        FROM catalogue_identities i
                        JOIN catalogue_title_search s ON s.entity_id = i.entity_id
                        WHERE i.namespace = 'igdb.game'
                          AND i.external_id IN :identifiers
                    """).bindparams(bindparam('identifiers', expanding=True))
                    compact_params = {'identifiers': identifiers}
                compact = (await db.execute(compact_query, compact_params)).all()
                known = {
                    str(row.external_id): (
                        row.external_id, row.entity_id, row.entry_status, row.entry_score,
                        row.child_status, row.child_score,
                        {
                            'adult': bool(row.adult),
                            'source_active': bool(row.source_active),
                            'igdb_deleted': bool(row.igdb_deleted),
                            'mobile_only': bool(row.mobile_only),
                            'version_parent': True if row.has_version_parent else None,
                            'is_erotic': bool(row.is_erotic),
                        },
                    )
                    for row in compact
                }
                missing_identifiers = [ext for ext in identifiers if ext not in known]
        if missing_identifiers:
            query = select(*columns).join(
                CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id).where(
                CatalogueIdentity.namespace == 'igdb.game',
                CatalogueIdentity.external_id.in_(missing_identifiers),
                CatalogueEntity.kind == 'game',
            )
            if viewer_id is not None:
                query = query.outerjoin(
                    GameEntry, and_(GameEntry.work_id == CatalogueEntity.id, GameEntry.user_id == viewer_id)).outerjoin(
                    GameChildState, and_(GameChildState.work_id == CatalogueEntity.id, GameChildState.user_id == viewer_id, GameChildState.base_entry_id.is_not(None)))
            for row in (await db.execute(query)).all():
                known[str(row[0])] = row
    bundle_originals = {}
    if known:
        bundle_entity_ids = {
            known[str(row['igdb_id'])][1]
            for row in rows
            if row.get('game_class') == 'bundle' and str(row['igdb_id']) in known
        }
        if bundle_entity_ids:
            from core.game_release_bundles import original_ids
            bundle_originals = await original_ids(db, bundle_entity_ids)
    if check_local_visibility:
        from core.game_local_browse import _is_inactive, _is_mobile_only
    cards = []
    seen_igdb: set[int] = set()
    seen_entities: set[int] = set()
    for row in rows:
        igdb_id = row.get('igdb_id')
        if igdb_id in seen_igdb:
            continue
        identity = known.get(str(igdb_id))
        if check_local_visibility:
            if identity is None:
                continue
            attrs = identity[6] or {}
            if _is_inactive(attrs) or _is_mobile_only(attrs):
                continue
            if hide_erotic_games and attrs.get('is_erotic') is True:
                continue
        entity_id = identity[1] if identity else None
        canonical_id = bundle_originals.get(entity_id, entity_id) if entity_id is not None else None
        if canonical_id is not None:
            if canonical_id in seen_entities:
                continue
            seen_entities.add(canonical_id)
        if igdb_id is not None:
            seen_igdb.add(igdb_id)
        cards.append({key: value for key, value in row.items() if key not in {
            'identity_evidence', 'platform_ids', 'is_erotic', 'rating_count', 'hypes', 'total_rating',
            'ai_keywords', 'canonical_id'}} | {
            'id': canonical_id,
            'list_status': (identity[2] or identity[4]) if identity else None,
            'score': (identity[3] if identity[2] else identity[5]) if identity else None,
        })
    return {key: value for key, value in page.items() if key not in {'rows', 'prepared'}} | {'results': cards}
