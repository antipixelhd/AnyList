"""Search reads evidence; a leased, bounded worker verifies public works.

Never store provider credentials, personal lists, or import discovered titles.
Person credits and bounded popularity-sorted studio samples are shared across
viewers and policies. Personal eligibility is evaluated from that public evidence.
"""
import asyncio
import hashlib
import json
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import String, case, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import array, insert
from sqlalchemy.orm import aliased, defer

from core import person_portrait, settings_store, tmdb
from core.browse import anime_visible
from core.catalog_search import apply_result_filters, matches_result_filters, title_ends_with_world_premiere
from core.credit_roles import work_credit
from core.studio_groups import studio_companies, studio_root
from db import AsyncSessionLocal
from models.catalogue import CatalogueCredit, CatalogueEntity, ContributorEvidence

MAX_PENDING = 256
PROVIDER_SLOTS = 4
VERSION = 3
log = logging.getLogger(__name__)
_wake = asyncio.Event()
_summary_cache = tmdb._TTLCache(maxsize=512, budget_name="contributor_evidence")
PERSON_PROFILE_FIELDS = ('id', 'name', 'imdb_id', 'profile_path', 'biography', 'birthday',
                         'deathday', 'place_of_birth', 'known_for_department',
                         'also_known_as', 'origin_country', 'country', 'homepage')


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def demand_scope(kind, native, variant):
    return f'evidence:{kind}:{native}:{variant}'


def evidence_key(kind, native, filters, show_anime):
    # Person credits are unchanged: retain their existing durable cache keys.
    config = {'version': 2 if kind == 'person' else VERSION}
    if kind == 'studio':
        native = studio_root(native)
        config.update(companies=studio_companies(native), scope='popular_work_sample',
                      minimum_runtime=filters.get('min_runtime', 0))
    variant = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    return (kind, native, variant), config


def company_profile_key(native):
    return ('company', native, 'profile:v1'), {'version': 1}


def eligible_work(raw, kind, filters, show_anime, *, released=False):
    if (not raw.get('id') or raw.get('adult') or kind not in ('movie', 'series')
            or title_ends_with_world_premiere(raw)):
        return False
    if released and not '0000' < (raw.get('release_date') or raw.get('first_air_date') or '') <= date.today().isoformat():
        return False
    from core.discovery_policy import DiscoveryPolicy
    policy = DiscoveryPolicy(min_popularity=filters.get('min_popularity', 0))
    personal = {key: value for key, value in filters.items() if key in ('min_runtime', 'excluded_genres')}
    return policy.accepts(raw) and matches_result_filters(raw, kind, **personal) and anime_visible(raw, show_anime)


def _summary_key(identity, section, filters, show_anime, existence_only=False):
    return (tuple(identity), section, json.dumps(filters, sort_keys=True), show_anime, existence_only)


def work_summary(payload, section, filters, show_anime, *, existence_only=False):
    identity = payload.get('_cache_identity') if payload and payload.get('_fresh') else None
    key = _summary_key(identity, section, filters, show_anime, existence_only) if identity else None
    if payload and '_cached_summaries' in payload:
        # Retain the request's snapshot even if its shared TTL expires between
        # reading the evidence header and applying the result policy.
        return payload['_cached_summaries'].get(key)
    if key:
        cached = _summary_cache.get(key)
        if cached is not None:
            return cached['value']
    value = _work_summary(payload, section, filters, show_anime, existence_only=existence_only)
    if key and value is not None:
        _summary_cache.set(key, {'value': value, 'complete': payload.get('complete', True)}, 60)
    return value


def _work_summary(payload, section, filters, show_anime, *, existence_only=False):
    if payload is None:
        return None
    rows = payload.get('works', []) if section == 'studio' else (payload.get('cast', []) if section == 'actor' else payload.get('crew', []))
    visible = {}
    for row in rows:
        kind = {'movie': 'movie', 'tv': 'series'}.get(row.get('media_type'))
        if section != 'studio' and not work_credit('Actor' if section == 'actor' else row.get('job'), row.get('character')):
            continue
        if section == 'staff' and str(row.get('job', '')).casefold() in ('actor', 'acting'):
            continue
        if eligible_work(row, kind, filters, show_anime, released=section == 'studio'):
            # People search consumes eligibility only. Keep full counts for
            # studio ranking and callers that explicitly request a summary.
            if existence_only:
                return {'works': 1, 'popularity': float(row.get('popularity') or 0),
                        'latest': row.get('release_date') or row.get('first_air_date') or ''}
            visible[(kind, row['id'])] = row
    if not visible and not payload.get('complete', True):
        return None
    return {'works': len(visible), 'popularity': max((float(r.get('popularity') or 0) for r in visible.values()), default=0), 'latest': max((r.get('release_date') or r.get('first_air_date') or '' for r in visible.values()), default='')}


