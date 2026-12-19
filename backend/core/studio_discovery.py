"""Group reviewed studios and read work evidence without provider fan-out."""
from core.catalog_search import result_filters
from core.config import settings as app_settings
from core.discovery_policy import DEFAULT_MIN_POPULARITY
from core.studio_groups import studio_root, studio_companies, studio_display_name, studio_members
from core.contributor_evidence import cached_evidence, evidence_key, local_evidence, work_summary
from models import GlobalSettings

MAX_CANDIDATES = 8


async def verified_studios(db, viewer, rows, api_key, *, policy=None):
    if not rows:
        return [], False
    if policy is None:
        filters = await result_filters(db, viewer)
        filters = {**filters, 'min_popularity': DEFAULT_MIN_POPULARITY}
        settings = await db.get(GlobalSettings, 1)
        show_anime = settings is None or settings.show_anime
    else:
        filters, show_anime = policy['studio_filters'], policy['show_anime']
    # Prefer known contributors, then provider-branded matches; retain provider
    # order among equal candidates rather than sorting unverified names A-Z.
    rows = sorted(rows, key=lambda row: (row.get('_match', 2), -row.get('_works', 0), not bool(row.get('image'))))
    groups = {}
    for row in rows:
        native = row.get('_native')
        root = studio_root(native) if native else row['key']
        if root not in groups:
            groups[root] = {**row, '_local_keys': []}
        # Presentation may use the reviewed group's TMDB URL. Keep its actual
        # catalogue members separate for the filtered local-work existence read.
        if (not app_settings.local_contributor_search_enabled and row['key'].startswith('catalogue:')
                and row['key'] not in groups[root]['_local_keys']):
            groups[root]['_local_keys'].append(row['key'])
        if row.get('_local'):
            old = groups[root].get('_local') or {}
            groups[root]['_local'] = {'works': max(old.get('works', 0), row['_local']['works']),
                'latest':max(old.get('latest', ''), row['_local']['latest'])}
        if native and native != root:
            groups[root].update(key=f'tmdb:{root}', url=f'/studio/tmdb:{root}')
        if native:
            groups[root].update(name=studio_display_name(native, groups[root]['name']), _native=root)
        if native == root:
            groups[root].update(key=row['key'], url=row['url'], image=row.get('image'))
    for row in groups.values():
        native = row.get('_native')
        if native and studio_companies(native) != native:
            row.update(key=f'tmdb:{native}', url=f'/studio/tmdb:{native}')
    candidates = list(groups.values())[:MAX_CANDIDATES]
    jobs = {}
    for row in candidates:
        if row.get('_native'):
            key, config = evidence_key('studio', row['_native'], filters, show_anime)
            jobs[key] = config
    local,values={},{}
    async def established(evidence):
        nonlocal local
        unresolved=[]
        for row in candidates:
            key=evidence_key('studio',row['_native'],filters,show_anime)[0] if row.get('_native') else None
            payload=evidence.get(key) or {}
            value=work_summary(evidence.get(key),'studio',filters,show_anime)
            if key:values[key]=value
            if not (payload.get('_fresh') and (payload.get('complete') or value and value['works'])):
                unresolved.append(row)
        local_rows=[{'key':key} for row in unresolved for key in row['_local_keys']]
        member_limit=MAX_CANDIDATES*max((len(studio_members(row['_native']))
            if row.get('_native') else 1 for row in unresolved),default=1)
        local=await local_evidence(db,local_rows,'studio',filters,show_anime,limit=member_limit) if local_rows else {}
        settled=set()
        for row in candidates:
            if not row.get('_native'):continue
            key=evidence_key('studio',row['_native'],filters,show_anime)[0]
            value=values[key]
            if any(key in local for key in row['_local_keys']) or value and value['works']:settled.add(key)
        return settled
    evidence, pending = await cached_evidence(db, jobs, viewer.id if viewer else None, enqueue=bool(api_key),
        summaries={key: (('studio', filters, show_anime),) for key in jobs},established=established)
    output = []
    for row in candidates:
        row['_local'] = next((local[key] for key in row['_local_keys'] if key in local), None)
        key = evidence_key('studio', row['_native'], filters, show_anime)[0] if row.get('_native') else None
        value = values[key] if key in values else work_summary(evidence.get(key), 'studio', filters, show_anime)
        # Actual eligible local works remain useful even before remote verification.
        if row.get('_local'):
            value = {'works':max(row['_local']['works'], (value or {}).get('works', 0)),
                'latest':max(row['_local']['latest'], (value or {}).get('latest', '')),
                'popularity': (value or {}).get('popularity', 0)}
        if value and value['works']:
            output.append({**row, '_works':value['works'], '_latest':value['latest'], '_popularity':value.get('popularity', 0)})
    return output, pending and bool(api_key)
