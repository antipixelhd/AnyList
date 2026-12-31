"""Bounded quick-search discovery using canonical contributors and existing providers."""
import asyncio
import hashlib
import re
import unicodedata
from collections import defaultdict
from types import SimpleNamespace

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import load_only

from core import settings_store, tmdb
from core.config import settings as app_settings
from core.contributor_details import is_actor, positive_id
from core.contributor_roles import preferred_role, primary_profession
from core.credit_roles import work_credit
from core.person_identities import canonical_people
from core.game_company_discovery import discover_companies
from core.game_people_discovery import discover_people
from core.game_search import matches_partial
from core.principal_credits import remote_person_kind, number, group
from core.statistics_staff import role_label, role_order
from core.studio_names import studio_name
from core.studio_discovery import verified_studios
from core.studio_groups import matching_studio_members
from core.contributor_evidence import cached_evidence, evidence_key, local_evidence, work_summary, verification_policy
from core.catalog_search import result_filters
from core.catalog_search import search_normalize
from models import GlobalSettings
from models.catalogue import CatalogueEntity, CatalogueIdentity, ContributorSearch

KINDS = ('actor', 'staff', 'studio')
PATHS = {'actor': 'actors', 'staff': 'person', 'studio': 'studio'}
LIMIT = 8
MAX_CANDIDATES = 8
PEOPLE_POPULARITY_FLOOR = 0.1
# Keep keystroke-triggered sorting from occupying the shared VPS's entire
# connection pool. Waiting searches stay cancellable and do not spawn threads.
_local_search_slots = asyncio.Semaphore(2)
_PERSON_NAME = re.compile(r"[^\W_]+(?:[’'-][^\W_]+)*(?:\s+[^\W_]+(?:[’'-][^\W_]+)*)*")


def person_name_spelling(name):
    return ' '.join(re.findall(r'[^\W_]+', unicodedata.normalize('NFC', name).casefold()))


async def name_candidates(db, statement, predicate, ordering, term, *, recover_typos):
    rows = (await db.execute(statement.where(predicate).order_by(*ordering).limit(80))).all()
    if rows or not recover_typos or len(term) < 5 or not _PERSON_NAME.fullmatch(term):
        return rows

    # Use the existing partial trigram index only after a literal miss. A
    # bounded name check rejects nearby trigram hits with unrelated words.
    text = ContributorSearch.search_text
    similarity = func.strict_word_similarity(term, text).label('typo_similarity')
    close = (await db.execute(statement.add_columns(text, similarity)
        .where(text.bool_op('%>>')(term)).order_by(similarity.desc(), *ordering).limit(16))).all()
    return [row for row in close if matches_partial(term, row.search_text)]


def result(person, kind, roles=(), key=None):
    return {'key': key or f'catalogue:{person.id}', 'name': studio_name(person.name) if kind == 'studio' else person.name,
            'image': person.image_url, 'roles': sorted(set(roles), key=lambda label: (role_order(label), label))[:2],
            'url': f'/{PATHS[kind]}/{key or f"catalogue:{person.id}"}'}


def search_department(summary):
    return select(CatalogueEntity.attributes['known_for_department'].astext).where(
        CatalogueEntity.id == summary.entity_id).scalar_subquery().label('department')


def credit_kind(person, credit):
    if person.kind == 'organization':
        return 'studio' if credit.role == 'producer' else None
    if not work_credit(role_label(credit), credit.character_label if is_actor(credit) else None):
        return None
    if not is_actor(credit) and group(credit) is None:
        return None
    return 'actor' if is_actor(credit) else 'staff'


def searchable_contributor(summary):
    identity = select(1).where(
        CatalogueIdentity.entity_id == summary.entity_id,
        CatalogueIdentity.namespace.in_(('tmdb.person', 'imdb.person')),
    ).limit(1).scalar_subquery()
    return or_(summary.kind == 'organization', identity.is_not(None))


async def local_matches(db, term, kind):
    async with _local_search_slots:
        return await _local_matches(db, term, kind)


