"""Small, source-verified domain availability; a missing mapping is not empty."""
import hashlib
import json

from sqlalchemy import Boolean, Integer, column, func, or_, select, table
from sqlalchemy.dialects.postgresql import insert

from core import contributor_evidence as evidence
from core.contributor_details import resolve_contributor, positive_id
from core.credit_roles import work_credit
from core.game_access import allowed, require
from core.game_contributor_works import game_credits
from core.statistics_staff import ACTING
from core.studio_groups import studio_companies, studio_root, studio_members, studio_entity_ids
from models import Media
from models.catalogue import ContributorSearch, ContributorEvidence, CatalogueEntity, CatalogueCredit, CatalogueIdentity, MetadataSnapshot
from models.title_credits import TitleCredits

TAB_SNAPSHOT='person_tab_availability'
STUDIO_TAB_SNAPSHOT='studio_tab_availability'
PERSON_ROLES=('actor','staff')
DOMAINS=('movie','series','game')


TAB_INDEX = table('contributor_tab_index', column('entity_id', Integer),
    *(column(field, Boolean) for field in ('movie', 'series', 'staff_movie', 'staff_series')))

TAB_FACTS = table('contributor_tab_facts', *(column(field.name, field.type) for field in TAB_INDEX.c))


async def person_screen_flags(db, entity_id, *, check_index=True):
    """Use the same role policy for indexed roots and pre-backfill misses."""
    for source in ((TAB_INDEX, TAB_FACTS) if check_index else (TAB_FACTS,)):
        flags = (await db.execute(select(source).where(source.c.entity_id == entity_id))).one_or_none()
        if flags is not None:
            return {'actor': dict(movie=flags.movie, series=flags.series),
                    'staff': dict(movie=flags.staff_movie, series=flags.staff_series)}
    return {mode: dict(movie=False, series=False) for mode in PERSON_ROLES}


async def indexed_tabs(db, entity_id, kind, native, key, include_games):
    """Games-first and compatibility paths need no Screen document or full credit reads."""
    studio = kind == 'studio'
    schema = STUDIO_TAB_SNAPSHOT if studio else TAB_SNAPSHOT
    snapshot_key = studio_tab_key(key) if studio else str(entity_id)
    keys = [f'{role}.{domain}' for role in (('studio',) if studio else PERSON_ROLES)
            for domain in (DOMAINS if include_games else DOMAINS[:2])]
    fields = [value for key in keys for value in (key,MetadataSnapshot.payload[key])]
    saved = select(func.jsonb_build_object(*fields)).where(MetadataSnapshot.provider=='anylist',
        MetadataSnapshot.kind==schema, MetadataSnapshot.external_id==snapshot_key).scalar_subquery()
    summary = ContributorSearch
    index = TAB_INDEX.c
    ids = studio_entity_ids(native, entity_id) if studio else [entity_id]
    fields = [func.bool_or(field) for field in (index.movie,index.series,index.staff_movie,index.staff_series)]
    if include_games:
        fields.extend(func.max(field) for field in (summary.game_actor_count,summary.game_staff_count,summary.game_work_count))
    provider = None
    if native:
        job,_ = movie_job(kind,native)
        provider = select(ContributorEvidence.payload['domain_availability']).where(
            ContributorEvidence.kind==job[0], ContributorEvidence.native_id==job[1], ContributorEvidence.variant==job[2],
            ContributorEvidence.expires_at>evidence.now(), ContributorEvidence.attempts==0,
            ContributorEvidence.next_attempt_at.is_(None), or_(ContributorEvidence.lease_until.is_(None),
                ContributorEvidence.lease_until<=evidence.now())).scalar_subquery()
    saved, upstream, movie, series, staff_movie, staff_series, *counts = (await db.execute(
        select(saved, provider, *fields).select_from(summary).outerjoin(TAB_INDEX,index.entity_id==summary.entity_id)
        .where(summary.entity_id.in_(ids)))).one()
    local = {'studio' if studio else 'actor': dict(movie=movie,series=series)}
    if not studio:
        local['staff'] = dict(movie=staff_movie,series=staff_series)
    games = {role for role,count in zip(('actor','staff','studio'),counts) if count and (role=='studio')==studio}
    return saved or {}, local if movie is not None else None, upstream or {}, games


