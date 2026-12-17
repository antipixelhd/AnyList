"""Targeted evidence invalidation without rewriting reviewed or private state."""
import uuid

from sqlalchemy import String, and_, cast, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import array, insert

from core.game_imdb_enrichment import now
from core.game_imdb_snapshot import DATASET
from models.catalogue import CatalogueCredit, CatalogueEntity, CatalogueIdentity, MetadataSnapshot
from models.game_mapping import GameMappingGeneration as Generation, GameMappingReference as Reference


async def revision(db):
    from core.game_imdb_bindings import BINDING_REVISION
    value = {'revision': uuid.uuid4().hex}
    statement = insert(MetadataSnapshot).values(provider='imdb', kind=BINDING_REVISION,
        external_id='current', coverage=value, fetched_at=now())
    await db.execute(statement.on_conflict_do_update(constraint='uq_catalogue_snapshot',
        set_={'coverage': value, 'fetched_at': now()}))


async def quarantine(db, binding, reason):
    if binding.source == 'reviewed':
        return
    binding.evidence = {**(binding.evidence or {}), 'mapping_state': 'quarantined', 'reason': reason}
    await db.execute(update(CatalogueCredit).where(CatalogueCredit.provider.in_(('imdb', DATASET)),
        CatalogueCredit.work_id == binding.entity_id).values(
            attributes=CatalogueCredit.attributes.op('||')({'source_active': False})))
    await revision(db)


async def invalidate(db,keys=(),*,outdated=False,identity_ids=None):
    from core.game_title_match import SUPPORTED_VERSIONS
    if keys:await invalidate_deferred(db,keys)
    await invalidate_parents(db,keys,outdated=outdated)
    if identity_ids is not None:condition=CatalogueIdentity.id.in_(identity_ids)
    elif outdated:
        from core.game_version_scope import legacy_scope_condition
        condition=or_((CatalogueIdentity.source=='matched') & (
            func.coalesce(CatalogueIdentity.evidence['matcher_version'].as_integer(),0).not_in(SUPPORTED_VERSIONS)),
            select(CatalogueEntity.id).where(CatalogueEntity.id==CatalogueIdentity.entity_id,
                legacy_scope_condition(CatalogueIdentity,CatalogueEntity)).exists())
    else:condition=CatalogueIdentity.evidence['dependencies'].op('?|')(array(sorted(set(keys))))
    marker=uuid.uuid4().hex
    # A changed dependency can release a settled revalidation cooldown. Do not
    # re-mark an already active retry or wake stale rows on every policy sweep.
    parked=select(MetadataSnapshot.id).where(MetadataSnapshot.provider=='imdb',
        MetadataSnapshot.kind=='game_credit_job',MetadataSnapshot.entity_id==CatalogueIdentity.entity_id,
        MetadataSnapshot.external_id==cast(CatalogueIdentity.entity_id,String),
        MetadataSnapshot.next_attempt_at.is_(None),MetadataSnapshot.coverage['retry_mode'].astext=='on_demand').exists()
    state=func.coalesce(CatalogueIdentity.evidence['mapping_state'].astext,'active')
    work_ids=list(await db.scalars(update(CatalogueIdentity).where(
        CatalogueIdentity.namespace=='imdb.title',CatalogueIdentity.source!='reviewed',condition,
        or_(state.not_in(('quarantined','stale')),
            and_(bool(keys) or identity_ids is not None,state=='stale',parked))).values(
            evidence=CatalogueIdentity.evidence.op('||')({'mapping_state':'stale','evidence_revision':marker}))
        .returning(CatalogueIdentity.entity_id)))
    if not work_ids:return
    statement=insert(MetadataSnapshot).values([{'provider':'imdb','kind':'game_credit_job',
        'external_id':str(work),'entity_id':work,'next_attempt_at':now(),'coverage':{'mapping_revalidation':marker}}
        for work in set(work_ids)])
    # Keep the lease/cursor, but preserve a newer request even if a worker is
    # already fetching credits using the old support revision.
    await db.execute(statement.on_conflict_do_update(constraint='uq_catalogue_snapshot',set_={
        'expires_at':None,'next_attempt_at':now(),
        'coverage':MetadataSnapshot.coverage.op('||')({'mapping_revalidation':marker})}))
    from core import worker_signals
    await worker_signals.notify(db, worker_signals.snapshot_topic('imdb', 'game_credit_job'), pg=True)