async def _local_matches(db, term, kind):
    # Counts and roles are maintained when credits change, never aggregated on
    # each keystroke. People also read just the public department scalar.
    pattern = '%' + term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    summary = ContributorSearch
    members = matching_studio_members(term) if kind in ('all', 'studio') else ()
    branded_ids = select(CatalogueIdentity.entity_id).where(CatalogueIdentity.namespace == 'tmdb.company',
        CatalogueIdentity.external_id.in_([str(i) for i in members]))
    count = summary.actor_count if kind == 'actor' else summary.staff_count if kind == 'staff' else summary.work_count
    person_fields = (summary.actor_count, summary.staff_count, search_department(summary)) if kind == 'people' else ()
    statement = select(summary.entity_id, summary.kind, summary.name, summary.image_url,
        count.label('work_count'), summary.roles, *person_fields,
        select(CatalogueIdentity.external_id).where(CatalogueIdentity.entity_id == summary.entity_id,
            CatalogueIdentity.namespace == case((summary.kind == 'organization', 'tmdb.company'), else_='tmdb.person'))
            .order_by(CatalogueIdentity.external_id).limit(1).scalar_subquery().label('tmdb_id')).where(
        summary.kind.in_(('organization',) if kind == 'studio' else ('person',) if kind != 'all' else ('person', 'organization')),
        summary.work_count > 0, count > 0, searchable_contributor(summary),
    )
    ordering = (case((func.lower(summary.name) == term.casefold(), 0), else_=1),
                (count + 0).desc(), func.lower(summary.name), summary.entity_id)
    matches = await name_candidates(db, statement,
        or_(summary.search_text.ilike(pattern, escape='\\'), summary.entity_id.in_(branded_ids) if members else False),
        ordering, term, recover_typos=kind in ('people', 'actor', 'staff'))
    return screen_groups(matches, kind)


def screen_groups(matches, kind):
    groups = {k: [] for k in KINDS}
    for row in matches:
        person = SimpleNamespace(id=row.entity_id, kind=row.kind, name=row.name, image_url=row.image_url)
        roles = defaultdict(set)
        for role, label in row.roles:
            credit = SimpleNamespace(role=role, role_label=label, character_label=None)
            section = credit_kind(person, credit)
            if section and (kind in ('all', 'people') or section == kind):
                roles[section].add(role_label(credit))
        for section, labels in roles.items():
            groups[section].append({**result(person, section, labels), '_works': row.work_count,
                '_native': positive_id(row.tmdb_id), **({'_department': row.department,
                    '_role_works': row.actor_count if section == 'actor' else row.staff_count} if kind == 'people' else {}),
                **({'_typo_similarity': row.typo_similarity} if hasattr(row, 'typo_similarity') else {})})
    return groups


async def game_matches(db, term, kind, *, candidate_ids=(), recover_typos=True):
    """Read fresh verified game summaries; never scan careers per keystroke."""
    summary = ContributorSearch
    pattern = '%' + term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    count = summary.game_actor_count if kind == 'actor' else summary.game_staff_count if kind == 'staff' else summary.game_work_count
    person_fields = (search_department(summary),) if kind == 'people' else ()
    statement = select(summary.entity_id, summary.kind, summary.name, summary.image_url,
        summary.game_work_count, summary.game_actor_count, summary.game_staff_count, summary.game_roles, *person_fields,
        select(CatalogueIdentity.external_id).where(CatalogueIdentity.entity_id==summary.entity_id,
            CatalogueIdentity.namespace=='tmdb.person').limit(1).scalar_subquery().label('tmdb_id')).where(
        summary.kind.in_(('organization',) if kind == 'studio' else ('person',) if kind != 'all' else ('person','organization')),
        summary.game_work_count > 0, count > 0, searchable_contributor(summary),
    )
    ordering = (case((func.lower(summary.name) == term.casefold(), 0), else_=1),
                (count + 0).desc(), func.lower(summary.name), summary.entity_id)
    async with _local_search_slots:
        rows = await name_candidates(db, statement, or_(summary.search_text.ilike(pattern, escape='\\'),
            summary.entity_id.in_(candidate_ids) if candidate_ids else False), ordering, term,
            recover_typos=recover_typos and kind in ('people', 'actor', 'staff'))
    return game_groups(rows, kind)