def screen_flags(views):
    return {role:{media:any(row['type']==media for row in view['works']) for media in ('movie','series')}
            for role,view in views.items()}


async def saved_tabs(db,kind,key,roles,*,include_games):
    domains=DOMAINS if include_games else ('movie','series')
    fields=[MetadataSnapshot.payload[f'{role}.{domain}'].astext.label(f'{role}.{domain}')
        for role in roles for domain in domains]
    values=(await db.execute(select(*fields).where(
        MetadataSnapshot.provider=='anylist',MetadataSnapshot.kind==kind,
        MetadataSnapshot.external_id==key))).mappings().one_or_none()
    return tab_states(values, roles, include_games=include_games)


def tab_states(values, roles, *, include_games):
    if not values:return None
    states={role:{domain:(values.get(f'{role}.{domain}') or 'unknown') if domain!='game' or include_games else 'unknown'
        for domain in DOMAINS} for role in roles}
    return states if any(value!='unknown' for domains in states.values() for value in domains.values()) else None


async def saved_person_tabs(db,entity_id,*,include_games):
    return await saved_tabs(db,TAB_SNAPSHOT,str(entity_id),PERSON_ROLES,include_games=include_games)


def studio_tab_key(key):
    return f"tmdb:{studio_root(int(key.split(':')[1]))}" if key.startswith('tmdb:') else key


async def saved_studio_tabs(db,key,*,include_games):
    states=await saved_tabs(db,STUDIO_TAB_SNAPSHOT,studio_tab_key(key),('studio',),include_games=include_games)
    return states['studio'] if states else None


async def unlinked_screen_domains(db,entity_id,kind):
    """Without a TMDB link, only catalogue credits can supply screen works."""
    modes=('studio',) if kind=='studio' else PERSON_ROLES
    aliases=studio_entity_ids(None,entity_id) if kind=='studio' else select(CatalogueEntity.id).where(
        or_(CatalogueEntity.id==entity_id,CatalogueEntity.canonical_person_id==entity_id)).correlate(None)
    credit=CatalogueCredit
    label=func.coalesce(func.nullif(credit.role_label,''),func.replace(credit.role,'_',' '))
    acting=or_(credit.role=='actor',func.lower(label).in_(ACTING))
    rules={'studio':credit.role=='producer','actor':acting,'staff':~acting}
    works=select(credit.id).join(CatalogueEntity,CatalogueEntity.id==credit.work_id).where(
        credit.contributor_id.in_(aliases),
        credit.attributes['source_active'].astext.is_distinct_from('false'),
        CatalogueEntity.attributes['adult'].astext.is_distinct_from('true'))
    domains=('movie','series')
    columns=[works.where(CatalogueEntity.kind==media,rules[mode]).exists().label(f'{mode}.{media}')
        for mode in modes for media in domains]
    found=(await db.execute(select(*columns))).mappings().one()
    return {mode:{media:'available' if found[f'{mode}.{media}'] else 'unavailable'
        for media in domains} for mode in modes}


async def has_game_source(db,kind,entity,identities):
    namespace='igdb.company' if kind=='studio' else 'imdb.person'
    if any(identity.namespace==namespace for identity in identities):return True
    if kind!='studio' or not entity:return False
    # A canonical company can serve Games through an IGDB-linked alias.
    return bool(await db.scalar(select(select(CatalogueIdentity.entity_id).join(
        CatalogueEntity,CatalogueEntity.id==CatalogueIdentity.entity_id).where(
        CatalogueIdentity.namespace==namespace,CatalogueEntity.canonical_company_id==entity.id).exists())))


async def stored_game_modes(db,entity_id,modes):
    return {mode for mode in modes if await db.scalar(select(select(game_credits(entity_id,mode).c.id).exists()))}


def positive_hints(states):
    return {mode: {media: 'available' if state == 'available' else 'unknown'
                   for media, state in domains.items()} for mode, domains in states.items()}