async def verification_policy(db, viewer):
    """One request-owned policy read for people and studios; no private cache."""
    from sqlalchemy import Integer, literal
    from core.discovery_policy import DEFAULT_MIN_POPULARITY
    from core.result_categories import default_excluded_categories
    from models import GlobalSettings
    from models.profile import UserProfileData

    owner = select(literal(viewer.id if viewer else None, Integer).label('id')).subquery()
    row = (await db.execute(select(UserProfileData.user_id, UserProfileData.minimum_movie_runtime,
        UserProfileData.excluded_categories,
        select(GlobalSettings.show_anime).where(GlobalSettings.id == 1).scalar_subquery().label('show_anime'))
        .select_from(owner).outerjoin(UserProfileData, UserProfileData.user_id == owner.c.id))).one()
    filters = (dict(min_runtime=row.minimum_movie_runtime, excluded_genres=row.excluded_categories or [])
        if row.user_id is not None else dict(min_runtime=30, excluded_genres=default_excluded_categories()))
    return {'filters': filters, 'studio_filters': {**filters, 'min_popularity': DEFAULT_MIN_POPULARITY},
        'show_anime': row.show_anime is not False}


async def cached_evidence(db, jobs, viewer_id, *, enqueue=True, summaries=None, established=None,
                          skip_settled_initial=False, recent_failure=False):
    """Read headers once, uncached payloads only, and admit bounded refresh work."""
    if not jobs:
        if established:await established({})
        return {}, False
    table = ContributorEvidence
    current = now()
    from core.search_demand import mark, current as search_context
    statement = select(table).where(tuple_(table.kind, table.native_id, table.variant).in_(jobs))
    if summaries:
        statement = statement.options(defer(table.payload))
    existing = {(row.kind, row.native_id, row.variant): row for row in await db.scalars(statement)}
    payloads, missing = {}, []
    for key, row in existing.items():
        requests = (summaries or {}).get(key, ())
        if requests and row.expires_at and row.expires_at > current:
            resolved = {}
            for section, filters, show_anime, *options in requests:
                cache_key = _summary_key([*key, row.expires_at.isoformat()], section, filters, show_anime,
                    options[0] if options else False)
                value = _summary_cache.get(cache_key)
                if value is None:
                    break
                resolved[cache_key] = value['value']
            else:
                payloads[key] = {'complete': value['complete'], '_cached_summaries': resolved}
                continue
        if summaries:
            missing.append(key)
        else:
            payloads[key] = row.payload
    if missing:
        # Only uncached policies/evidence need the potentially huge JSON credits.
        # Cache hits still read expiry/queue state, so edits and invalidation are
        # observed without transferring the same filmographies on every poll.
        # A mixed people search needs cast for its actors and crew for its staff,
        # not both complete careers for every candidate. Leave the stored public
        # evidence intact for other roles, policies and contributor pages.
        shapes = {}
        fields = {'actor': 'cast', 'staff': 'crew', 'studio': 'works'}
        for key in missing:
            if key[0] != 'person':
                continue
            requested = frozenset(fields[request[0]] for request in summaries.get(key, ()))
            if requested:
                shapes.setdefault(requested, []).append(key)
        projections = [(tuple_(table.kind, table.native_id, table.variant).in_(keys),
            table.payload.op('-')(array(sorted({'cast', 'crew', 'works', 'person_identity',
                'domain_availability', 'person_profile', 'person_portrait', 'person_portrait_error',
                'screen_works', 'career_revision'} - requested)))) for requested, keys in shapes.items()]
        payload = case(*projections, else_=table.payload) if projections else table.payload
        payloads.update({(kind, native, variant): payload for kind, native, variant, payload in await db.execute(
            select(table.kind, table.native_id, table.variant, payload).where(
                tuple_(table.kind, table.native_id, table.variant).in_(missing)))})
    views={key: {**payload, '_fresh': bool(existing[key].expires_at and existing[key].expires_at > current),
                 '_cache_identity': [*key, existing[key].expires_at.isoformat() if existing[key].expires_at else None]}
           for key,payload in payloads.items() if payload is not None}
    settled=await established(views) if established else set()
    # A useful partial studio sample can rest without acquiring more pages.
    # A different viewer whose policy has no witness resumes the same public
    # sample. Failed checks retain their ordinary cooldown, never a negative.
    due = [key for key in jobs if
           (key not in existing and (not skip_settled_initial or key not in settled)) or
           (key in existing and
            (existing[key].expires_at is None or existing[key].expires_at <= current or
             (recent_failure and not existing[key].attempts and not (payloads.get(key) or {}).get(f'{key[0]}_profile')) or
             (key not in settled and (payloads.get(key) or {}).get('complete') is False and existing[key].attempts == 0
              and existing[key].next_attempt_at is None))
            and (existing[key].next_attempt_at is None or not recent_failure and existing[key].next_attempt_at <= current)
            and (existing[key].lease_until is None or existing[key].lease_until <= current))]
    active = [key for key, row in existing.items()
              if row.next_attempt_at is not None and row.next_attempt_at <= current + timedelta(seconds=8)]
    foreground=set(active+due)-settled
    pending = bool(set(active)-settled or (set(due)-settled if enqueue else set()))
    if enqueue and search_context.get() is not None and foreground:
        await mark(db, [demand_scope(*key) for key in foreground])
        await db.commit()
    if enqueue and due:
        # A competing admission or a full queue is temporary. Let the bounded
        # client refresh retry rather than leaving a fresh query empty forever.
        # Serialize admission only, never hold the lock over network requests.
        if await db.scalar(select(func.pg_try_advisory_xact_lock(724052))):
            count = await db.scalar(select(func.count()).select_from(table).where(table.next_attempt_at.is_not(None)))
            due = sorted(due,key=lambda key:key in settled)[:max(0, MAX_PENDING - count)]
            if due:
                scheduled = current + timedelta(seconds=60) if recent_failure else current
                failed = {'attempts': 1} if recent_failure else {}
                unscheduled = table.next_attempt_at.is_(None)
                missing_profile = ((table.attempts == 0) & func.coalesce(table.payload['person_profile'].astext,
                                   table.payload['company_profile'].astext).is_(None)
                                   if recent_failure else False)
                statement = insert(table).values([dict(kind=k[0], native_id=k[1], variant=k[2], config=jobs[k],
                    requested_by=viewer_id, next_attempt_at=scheduled, **failed) for k in due])
                await db.execute(statement.on_conflict_do_update(
                    index_elements=['kind', 'native_id', 'variant'],
                    set_={'next_attempt_at':scheduled, 'requested_by':viewer_id,
                          **({'attempts': func.greatest(table.attempts, 1)} if recent_failure else {})},
                    where=(table.expires_at.is_(None) | (table.expires_at <= current) | missing_profile |
                           (table.payload['complete'].as_boolean().is_(False) & (table.attempts == 0) &
                            table.next_attempt_at.is_(None))) &
                          (table.lease_until.is_(None) | (table.lease_until <= current)) &
                          (unscheduled if recent_failure else unscheduled | (table.next_attempt_at <= current))))
                from core import worker_signals
                await worker_signals.notify(db, 'contributor_evidence')
            await db.commit()
            _wake.set()
    if established:
        for key in foreground:views.setdefault(key,{'complete':False,'_fresh':False})
    for key,value in views.items():value['_pending']=enqueue and key in foreground
    return views, pending