def game_groups(rows, kind):
    from core.game_contributor_works import ACTING, COMPANIES
    groups = {section: [] for section in KINDS}
    for row in rows:
        person = SimpleNamespace(id=row.entity_id, kind=row.kind, name=row.name, image_url=row.image_url)
        roles = defaultdict(set)
        for role, label in row.game_roles:
            section = ('studio' if role in COMPANIES else None) if row.kind == 'organization' else 'actor' if role in ACTING else 'staff'
            if section and kind in ('all','people',section):
                roles[section].add(label or role.replace('_',' ').title())
        for section, labels in roles.items():
            works = row.game_actor_count if section == 'actor' else row.game_staff_count if section == 'staff' else row.game_work_count
            item = result(person, section, labels)
            groups[section].append({**item, 'url': item['url'] + '?media_type=game', '_works': works,
                '_native':positive_id(row.tmdb_id), **({'_department': row.department, '_role_works': works} if kind == 'people' else {}),
                **({'_typo_similarity': row.typo_similarity} if hasattr(row, 'typo_similarity') else {})})
    return groups


def merge_game_matches(groups, games):
    """Only canonical identity combines domains; namesakes remain separate."""
    for section in KINDS:
        known = {row['key']: row for row in groups[section]}
        natives={row['_native']:row for row in groups[section] if row.get('_native')}
        for row in games[section]:
            provider_candidate=row['key'] not in known and row.get('_native') in natives
            if provider_candidate:
                item=natives[row['_native']]
                item.update(key=row['key'],url=row['url'].removesuffix('?media_type=game'))
                known[row['key']]=item
            if row['key'] not in known:
                groups[section].append(row)
                known[row['key']] = row
            else:
                item = known[row['key']]
                item['name'] = row['name']
                item['roles'] = sorted(set(item.get('roles', ())) | set(row['roles']), key=lambda label:(role_order(label),label))[:2]
                item['_screen_works'] = item.get('_screen_works', item.get('_works', 0))
                item['_game_works'] = item.get('_game_works', 0) + row.get('_game_works', row['_works'])
                item['_works'] = item.get('_works', 0) + row['_works']
                item['image'] = (row.get('image') or item.get('image')) if provider_candidate else row.get('image')
                if '_role_works' in item or '_role_works' in row:
                    item['_role_works'] = item.get('_role_works', 0) + row.get('_role_works', row['_works'])
                if not item.get('_department') and row.get('_department'):
                    item['_department'] = row['_department']
    return groups