def prepared_screen_tabs(career):
    if not career or not career.get('local_tabs'):
        return None
    upstream = career['provider_tabs'] or {}
    return {mode:{media:'available' if present else upstream.get(mode,{}).get(media,'unknown')
                  for media,present in domains.items()} for mode,domains in career['local_tabs'].items()}


async def contributor_tab_snapshot(db,kind,key,entity,native,identities,*,include_games,game_roles=(),prepared_tabs=None,
                                   prepared_screen=None,screen_current=False,game_evidence=None,first_screen=None,
                                   game_counts_indexed=False):
    modes=('studio',) if kind=='studio' else PERSON_ROLES
    indexed_ready = False
    if entity and prepared_tabs is None:
        prepared_tabs,local,upstream,indexed_games = await indexed_tabs(db,entity.id,kind,native,key,include_games)
        game_roles = set(game_roles) | indexed_games
        indexed_ready = local is not None
        local = first_screen or local
        if local is None and kind == 'person':
            # Pre-index roots may still have active catalogue credits.
            local = await person_screen_flags(db, entity.id, check_index=False)
        if local is not None:
            prepared_screen = prepared_screen_tabs(dict(local_tabs=local,provider_tabs=upstream))
            screen_current = True
    if prepared_tabs is not None:
        states=tab_states(prepared_tabs,modes,include_games=include_games) or {}
    elif kind=='studio':
        saved=await saved_studio_tabs(db,key,include_games=include_games)
        states={'studio':saved} if saved else {}
    else:
        states=(await saved_person_tabs(db,entity.id,include_games=include_games) or {}) if entity else {}
    if kind == 'person':
        # Old snapshots used local misses as negatives. Only current source
        # coverage below may disable a domain.
        states = positive_hints(states)
    if entity and not native:
        if prepared_screen is None:
            prepared_screen=await unlinked_screen_domains(db,entity.id,kind)
        else:
            prepared_screen={mode:{media:'available' if state=='available' else 'unavailable'
                for media,state in domains.items()} for mode,domains in prepared_screen.items()}
        if kind == 'person' and any(i.namespace == 'imdb.person' for i in identities):
            # The identity worker may still discover a Screen binding.
            prepared_screen = positive_hints(prepared_screen)
        screen_current=True
    if prepared_screen is not None:
        states={mode:{**{media:'available' if state=='unknown' and states.get(mode,{}).get(media)=='available' else state
                         for media,state in domains.items()},'game':states.get(mode,{}).get('game','unknown')}
                for mode,domains in prepared_screen.items()}
    games_current=not include_games
    if include_games:
        game_evidence=game_evidence or {}
        linked=game_evidence.get('linked')
        if linked is None:
            linked=await has_game_source(db,kind,entity,identities)
        if not linked and entity and 'studio' not in game_evidence and not indexed_ready and not game_counts_indexed:
            game_roles=set(game_roles)|await stored_game_modes(db,entity.id,[mode for mode in modes if mode not in game_roles])
        confirmed={}
        for mode in modes:
            role=(game_evidence.get('roles') or {}).get(mode,{})
            observed=game_evidence.get(mode)
            if mode in game_roles or observed=='available':confirmed[mode]='available'
            elif not linked:confirmed[mode]='unavailable'
            elif observed=='empty' or role.get('source')==0 and role.get('unmapped')==0:confirmed[mode]='empty'
        if confirmed:
            if not states:states={mode:dict.fromkeys(DOMAINS,'unknown') for mode in modes}
            for mode,state in confirmed.items():states[mode]['game']=state
        game_source_current=game_evidence.get('ready') if kind=='studio' else game_evidence.get('roles') is not None
        if game_evidence.get('retry_after'):
            # Mirror the availability endpoint during a failed source's cooldown.
            # Do not record an empty career or override a known positive.
            for mode in modes:
                if mode not in confirmed and states.get(mode,{}).get('game')!='available':
                    states.setdefault(mode,dict.fromkeys(DOMAINS,'unknown'))['game']='unavailable'
        games_current=len(confirmed)==len(modes) and (not linked or game_source_current
            or all(mode in game_roles for mode in modes))
    if not states:return {}
    result={'tab_domains':states['studio']} if kind=='studio' else {'tab_roles':states}
    if screen_current and prepared_screen and all(
            state!='unknown' for domains in prepared_screen.values() for state in domains.values()):
        if games_current:
            result['tab_availability_current']=True
        elif game_evidence.get('retry_after') and all(mode in confirmed or states[mode]['game']=='unavailable' for mode in modes):
            result['tab_availability_retry_after']=game_evidence['retry_after']
    return result