async def invalidate_parents(db,keys=(),*,outdated=False,snapshot_ids=None,title_ids=()):
    from core.game_credit_parents import KIND,VERSION
    from core.game_title_match import SUPPORTED_VERSIONS
    if snapshot_ids is not None:condition=MetadataSnapshot.id.in_(snapshot_ids)
    elif outdated:condition=or_(MetadataSnapshot.coverage['policy_version'].as_integer()!=VERSION,
        MetadataSnapshot.payload['evidence']['version'].as_integer().not_in(SUPPORTED_VERSIONS))
    elif keys or title_ids:condition=or_(MetadataSnapshot.payload['dependencies'].op('?|')(array(sorted(set(keys)))),
        MetadataSnapshot.external_id.in_(title_ids))
    else:return
    changed=list(await db.scalars(update(MetadataSnapshot).where(MetadataSnapshot.provider=='imdb',
        MetadataSnapshot.kind==KIND,MetadataSnapshot.coverage['automatic'].astext=='true',
        MetadataSnapshot.coverage['mapping_state'].astext=='active',condition).values(
            coverage=MetadataSnapshot.coverage.op('||')({'mapping_state':'stale'})).returning(MetadataSnapshot.external_id)))
    if changed:
        people=select(CatalogueCredit.attributes['imdb_person_id'].astext).where(CatalogueCredit.provider=='imdb',
            CatalogueCredit.scope=='person',CatalogueCredit.attributes['imdb_title_id'].astext.in_(changed))
        await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider=='imdb',
            MetadataSnapshot.kind=='game_person_discovery',MetadataSnapshot.external_id.in_(people)).values(expires_at=None))
        await revision(db)


async def invalidate_deferred(db,keys):
    """Changed public evidence releases only matching unknown-result cooldowns."""
    if not keys:return
    await db.execute(update(MetadataSnapshot).where(
        MetadataSnapshot.provider=='wikidata',MetadataSnapshot.kind=='game_person_title_map',
        MetadataSnapshot.payload['status'].astext.in_(('unresolved','unmapped','conflict')),
        MetadataSnapshot.expires_at>now(),
        MetadataSnapshot.payload['dependencies'].op('?|')(array(sorted(set(keys))))
    ).values(expires_at=None))