def ranked_results(groups, term, *, people=False, people_pending=False):
    query = search_normalize(term)
    spelling = person_name_spelling(term) if people else ''
    def exact_person(item):
        return spelling and (item.get('_exact_name') or person_name_spelling(item['name']) == spelling)

    def rank(item, section):
        name = search_normalize(item.get('name', ''))
        similarity = item.get('_typo_similarity', 0)
        full_token = '_recognition' in item and query in name.split()
        match = 0 if name == query or exact_person(item) else 1 if name.startswith(query) or full_token else 3 if similarity else 2
        recognition = number(item.get('_recognition', item.get('_popularity')))
        works = item.get('_works', 0)
        if section == 'studio':
            recent = (item.get('_latest') or '').replace('-', '')
            recent = int(recent) if recent.isdecimal() else 0
            return (match, -similarity, -recognition, -works, -recent, not bool(item.get('image')), name, item['key'])
        return (match, -similarity, -recognition, -works, not bool(item.get('image')), name, item['key'])
    if people:
        candidates = [(section, row) for section in ('actor', 'staff') for row in groups[section]]
        canonical = {row['_native']: row['key'] for _, row in candidates
                     if row.get('_native') and row['key'].startswith('catalogue:')}
        by_person = defaultdict(list)
        for section, row in sorted(candidates, key=lambda pair: rank(pair[1], pair[0])):
            by_person[canonical.get(row.get('_native'), row['key'])].append((section, row))
        ordered = list(by_person.items())
        exact = {key for key, matches in ordered if any(exact_person(row) for _, row in matches)}
        # A local typo recovery cannot make a verified exact name a fallback.
        if exact:
            ordered = [(key, matches) for key, matches in ordered
                       if key in exact or any(not row.get('_typo_similarity') or
                           (' ' in query and row['_typo_similarity'] >= .85)
                           for _, row in matches)]
        primary = set()
        for key, matches in ordered:
            popularity = max((row['_popularity'] for _, row in matches if row.get('_popularity') is not None),
                             default=PEOPLE_POPULARITY_FLOOR)
            if popularity >= PEOPLE_POPULARITY_FLOOR:
                primary.add(key)
        # Wait for the existing verification to settle before opening the fallback.
        if not primary and not people_pending:
            visible = ordered
        else:
            if not people_pending and primary.isdisjoint(exact):
                primary.update(exact)
            visible = [(key, matches) for key, matches in ordered if key in primary]
        cards = []
        for key, matches in visible[:LIMIT]:
            best_role, best = matches[0]
            department = next((row['_department'] for _, row in matches if primary_profession(row.get('_department'))[0]), None)
            counts = {role: max((row.get('_role_works', row.get('_works', 0)) for section, row in matches
                                if section == role), default=0) for role in ('actor', 'staff')}
            role = preferred_role(department, counts, fallback=best_role)
            label = primary_profession(department)[1]
            if not label:
                label = 'Actor' if role == 'actor' else next(
                    (row['roles'][0] for section, row in matches if section == role and row['roles']), None)
            game_only = all(row['url'].endswith('?media_type=game') for _, row in matches)
            from core.quick_search_intent import score_contributor_item
            merged_person = {
                'name': best['name'],
                '_screen_works': max((row.get('_screen_works', 0 if row['url'].endswith('?media_type=game') else row.get('_works', 0)) for _, row in matches), default=0),
                '_game_works': max((row.get('_game_works', row.get('_works', 0) if row['url'].endswith('?media_type=game') else 0) for _, row in matches), default=0),
                '_reach': max((row.get('_reach', 0) for _, row in matches), default=0),
                '_votes': max((row.get('_votes', 0) for _, row in matches), default=0),
                '_popularity': max((row['_popularity'] for _, row in matches if row.get('_popularity') is not None), default=None),
                '_recognition': max((row['_recognition'] for _, row in matches if row.get('_recognition') is not None), default=None),
            }
            cards.append({'key': key, 'name': best['name'],
                'image': next((row['image'] for _, row in matches if row.get('image')), None),
                'roles': [label] if label else [], 'url': f'/person/{key}' + ('?media_type=game' if game_only else ''),
                'intent_score': score_contributor_item(term, merged_person, kind='people')})
        return {'people': cards}
    from core.quick_search_intent import score_contributor_item
    return {section: [{**{key: value for key, value in item.items() if not key.startswith('_')},
                       'intent_score': score_contributor_item(term, item, kind='studio' if section == 'studio' else 'people')}
                     for item in sorted(rows, key=lambda item: rank(item, section))[:LIMIT]]
            for section, rows in groups.items()}