async def save_tabs(db,kind,key,entity_id,states,*,include_games):
    observed={(role,domain):value for role,domains in states.items() for domain,value in domains.items()
        if value!='unknown'}
    if not observed:return
    previous=await saved_tabs(db,kind,key,states,include_games=include_games) or {}
    changed={f'{role}.{domain}':value for (role,domain),value in observed.items()
        if previous.get(role,{}).get(domain)!=value}
    if not changed:return
    write=insert(MetadataSnapshot).values(provider='anylist',kind=kind,
        external_id=key,entity_id=entity_id,payload=changed,fetched_at=evidence.now())
    await db.execute(write.on_conflict_do_update(constraint='uq_catalogue_snapshot',set_={
        'payload':MetadataSnapshot.payload.op('||')(write.excluded.payload),
        'fetched_at':write.excluded.fetched_at}))


def person_domains(credits):
    """Compute once in the worker, independent of personal list/curation filters."""
    result={}
    for kind,field in (('actor','cast'),('staff','crew')):
        works={'movie':set(),'series':set()};uncertain=False
        rows=credits.get(field)
        if not isinstance(rows,list):
            result[kind]={'movie':'unknown','series':'unknown'};continue
        for row in rows:
            if not isinstance(row,dict):uncertain=True;continue
            media={'movie':'movie','tv':'series'}.get(row.get('media_type'))
            if not media or not positive_id(row.get('id')) or not (row.get('title') or row.get('name')):
                uncertain=True;continue
            role='Actor' if kind=='actor' else row.get('job')
            if kind=='staff' and (not isinstance(role,str) or not role.strip()):uncertain=True;continue
            if row.get('adult') or not work_credit(role,row.get('character')):continue
            if kind=='staff' and role.casefold() in ACTING:continue
            works[media].add(row['id'])
        result[kind]={media:'available' if ids else 'unknown' if uncertain else 'empty' for media,ids in works.items()}
    return result


def movie_job(kind,native):
    if kind!='studio':return evidence.evidence_key('person',native,{},True)
    config={'version':1,'scope':'domain_availability','companies':studio_companies(native)}
    variant=hashlib.sha256(json.dumps(config,sort_keys=True).encode()).hexdigest()
    return ('studio',studio_root(native),variant),config


async def movie_domains(db,viewer,kind,native,kinds):
    unknown={'movie':'unknown','series':'unknown'}
    if not native:return {mode:unknown.copy() for mode in kinds},False,3
    key,config=movie_job(kind,native);table=ContributorEvidence;stamp=evidence.now()
    statement=select(table.payload['domain_availability'].label('domains'),table.expires_at,
        table.next_attempt_at,table.lease_until,table.attempts).where(
        table.kind==key[0],table.native_id==key[1],table.variant==key[2])
    row=(await db.execute(statement)).one_or_none()
    fresh=bool(row and row.expires_at and row.expires_at>stamp and not row.attempts
        and not row.next_attempt_at and not (row.lease_until and row.lease_until>stamp))
    summaries=(row.domains or {}) if row else {}
    states={mode:{**unknown,**{
        media:value if value in ('available','empty') and (fresh or value=='available') else 'unknown'
        for media,value in summaries.get(mode,{}).items() if media in unknown
    }} for mode in kinds}
    pending=bool(row and (row.next_attempt_at or row.lease_until and row.lease_until>stamp))
    missing=[mode for mode in kinds if mode not in summaries]
    due=not row or not pending and (not row.expires_at or row.expires_at<=stamp or missing and not row.attempts)
    delay=max(3,int((row.next_attempt_at-stamp).total_seconds())+1) if row and row.next_attempt_at else 3
    if due:pending=True
    if due and await db.scalar(select(func.pg_try_advisory_xact_lock(724052))):
        count=await db.scalar(select(func.count()).select_from(table).where(table.next_attempt_at.is_not(None)))
        if count<evidence.MAX_PENDING:
            viewer_id=viewer.id if viewer else None
            write=insert(table).values(kind=key[0],native_id=key[1],variant=key[2],config=config,
                requested_by=viewer_id,next_attempt_at=stamp)
            await db.execute(write.on_conflict_do_update(index_elements=['kind','native_id','variant'],
                set_={'next_attempt_at':stamp,'requested_by':viewer_id},where=table.next_attempt_at.is_(None)
                & or_(table.lease_until.is_(None),table.lease_until<=stamp)
                & or_(table.expires_at.is_(None),table.expires_at<=stamp,
                    *(table.payload['domain_availability'][mode].astext.is_(None) & (table.attempts==0) for mode in missing))))
            from core import worker_signals
            await worker_signals.notify(db, 'contributor_evidence')
            pending=True;evidence._wake.set()
    return states,pending,min(60,delay)