async def local_evidence(db, rows, section, filters, show_anime, *, limit=8):
    """Check indexed qualifying-work existence; never transfer whole filmographies.

    Counts/latest dates belong to the precomputed summary and cached provider
    evidence. One eligible credit is sufficient for quick-search eligibility.
    """
    from sqlalchemy import Integer, and_, column, union_all, values
    from sqlalchemy.dialects.postgresql import JSONPATH
    from sqlalchemy import cast

    ids = list(dict.fromkeys(int(r['key'].split(':')[1]) for r in rows
                            if r['key'].startswith('catalogue:')))[:limit]
    if not ids:
        return {}
    candidates = values(column('id', Integer), name='candidates').data([(i,) for i in ids])
    person, work = aliased(CatalogueEntity), aliased(CatalogueEntity)
    credit, data = CatalogueCredit, work.attributes
    statement = select(work.id).join_from(person, credit,
        credit.contributor_id == person.id).join(work, work.id == credit.work_id).where(
        or_(person.id == candidates.c.id, person.canonical_person_id == candidates.c.id,
            person.canonical_company_id == candidates.c.id),
        credit.role == 'producer' if section == 'studio' else credit.role == 'actor' if section == 'actor' else credit.role != 'actor',
        ~func.coalesce(data['adult'].astext == 'true', False),
        ~func.coalesce(credit.character_label, '').op('~*')(r'\y(uncredited|archive footage|archive sound)\y'))
    if section == 'staff':
        from core.principal_credits import PRINCIPAL_JOBS
        statement = statement.where(func.lower(func.coalesce(credit.role_label, credit.role)).in_(PRINCIPAL_JOBS))
    if section != 'studio':
        from core.principal_credits import principal_clause
        statement = statement.where(principal_clause(credit, work.kind))
    if not show_anime:
        def contains(path):
            return func.coalesce(func.jsonb_path_exists(data, cast(path, JSONPATH)), False)
        # Match anime_visible's numeric-genre precedence and case-insensitive
        # names/countries, including provider production-country representations.
        animated = or_(data['genre_ids'].contains([16]), and_(
            or_(data['genre_ids'].astext.is_(None), data['genre_ids'] == []),
            contains('$.genres[*] ? (@ like_regex "^animation$" flag "i" || @.name like_regex "^animation$" flag "i")')))
        japanese = or_(data['original_language'].astext == 'ja',
            contains('$.origin_country[*] ? (@ like_regex "^jp$" flag "i")'),
            contains('$.production_countries[*] ? (@.iso_3166_1 like_regex "^jp$" flag "i")'))
        statement = statement.where(~func.coalesce(and_(animated, japanese), False))
    queries = []
    for kind in ('movie', 'series'):
        query = apply_result_filters(statement.where(work.kind == kind), data, kind,
            **{key: value for key, value in filters.items() if key in ('min_runtime', 'excluded_genres')})
        if filters.get('min_popularity'):
            from sqlalchemy import Float
            query = query.where(func.coalesce(data['popularity'].astext.cast(Float), 0) >= filters['min_popularity'])
        if section == 'studio':
            released = func.coalesce(func.nullif(data['release_date'].astext, ''), data['first_air_date'].astext, '')
            query = query.where(released > '0000', released <= date.today().isoformat())
        queries.append(query.correlate(candidates))
    eligible = union_all(*queries).exists()
    matches = await db.scalars(select(candidates.c.id).where(eligible))
    return {f'catalogue:{identity}': {'works': 1, 'latest': ''} for identity in matches}