async def changed_generation(db, generation):
    prior = (await db.execute(select(Generation.id, Generation.coverage).where(
        Generation.source == generation.source, Generation.id != generation.id,
        Generation.published_at.is_not(None)).order_by(Generation.published_at.desc()).limit(1))).first()
    previous = prior.id if prior else None
    credits = generation.source == 'imdb' and generation.coverage.get('principal_credits')
    principals = literal(None, type_=String)
    if credits:
        # Legacy imports have no digest. Compare the ordered arrays in SQL on
        # the transition, without transferring them or reprocessing every game.
        principals = (Reference.data['principal_digest'].astext
            if prior and prior.coverage.get('principal_digest') and generation.coverage.get('principal_digest')
            else Reference.data['value']['principals'])

    claims=func.jsonb_build_object(*[part for prop in ('P345','P5794','P9043')
        for part in (prop,Reference.data['value']['claims'][prop])])
    mapping_record = Reference.native.startswith('tt') if generation.source == 'imdb' else True
    new = select(Reference.native,Reference.names,Reference.imdb_ids,claims.label('claims'), Reference.data['fingerprint'].astext.label('fingerprint'),
        principals.label('principals')).where(
        Reference.generation == generation.id, mapping_record).subquery()
    old = select(Reference.native,Reference.names,Reference.imdb_ids, Reference.data['fingerprint'].astext.label('fingerprint'),
        principals.label('principals')).where(
        Reference.generation == previous, mapping_record).subquery()
    # A bounded cache rebuild is complete only for its retrieved scope. Eviction
    # or expiry is unknown evidence, not a provider deleting an identity claim.
    cached_scope=generation.source=='wikidata' and (generation.coverage or {}).get('scope')=='retrieved_game_evidence'
    mapping_changed = new.c.fingerprint.is_distinct_from(old.c.fingerprint)
    credit_changed = literal(False)
    if credits:
        credit_changed = new.c.native.is_not(None) & (old.c.native.is_(None)
            | new.c.principals.is_distinct_from(old.c.principals)
            | literal(not prior or not prior.coverage.get('principal_credits')))
    stream = await db.stream(select(mapping_changed, credit_changed,
        func.coalesce(new.c.native, old.c.native),new.c.names,old.c.names,
        new.c.imdb_ids,old.c.imdb_ids,new.c.claims,old.c.native).select_from(
        new.join(old, new.c.native == old.c.native, full=True)).where(
            or_(mapping_changed, credit_changed),
            new.c.native.is_not(None) if cached_scope else True))
    async for batch in stream.partitions(500):
        titles = [row[2] for row in batch if row[1]]
        if titles:
            from core.game_principal_queue import enqueue
            await enqueue(db, await db.scalars(select(CatalogueIdentity.entity_id).where(
                CatalogueIdentity.namespace == 'imdb.title', CatalogueIdentity.external_id.in_(titles),
                func.coalesce(CatalogueIdentity.evidence['mapping_state'].astext, 'active') == 'active')))
        batch = [row[2:] for row in batch if row[0]]
        if not batch:
            continue
        conditions=[]
        parent_keys=[];parent_titles=[]
        changed_names=set()
        for native,new_names,old_names,new_imdb,old_imdb,new_claims,old_native in batch:
            changed_names.update([*(new_names or []), *(old_names or [])])
            keys=[f'{generation.source}:{native}']
            keys.extend(f'{generation.source}-name:{name}' for name in [*(new_names or []),*(old_names or [])])
            parent_keys.extend(keys)
            if generation.source == 'imdb':
                continue
            affected=CatalogueIdentity.evidence['dependencies'].op('?|')(array(sorted(set(keys))))
            if generation.source=='wikidata':
                imdb_ids=sorted(set([*(new_imdb or []),*(old_imdb or [])]))
                parent_titles.extend(imdb_ids)
                parent_keys.extend(f'wikidata-imdb:{value}' for value in imdb_ids)
                # Include legacy explicit bindings that predate reverse-ID dependencies.
                affected=or_(affected,CatalogueIdentity.external_id.in_(imdb_ids),
                    CatalogueIdentity.evidence['dependencies'].op('?|')(array([f'wikidata-imdb:{value}' for value in imdb_ids])))
                if cached_scope and old_native is None:
                    from core.wikidata_claims import best_claims
                    proof=CatalogueIdentity.evidence['wikidata']
                    unchanged=and_(CatalogueIdentity.source=='wikidata',proof['wikidata_id'].astext==native,
                        *[proof[prop]==best_claims({'claims':{key:value or [] for key,value in new_claims.items()}},prop)
                            for prop in ('P345','P5794','P9043')])
                    # A returning cache row is already known by its own saved
                    # proof. Other items/changed claims still invalidate it.
                    affected=affected & ~func.coalesce(unchanged,False)
            conditions.append(affected)
        if generation.source == 'imdb':
            # All changed title/name dependencies can share one index probe.
            await invalidate(db, keys=parent_keys)
        else:
            await invalidate(db,identity_ids=select(CatalogueIdentity.id).where(or_(*conditions)))
            await invalidate_parents(db,parent_keys,title_ids=parent_titles)
            await invalidate_deferred(db,parent_keys)
        if generation.source == 'imdb' and changed_names:
            await db.execute(update(MetadataSnapshot).where(MetadataSnapshot.provider == 'imdb',
                MetadataSnapshot.kind == 'game_credit_job', MetadataSnapshot.coverage['state'].astext == 'unmapped',
                MetadataSnapshot.next_attempt_at.is_(None), MetadataSnapshot.expires_at > now(),
                MetadataSnapshot.coverage['lookup_names'].op('?|')(array(sorted(changed_names))))
                .values(expires_at=now()))
    # Marked evidence is not available for new verified participation; old public
    # credits are retained until a worker establishes a real contradiction.