async def preserve_local_movies(db,states,entity,native,kind):
    """A source's negative must not hide other stored provider participation."""
    columns=[]
    for media,state in states.items():
        if state!='empty':continue
        terms=[]
        if entity:
            aliases=studio_entity_ids(native,entity.id) if kind=='studio' else select(CatalogueEntity.id).where(or_(CatalogueEntity.id==entity.id,
                CatalogueEntity.canonical_person_id==entity.id,CatalogueEntity.canonical_company_id==entity.id)).correlate(None)
            terms.append(select(CatalogueCredit.id).join(CatalogueEntity,CatalogueEntity.id==CatalogueCredit.work_id).where(
                CatalogueCredit.contributor_id.in_(aliases),CatalogueEntity.kind==media,
                CatalogueCredit.role=='producer' if kind=='studio' else CatalogueCredit.role.in_(('actor','voice_actor','narrator'))
                if kind=='actor' else ~CatalogueCredit.role.in_(('actor','voice_actor','narrator')),
                CatalogueCredit.attributes['source_active'].astext.is_distinct_from('false')).exists())
        if native:
            natives=studio_members(native) if kind=='studio' else (native,)
            fields=('studios',) if kind=='studio' else ('cast',) if kind=='actor' else ('directors','writers')
            terms.append(select(TitleCredits.id).where(TitleCredits.media_type==media,
                or_(*(getattr(TitleCredits,field).contains([{'id':member}]) for member in natives for field in fields))).exists())
            if kind!='actor':
                field='production_companies' if kind=='studio' else 'created_by'
                terms.append(select(Media.id).where(Media.media_type==media,
                    or_(*(Media.tmdb_data[field].contains([{'id':member}]) for member in natives))).exists())
        if terms:columns.append(or_(*terms).label(media))
    if columns:
        found=(await db.execute(select(*columns))).mappings().one()
        states={**states,**{media:'available' for media,present in found.items() if present}}
    return states