async def verified_people(db, viewer, groups, api_key, section_pending=None, *, policy=None):
    if not groups['actor'] and not groups['staff']:
        return False
    if policy is None:
        filters = await result_filters(db, viewer)
        settings = await db.get(GlobalSettings, 1)
        show_anime = settings is None or settings.show_anime
    else:
        filters, show_anime = policy['filters'], policy['show_anime']
    jobs, summaries = {}, {}
    for section in ('actor', 'staff'):
        groups[section] = groups[section][:MAX_CANDIDATES]
        for row in groups[section]:
            if row.get('_native'):
                key, config = evidence_key('person', row['_native'], filters, show_anime)
                jobs[key] = config
                summaries.setdefault(key, []).append((section, filters, show_anime, True))
    local_by_section={'actor':{},'staff':{}}
    values_by_section={'actor':{},'staff':{}}
    async def established(evidence):
        settled=set(jobs)
        for section in ('actor','staff'):
            local_candidates = []
            needs_witness = []
            for row in groups[section]:
                if not row.get('_native'):
                    local_candidates.append(row)
                    continue
                key=evidence_key('person',row['_native'],filters,show_anime)[0]
                saved = evidence.get(key)
                value=work_summary(saved,section,filters,show_anime,existence_only=True)
                # A known-for work can establish eligibility before we need
                # a filmography. An inconclusive shortlist leaves it unknown.
                if value is None and row.get('_known_for'):
                    field = 'cast' if section == 'actor' else 'crew'
                    value = work_summary({field: row['_known_for']}, section, filters, show_anime,
                                         existence_only=True)
                values_by_section[section][key]=value
                if value and value['works']:
                    continue
                if not (saved and saved.get('_fresh') and saved.get('complete')):
                    local_candidates.append(row)
                needs_witness.append((key, row['key']))
            if local_candidates and not app_settings.local_contributor_search_enabled:
                local_by_section[section] = await local_evidence(db, local_candidates, section, filters, show_anime)
            settled.difference_update(key for key, identity in needs_witness if identity not in local_by_section[section])
        return settled
    evidence, pending = await cached_evidence(db, jobs, viewer.id, enqueue=bool(api_key),
        summaries=summaries, established=established, skip_settled_initial=True)
    for section in ('actor', 'staff'):
        local=local_by_section[section]
        waiting=False
        output = []
        for row in groups[section]:
            key = evidence_key('person', row['_native'], filters, show_anime)[0] if row.get('_native') else None
            value = values_by_section[section].get(key)
            if local.get(row['key']) or (value and value['works']):
                output.append(row)
            if key and (evidence.get(key) or {}).get('_pending') and not local.get(row['key']) and not (value and value['works']):
                waiting=True
        groups[section] = output
        if section_pending is not None:section_pending[section]=waiting
    return any((section_pending or {}).values()) if section_pending is not None else pending and bool(api_key)


async def _discover_candidates(db, viewer, term, kind, key):
    # Local contributor mode is catalogue-only.  In particular, do not turn a
    # miss into a TMDB discovery request.  ``screen_matches`` is also used by
    # expanded/unfiltered searches, so this guard belongs at the discovery
    # boundary rather than only in the quick-search wrapper.
    if app_settings.local_contributor_search_enabled:
        return await local_matches(db, term, kind), False
    groups = await local_matches(db, term, kind)
    if not key:
        return groups, False

    async def remote(company=False):
        try:
            async with asyncio.timeout(8):
                response = await (tmdb.search_company(term, api_key=key) if company else tmdb.search_people(term, api_key=key))
            return response.get('results') or []
        except Exception:
            return None

    people, companies = await asyncio.gather(
        remote() if kind != 'studio' else asyncio.sleep(0, result=[]),
        remote(True) if kind in ('all', 'studio') else asyncio.sleep(0, result=[]))
    failed = people is None or companies is None
    sources = [('person', row) for row in (people or [])[:MAX_CANDIDATES]] + [('company', row) for row in (companies or [])[:MAX_CANDIDATES]]
    native_ids = {str(row['id']) for _, row in sources if positive_id(row.get('id'))}
    mappings = (await db.execute(select(CatalogueIdentity, CatalogueEntity).join(
        CatalogueEntity, CatalogueEntity.id == CatalogueIdentity.entity_id).where(
        CatalogueIdentity.namespace.in_(('tmdb.person', 'tmdb.company')), CatalogueIdentity.external_id.in_(native_ids))
        .options(load_only(CatalogueEntity.id,CatalogueEntity.kind,CatalogueEntity.name,CatalogueEntity.image_url,
            CatalogueEntity.canonical_person_id,CatalogueEntity.canonical_company_id)))).all() if native_ids else []
    roots = await canonical_people(db, [person for _, person in mappings], lightweight=True)
    known = {(identity.namespace, identity.external_id): roots[person.id] for identity, person in mappings}
    seen = {section: {row['key'] for row in rows} for section, rows in groups.items()}
    spelling = person_name_spelling(term) if kind == 'people' else ''
    for provider_kind, raw in sources:
        native = positive_id(raw.get('id'))
        if not native or not raw.get('name') or raw.get('adult'):
            continue
        exact_name = bool(spelling) and any(person_name_spelling(name) == spelling
            for name in (raw['name'], raw.get('original_name')) if name)
        section = 'studio' if provider_kind == 'company' else remote_person_kind(raw, exact_name=exact_name)
        if section is None:
            continue
        if kind not in ('all', 'people') and section != kind:
            continue
        person = known.get((f'tmdb.{provider_kind}', str(native)))
        identity = f'catalogue:{person.id}' if person else f'tmdb:{native}'
        popularity = number(raw['popularity']) if raw.get('popularity') is not None else None
        if identity in seen[section]:
            for item in groups[section]:
                if item['key'] == identity:
                    item['_popularity'] = popularity
                    item['_native'] = item.get('_native') or native
                    if section != 'studio': item['_known_for'] = raw.get('known_for') or []
                    if exact_name: item['_exact_name'] = True
                    if kind == 'people' and not primary_profession(item.get('_department'))[0]:
                        item['_department'] = raw.get('known_for_department')
            continue
        if person:
            item = result(person, section)
        else:
            image = raw.get('logo_path') if section == 'studio' else raw.get('profile_path')
            item = {'key': identity, 'name': studio_name(raw['name']) if section == 'studio' else raw['name'], 'image': f'https://image.tmdb.org/t/p/w185{image}' if image else None,
                    'roles': [] if section == 'studio' else [raw.get('known_for_department') or 'Crew'],
                    'url': f'/{PATHS[section]}/{identity}'}
        groups[section].append({**item, '_popularity': popularity,
            '_native':native, **({'_known_for':raw.get('known_for') or []} if section != 'studio' else {}),
            **({'_department': raw.get('known_for_department'), '_exact_name': exact_name} if kind == 'people' else {})})
        seen[section].add(identity)
    return groups, failed