async def person_evidence(profile, native):
    credits = profile.get('combined_credits')
    if profile.get('id') != native or not isinstance(credits, dict) or not all(
        isinstance(credits.get(field), list) for field in ('cast', 'crew')
    ):
        raise ValueError('Incomplete person credits')
    from core.contributor_availability import person_domains
    from core.screen_appearance_backfill import appearance_candidates
    payload = {'cast': credits['cast'], 'crew': credits['crew'], 'complete': True,
               'person_identity': {key: profile.get(key) for key in ('id', 'name', 'imdb_id', 'profile_path')},
               'appearance_candidates': appearance_candidates(credits['cast']),
               'domain_availability': await asyncio.to_thread(person_domains, credits)}
    if isinstance(profile.get('name'), str) and profile['name'].strip():
        from core.contributor_details import prepare_person_works

        payload['person_profile'] = {field: profile[field] for field in PERSON_PROFILE_FIELDS if field in profile}
        if 'profile_path' in profile:
            path = person_portrait.tmdb_path(profile['profile_path'])
            if profile['profile_path'] is not None and path is None:
                payload['person_profile'].pop('profile_path')
                payload['person_identity'].pop('profile_path')
        checked_at = now()
        payload['person_portrait'] = person_portrait.tmdb_observation(profile, checked_at=checked_at,
            recheck_after=evidence_expiry(payload, observed_at=checked_at))
        payload['screen_works'] = await asyncio.to_thread(prepare_person_works, profile)
        payload['career_revision'] = await asyncio.to_thread(
            career_revision, payload['person_profile'], payload['screen_works'])
    return payload