async def availability(db,viewer,*,kind,key):
    if kind in ('actor','staff'):require(viewer)
    resolved=await resolve_contributor(db,kind,key,include_identities=True)
    if resolved is None:return None
    entity,native,identities=resolved
    kinds=PERSON_ROLES if kind=='person' else (kind,)
    states,pending,retry=await movie_domains(db,viewer,kind,native,kinds)
    local_screen = {}
    if entity and kind == 'person':
        # The same tiny, alias-aware projection used by Games SSR. Provider
        # misses and partial replies must never hide an active local credit.
        local = await person_screen_flags(db, entity.id)
        resolving = any(i.namespace == 'imdb.person' for i in identities)
        for mode, domains in local.items():
            for domain, present in domains.items():
                if present:
                    states[mode][domain] = 'available'
                elif not native and not resolving:
                    states[mode][domain] = 'unavailable'
    elif entity and not native and kind == 'studio':
        local_screen = await unlinked_screen_domains(db, entity.id, kind)
    for mode in kinds:
        if mode in local_screen:states[mode]=local_screen[mode]
        else:
            # Person catalogue credits were checked above. Only legacy
            # title fields remain to be checked against a provider negative.
            states[mode] = await preserve_local_movies(db, states[mode], None if kind == 'person' else entity, native, mode)
        states[mode]['game']='unknown'
    delays=[retry] if pending else []
    game_pending=False;source=None
    include_games=allowed(viewer)
    unified=kind in ('person','studio')
    game_linked=await has_game_source(db,kind,entity,identities) if include_games and unified else True
    if entity and include_games:
        for mode in await stored_game_modes(db,entity.id,kinds):
            states[mode]['game']='available'
        if kind=='studio' and game_linked:
            from core.game_company_works import status
            source=await status(db,entity.id,enqueue=True)
            game_pending=bool(source and source['pending'])
            if states[kind]['game']=='unknown' and source and source['complete'] and source['coverage']=='complete':
                states[kind]['game']='empty'
        elif kind!='studio' and game_linked:
            from core.game_imdb_person import request,view,queue_projection
            admitted=await request(db,entity.id)
            if admitted:
                source=await view(db,admitted['id'],state=admitted,include_profile=False,check_mapping=True)
                game_pending=source['pending'] or source.get('identity_pending',False);coverage=source['mapping'];roles=coverage.get('role_coverage')
                if kind=='person' and not (source['complete'] and coverage.get('source_complete')) and any(
                        states[mode]['game']=='unknown' for mode in kinds):
                    # The live worker can be pending or in backoff. The local
                    # snapshot supplies positives independently of that state.
                    from core.game_imdb_snapshot import person_game_roles
                    for mode in await person_game_roles(db,admitted['id']):
                        states[mode]['game']='available'
                if kind=='person' and not native and not coverage.get('source_complete'):
                    # Movies & Series can resolve independently of an IMDb
                    # outage or a cold Games filmography.
                    from core.game_person_identity import request as request_identity
                    identity=await request_identity(db,admitted['id'],entity.id,None,enqueue=True)
                    if identity and identity['pending']:
                        delays.append(identity['retry_after'])
                if source['complete'] and not game_pending and coverage.get('source_complete'):
                    if roles is None:
                        game_pending=await queue_projection(db,admitted['id']) or game_pending
                    # A positive source connection with no displayed work may
                    # still have unresolved game type/parent metadata. Only an
                    # explicit zero for this role certifies absence here.
                    else:
                        for mode in kinds:
                            role=roles.get(mode)
                            if states[mode]['game']=='unknown' and role and role.get('source')==0 and role.get('unmapped')==0:
                                states[mode]['game']='empty'
                if kind=='person' and source.get('error'):
                    for mode in kinds:
                        if states[mode]['game']=='unknown':
                            # The display projection has no eligible credits,
                            # and the live source cannot confirm the career.
                            states[mode]['game']='unavailable'
    if not game_linked:
        for mode in kinds:
            if states[mode]['game']=='unknown':states[mode]['game']='unavailable'
    if game_pending:delays.append(max(3,min(60,(source or {}).get('retry_after',3))))
    resolved_key=f'catalogue:{entity.id}' if entity else key
    # Unlinked screen capability is evaluated live on SSR and here. Don't keep
    # those local observations once the contributor gets a provider identity.
    saved={mode:{domain:value for domain,value in domains.items()
        if (domain=='game' and (game_linked or value=='available')) or (domain!='game' and native)}
        for mode,domains in states.items()}
    if kind=='person' and entity:
        await save_tabs(db,TAB_SNAPSHOT,str(entity.id),entity.id,saved,include_games=include_games)
    elif kind=='studio':
        await save_tabs(db,STUDIO_TAB_SNAPSHOT,studio_tab_key(resolved_key),entity.id if entity else None,
            saved,include_games=include_games)
    await db.commit()
    return {'key':resolved_key,
        **({'requested_key':key} if kind=='person' and key!=resolved_key else {}),
        **({'roles':states} if kind=='person' else {'domains':states[kind]}),
        'pending':bool(delays),'retry_after':max(3,min(delays,default=3))}