_candidate_cache = tmdb._TTLCache(maxsize=128, budget_name="contributor_candidates")


async def screen_matches(db, viewer, term, kind, section_pending=None):
    key = await settings_store.get_user_tmdb_key(db, viewer.id)
    identity = (app_settings.local_contributor_search_enabled, viewer.id, term.strip().casefold(), kind, hashlib.sha256(str(key).encode()).digest())
    cached = _candidate_cache.get(identity)
    if cached is None:
        groups, failed = await _discover_candidates(db, viewer, term, kind, key)
        if not failed:
            _candidate_cache.set(identity, {'groups': groups}, 60)
    else:
        groups, failed = cached['groups'], False
    # _TTLCache already isolates the shortlist with copies on set/get. Merge
    # fresh game evidence only after movie/series verification, outside it.
    # Re-evaluate current saved filters on every poll. Only name/identity discovery
    # is cached; shared work evidence is independently versioned and leased.
    for row in groups['studio']:
        name = row.get('name', '').casefold()
        query = term.casefold()
        row['_match'] = 0 if name == query else 1 if name.startswith(query) else 2
    policy = await verification_policy(db, viewer) if any(groups.values()) else None
    groups['studio'], studios_pending = await verified_studios(db, viewer, groups['studio'], key, policy=policy)
    people_pending = await verified_people(db, viewer, groups, key, section_pending, policy=policy)
    if section_pending is not None:
        section_pending['studio'] = studios_pending
    return groups, failed, studios_pending or people_pending


async def settle_game_discovery(db,groups,people,companies):
    from core.search_demand import mark, current
    scopes=[]
    for discovery in (people,companies):
        if 'pending_jobs' not in discovery:continue
        states={}
        for section,jobs in discovery['pending_jobs'].items():
            known={row['key'] for row in groups[section]}
            waiting=[job for job in jobs if f'catalogue:{job["id"]}' not in known]
            states[section]=bool(waiting)
            scopes.extend(scope for job in waiting for scope in job['scopes'])
        discovery['pending_sections']=states
        discovery['pending']=any(states.values())
    if scopes and current.get() is not None:
        await mark(db,scopes)
        await db.commit()


def game_people_unavailable(discovery, results):
    coverage_only_ids = discovery.get('coverage_only_ids')
    if coverage_only_ids and {f'catalogue:{person_id}' for person_id in coverage_only_ids}.issubset(
            row['key'] for row in results.get('people', ())):
        return False
    return discovery.get('unavailable', discovery['partial'])