def evidence_expiry(payload, *, observed_at=None):
    if observed_at is None and (portrait := payload.get('person_portrait')):
        return datetime.fromisoformat(portrait['recheck_after'])
    return (observed_at or now()) + timedelta(days=7 if any(payload.get(k) for k in ('works', 'cast', 'crew', 'company_profile')) else 1)


def career_revision(profile, works=None):
    """Change the prepared career only when its saved public content changes."""
    data = json.dumps([profile, works], sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(data.encode()).hexdigest()


def company_evidence(profile, native):
    if profile.get('id') != native or not isinstance(profile.get('name'), str) or not profile['name'].strip():
        raise ValueError('Incomplete company profile')
    fields = ('id', 'name', 'description', 'logo_path', 'origin_country', 'headquarters', 'homepage')
    company = {field: profile[field] for field in fields if field in profile}
    return {'complete': True, 'company_profile': company, 'career_revision': career_revision(company)}


async def load_evidence(job, api_key):
    if job['kind'] == 'person':
        return await person_evidence(await tmdb.get_person(job['native_id'], api_key=api_key), job['native_id'])
    if job['kind'] == 'company':
        return company_evidence(await tmdb.get_company(job['native_id'], api_key=api_key), job['native_id'])
    config = job['config']
    if config.get('scope')=='domain_availability':
        async def domain(kind):
            response=await (tmdb.discover_movies if kind=='movie' else tmdb.discover_shows)(
                page=1,with_companies=config['companies'],vote_count_min=0,api_key=api_key)
            rows=response.get('results');total=response.get('total_results')
            if not isinstance(rows,list) or type(total) is not int or total<0 or bool(rows)!=(total>0):
                raise ValueError('Incomplete company domain evidence')
            return kind,'available' if total else 'empty'
        return {'complete':True,'domain_availability':{'studio':dict(await asyncio.gather(domain('movie'),domain('series')))}}
    previous = job.get('payload') or {}
    pages = previous.get('pages', {'movie':1, 'series':1}) if not previous.get('complete') else {'movie':1, 'series':1}
    async def discover(kind):
        page = pages.get(kind)
        if page is None:
            return kind, [], None
        filters = {'min_runtime': config.get('minimum_runtime', 0), 'excluded_genres': []}
        response = await (tmdb.discover_movies if kind == 'movie' else tmdb.discover_shows)(
            page=page, with_companies=config['companies'], vote_count_min=0,
            minimum_runtime=filters['min_runtime'] if kind == 'movie' else 0,
            excluded_genre_ids=filters['excluded_genres'], released_before=date.today().isoformat(),
            sort_by='popularity.desc', api_key=api_key)
        if not isinstance(response.get('results'), list) or 'total_pages' not in response:
            raise ValueError('Incomplete company works')
        rows = [{**r, 'media_type':'movie' if kind == 'movie' else 'tv'} for r in response['results']]
        visible = [r for r in rows if eligible_work(r, kind, filters, True, released=True)]
        # Finish a small shared sample on a later worker tick; personal filters
        # must never make another viewer fetch the same company pages again.
        # Search verifies a sample, not the complete studio timeline. A job has
        # a lifetime budget of two pages per media kind, even if no work fits.
        next_page = page + 1 if page < min(response['total_pages'], 2) else None
        return kind, visible, next_page
    results = await asyncio.gather(discover('movie'), discover('series'))
    works = [] if previous.get('complete') else list(previous.get('works', []))
    works.extend(row for _, rows, _ in results for row in rows)
    return {'works':works, 'pages':{kind:page for kind, _, page in results},
            'scope':'eligibility_sample',
            'complete':all(page is None for _, _, page in results)}


async def run_batch(factory=AsyncSessionLocal):
    """Admit a fair prefix costing at most four concurrent provider calls.

    Profiles need one request; studio discovery uses remaining media pages.
    """
    table, current = ContributorEvidence, now()
    from core.search_demand import active, fair_order, serve
    target = 'evidence:' + table.kind + ':' + table.native_id.cast(String) + ':' + table.variant
    async with factory() as db, db.begin():
        rows = list(await db.scalars(select(table).where(table.next_attempt_at <= current,
            or_(table.lease_until.is_(None), table.lease_until <= current))
            .order_by(case((active(target), 0), else_=1), fair_order(target), table.next_attempt_at)
            .limit(PROVIDER_SLOTS).with_for_update(skip_locked=True)))
        jobs = []
        remaining = PROVIDER_SLOTS
        for row in rows:
            # A refresh restarts page one; it must not renew old observations.
            payload = row.payload if row.expires_at is None or row.expires_at > current else None
            cost = 2 if row.kind == 'studio' else 1
            if row.kind == 'studio' and payload and not payload.get('complete') and row.config.get('scope') != 'domain_availability':
                pages = payload.get('pages', {'movie': 1, 'series': 1})
                cost = max(1, sum(pages.get(kind) is not None for kind in ('movie', 'series')))
            if cost > remaining:
                break  # Do not jump over an older/fairer studio for cheap work.
            remaining -= cost
            row.lease_token, row.lease_until = str(uuid.uuid4()), current + timedelta(seconds=45)
            job = {field:getattr(row, field) for field in ('kind', 'native_id', 'variant', 'config', 'payload', 'requested_by', 'lease_token', 'attempts')}
            job['payload'] = payload
            jobs.append(job)
        await serve(db, [demand_scope(job['kind'], job['native_id'], job['variant']) for job in jobs])
    policies = {}
    policy_lock = asyncio.Lock()
    async def policy_for(viewer_id):
        # Batch-owned private projections, never shared with another batch or
        # persisted in public evidence. Concurrent jobs for one viewer reuse it.
        async with policy_lock:
            if viewer_id not in policies:
                async with factory() as db:
                    viewer = SimpleNamespace(id=viewer_id) if viewer_id is not None else None
                    policies[viewer_id] = await verification_policy(db, viewer)
            return policies[viewer_id]
    async def process(job):
        values = {}
        try:
            async with factory() as db:
                key = await settings_store.get_user_tmdb_key(db, job['requested_by'] or -1)
            if not key:
                raise ValueError('Provider unavailable')
            async with asyncio.timeout(20):
                payload = await load_evidence(job, key)
                continuation = False
                if job['kind'] == 'studio' and not payload['complete']:
                    policy = await policy_for(job['requested_by'])
                    value = work_summary(payload, 'studio', policy['studio_filters'], policy['show_anime'])
                    continuation = not (value and value['works'])
            values = dict(payload=payload, attempts=0,
                expires_at=evidence_expiry(payload),
                # Finish unresolved checks without waiting for a client poll.
                # Useful samples park; a stricter later viewer can resume them.
                next_attempt_at=now() if continuation else None)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            values = dict(attempts=job['attempts'] + 1,
                next_attempt_at=now() + timedelta(seconds=min(3600, 60 * 2 ** min(job['attempts'], 6))))
            if job['kind'] == 'person':
                # Preserve the last successful observation. A denied or failed
                # refresh says nothing about whether the provider has a portrait.
                values['payload'] = case((func.jsonb_typeof(table.payload) == 'object',
                    table.payload.op('||')(func.jsonb_build_object('person_portrait_error',
                        func.jsonb_build_object('provider', 'tmdb', 'state', person_portrait.check_error(error))))),
                    else_=table.payload)
            if job['attempts'] >= 4:
                # Broken credentials/providers must not occupy every admission
                # slot forever. A later search can retry after the cooldown.
                values.update(next_attempt_at=None, expires_at=now() + timedelta(hours=6))
        async with factory() as db, db.begin():
            accepted=await db.execute(update(table).where(table.kind == job['kind'], table.native_id == job['native_id'],
                table.variant == job['variant'], table.lease_token == job['lease_token'])
                .values(**values, lease_token=None, lease_until=None).returning(table.native_id))
            if accepted.scalar_one_or_none() is not None and job['kind']=='person' and isinstance(values.get('payload'), dict):
                from core.person_identities import verified_tmdb_person
                from core.catalogue import IdentityConflict
                raw=values['payload'].get('person_identity')
                if raw:
                    try:await verified_tmdb_person(db,job['native_id'],raw)
                    except IdentityConflict:log.warning('Conflicting verified contributor identifiers left unresolved')
    await asyncio.gather(*(process(job) for job in jobs))
    return len(jobs)


async def scheduler():
    from core.worker_signals import TopicWaiter
    waiter = TopicWaiter('contributor_evidence')
    while True:
        waiter.clear()
        _wake.clear()
        try:
            count = await run_batch()
        except Exception:
            log.warning('Contributor verification tick failed')
            count = 0
        if _wake.is_set():
            continue
        if count:
            await waiter.wait(.05)
        else:
            await waiter.wait(30)