async def search_contributors(db, viewer, term, kind='all', work_domain='all', *, group_people=False,
                              expand=False, search_id=None, search_generation=0):
    from core.game_access import allowed, require
    from core import search_demand
    if work_domain == 'game':
        require(viewer)
    if not allowed(viewer):
        work_domain = 'movies_series'
    if app_settings.local_contributor_search_enabled:
        from core.local_contributor_search import local_results
        local = await local_results(db, viewer, term, kind, work_domain, group_people)
        if local is not None:
            return local
        # A local miss is a complete empty result.  Falling through here would
        # make local mode query TMDB, including for expanded/unfiltered calls.
        result_sections = ('people',) if group_people else KINDS
        if group_people and kind == 'all':
            result_sections = ('people', 'studio')
        return {
            'results': {section: [] for section in result_sections},
            'partial': False,
            'unavailable': False,
            'verification_pending': False,
            'section_pending': {section: False for section in result_sections},
            **({'game_coverage': 'saved_credits'} if work_domain != 'movies_series' else {}),
        }
    demand = await search_demand.begin(db, viewer.id, search_id, search_generation, term, work_domain) if search_id else None
    with search_demand.context(demand):
        return await provider_results(db, viewer, term, kind, work_domain, group_people)


async def provider_results(db, viewer, term, kind, work_domain, group_people):
    from core.game_search_samples import sample_matches
    sections = {section:False for section in KINDS}
    if work_domain == 'game':
        companies, people = await asyncio.gather(discover_companies(db, term, kind), discover_people(db, term, kind))
        groups = await game_matches(db, term, kind, candidate_ids=companies['ids'] + people['ids'])
        groups = merge_game_matches(groups, await sample_matches(db, people.get('samples'), kind, groups))
        await settle_game_discovery(db,groups,people,companies)
        pending_sections = {**people.get('pending_sections', {'actor':people['pending'], 'staff':people['pending']}), 'studio':companies['pending']}
        if group_people:
            pending_sections = {'people': pending_sections['actor'] or pending_sections['staff']}
        results = ranked_results(groups, term, people=group_people, people_pending=pending_sections.get('people', False))
        return {'results': results,
            'partial': companies['partial'] or people['partial'],
            'unavailable': companies['partial'] or game_people_unavailable(people, results),
            'verification_pending': companies['pending'] or people['pending'], 'game_coverage': 'saved_credits',
            'section_pending': pending_sections,
            **({'retry_after': 2 if companies['pending'] else people.get('retry_after', 2)} if companies['pending'] or people['pending'] else {})}
    companies = {'ids': [], 'pending': False, 'partial': False}
    people = {'ids': [], 'pending': False, 'partial': False}
    if work_domain == 'all':
        # Publish saved/screen matches without waiting for cold game providers.
        # The shared source cache owns discovery after this request returns;
        # pending responses keep the existing verification polling active.
        screen, companies, people = await asyncio.gather(
            screen_matches(db, viewer, term, kind, sections),
            discover_companies(db, term, kind, progressive=True),
            discover_people(db, term, kind, progressive=True))
        groups, failed, pending = screen
        game_results = await game_matches(db, term, kind, candidate_ids=companies['ids'] + people['ids'],
            recover_typos=not (groups['actor'] or groups['staff'] or sections['actor'] or sections['staff']))
        groups = merge_game_matches(groups, game_results)
        groups = merge_game_matches(groups, await sample_matches(db, people.get('samples'), kind, groups))
        await settle_game_discovery(db,groups,people,companies)
    else:
        groups, failed, pending = await screen_matches(db, viewer, term, kind, sections)
    sections = {section: sections[section] or (companies['pending'] if section == 'studio' else
        people.get('pending_sections', {}).get(section, people['pending'])) for section in KINDS}
    if group_people:
        sections = {'people': sections['actor'] or sections['staff']}
    results = ranked_results(groups, term, people=group_people, people_pending=sections.get('people', False))
    return {'results': results,
            'partial': failed or companies['partial'] or people['partial'],
            'unavailable': failed or companies['partial'] or game_people_unavailable(people, results),
            'verification_pending':pending or companies['pending'] or people['pending'],
            'section_pending':sections,
            **({'retry_after': 2 if pending or companies['pending'] else people.get('retry_after', 2)} if pending or companies['pending'] or people['pending'] else {}),
            **({'game_coverage':'saved_credits'} if work_domain == 'all' else {})}
