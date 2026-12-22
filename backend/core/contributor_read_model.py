"""Shared contributor inputs with no account settings or editor state."""

import logging

from sqlalchemy import BigInteger, String, and_, case, column, func, literal, or_, select, table, true, tuple_
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by, insert
from sqlalchemy.exc import SQLAlchemyError

log = logging.getLogger(__name__)

from core import contributor_evidence as evidence
from core import read_models
from core.credit_roles import work_credit
from core.statistics_staff import role_label
from core.studio_groups import studio_companies, studio_entity_ids
from models.catalogue import CatalogueCredit, CatalogueEntity, ContributorEvidence

SCREEN_POLICY_FIELDS = ('adult', 'genre_ids', 'genres', 'origin_country', 'original_language', 'production_countries', 'runtime')
_WORK_FIELDS = (*SCREEN_POLICY_FIELDS, 'backdrop_path', 'first_air_date', 'release_date')
_REVISIONS = table('read_model_source_revisions', column('scope', String),
                   column('source_id', BigInteger), column('revision', BigInteger))
_WORK_KINDS = read_models.Source('screen_contributor_work_kinds', 0)


def enabled():
    return True


async def studio_inputs(db, entity_id, native, viewer, *, refresh):
    """Co-load prepared public company details and canonical credit facts."""
    contributor_ids = studio_entity_ids(native, entity_id)
    if not enabled():
        return await local_credit_facts(db, contributor_ids, studio=True), None, False

    studio_identity = f'{entity_id or 0}:{studio_companies(native) or 0}'
    key = read_models.DocumentKey('screen_studio', studio_identity, 'credits', 1)
    identity = select(literal(studio_identity).label('value')).subquery('studio_identity')
    document = read_models.current_variants_lateral(
        key.namespace, 'studio_identity.value', key.schema_version, (key.variant,))
    # A newly bound company can already have credits without touching any
    # contributor revision the old document knew about. Check the current IDs.
    members = contributor_ids.subquery()
    membership = select(func.coalesce(func.jsonb_agg(aggregate_order_by(members.c.id, members.c.id), type_=JSONB),
        func.jsonb_build_array()).label('ids')).subquery()
    statement = select(document.c.payload['works'], membership.c.ids).select_from(
        identity.join(membership, true()).outerjoin(document, document.c.payload['contributor_ids'] == membership.c.ids))
    if native:
        profile_key, _ = evidence.company_profile_key(native)
        company = ContributorEvidence
        statement = statement.add_columns(company.payload['company_profile'], company.expires_at,
            company.next_attempt_at, company.attempts, company.requested_by).outerjoin(company, and_(
                company.kind == profile_key[0], company.native_id == profile_key[1], company.variant == profile_key[2]))
    saved, member_ids, *profile_row = (await db.execute(statement)).one()
    if saved is None and member_ids:
        publish = await db.scalar(select(func.pg_try_advisory_xact_lock(
            func.hashtextextended(studio_identity, 724165))))
        revisions = await read_models.observe_sources(db, (
            _WORK_KINDS, *(read_models.Source('screen_contributor', member) for member in member_ids),
        )) if publish else None
        saved = await credit_facts(db, member_ids, studio=True, key=key if publish else None, revisions=revisions)
    profile, pending = (await company_profile(db, native, viewer, profile_row, refresh=refresh)
                        if profile_row else (None, False))
    return saved or [], profile, pending


def person_member_ids(person_id):
    return select(CatalogueEntity.id).where(or_(CatalogueEntity.id == person_id,
        CatalogueEntity.canonical_person_id == person_id,
        CatalogueEntity.canonical_company_id == person_id)).correlate(None)


async def local_credit_facts(db, contributor_ids, *, studio=False, person_id=None, document_checked=False):
    """Prepare canonical person credits. Legacy and viewer-specific links remain live."""
    key, revisions = None, None
    if person_id is not None and enabled():
        key = read_models.DocumentKey('screen_contributor', str(person_id), 'credits', 1)
        if not document_checked:
            document = await read_models.read_document(db, key, allow_stale=False)
            if document is not None:
                return document.payload['works']
        # Concurrent first visits can render their local facts while one of
        # them publishes. Keep the publication lock out of upstream requests.
        if not await db.scalar(select(func.pg_try_advisory_xact_lock(724165, person_id))):
            key = None
    if key:
        revisions = await read_models.observe_sources(db, (
            read_models.Source('screen_contributor', person_id), read_models.Source('entity', person_id),
            _WORK_KINDS,
        ))
        # A concurrent credit writer versions its direct contributor ID even
        # when it starts before an alias move commits.
        contributor_ids = list(await db.scalars(contributor_ids))
        aliases = [read_models.Source('screen_contributor', identifier)
                   for identifier in contributor_ids if identifier != person_id]
        if aliases:
            revisions.update(await read_models.observe_sources(db, aliases))
    return await credit_facts(db, contributor_ids, studio=studio, key=key, revisions=revisions)


async def credit_facts(db, contributor_ids, *, studio, key, revisions):
    from core.contributor_details import is_actor

    work = CatalogueEntity
    credit = CatalogueCredit

    statement = select(credit.role, credit.role_label, credit.character_label,
        work.id, work.name, work.kind, work.image_url, work.attributes).join(
        work, work.id == credit.work_id).where(credit.contributor_id.in_(contributor_ids),
        credit.attributes['source_active'].astext.is_distinct_from('false'),
        work.kind.in_(('movie', 'series'))).order_by(work.id, credit.id)
    if studio:
        statement = statement.where(credit.role == 'producer')
    if key:
        statement = statement.add_columns(_REVISIONS.c.revision.label('work_revision')).outerjoin(
            _REVISIONS, (_REVISIONS.c.scope == 'entity') & (_REVISIONS.c.source_id == work.id))

    # One fact per work and role group keeps the document proportional to the
    # career instead of repeating work metadata for every credited character.
    facts = {}
    for row in await db.execute(statement):
        job = role_label(row)
        acting = is_actor(row)
        if not studio and not work_credit(job, row.character_label if acting else None):
            continue
        label = 'actor' if acting else 'staff'
        identity = (row.id, label)
        fact = facts.get(identity)
        if fact is None:
            attributes = row.attributes or {}
            fact = facts[identity] = dict(id=row.id, name=row.name, kind=row.kind, image=row.image_url,
                attributes={field: attributes[field] for field in _WORK_FIELDS if field in attributes},
                role=label, roles=[], characters=[])
        if job not in fact['roles']:
            fact['roles'].append(job)
        if acting and row.character_label and row.character_label not in fact['characters']:
            fact['characters'].append(row.character_label)
        if key:
            revisions[read_models.Source('entity', row.id)] = read_models.SourceRevision(row.work_revision or 0)
    works = list(facts.values())
    if key:
        payload = {'works': works}
        if studio:
            payload['contributor_ids'] = contributor_ids
        try:
            await read_models.publish(db, key, revisions, payload)
            await db.commit()
        except SQLAlchemyError:
            log.warning('Failed to publish contributor credit facts', exc_info=True)
            await db.rollback()
    return works


async def person_inputs(db, entity_id, native, kind, viewer, *, refresh):
    """Read the selected public Screen sections and current canonical inputs together."""
    key, _ = evidence.evidence_key('person', native, {}, True)
    table = ContributorEvidence
    fields = {'actor': ('cast',), 'staff': ('crew',), 'person': ('cast', 'crew')}[kind]
    roles = ('actor', 'staff') if kind == 'person' else (kind,)
    prepared = table.payload['screen_works']
    has_prepared = prepared.astext.is_not(None)
    identity = select(literal(str(entity_id or 0)).label('value')).subquery('person_identity')
    document = read_models.current_variants_lateral(
        'screen_contributor', 'person_identity.value', 1, ('credits',))
    statement = select(document.c.payload['works'].label('canonical'), table.payload['person_profile'].label('profile'),
        table.expires_at, table.next_attempt_at, table.attempts, table.requested_by,
        *(prepared[role].label(role) for role in roles),
        *(case((~has_prepared, table.payload[field]), else_=None).label(field) for field in fields)).select_from(
        identity.outerjoin(document, true()).outerjoin(table, tuple_(table.kind, table.native_id, table.variant) == key))
    row = (await db.execute(statement)).mappings().one()
    canonical = row['canonical']
    if entity_id is not None and canonical is None:
        canonical = await local_credit_facts(db, person_member_ids(entity_id), person_id=entity_id, document_checked=True)
    stamp = evidence.now()
    if not row['profile'] or row['profile'].get('id') != native:
        owner = viewer.id if viewer else None
        pending = bool(row.requested_by == owner and row.attempts
                       and (row.next_attempt_at or row.expires_at and row.expires_at > stamp))
        return canonical or [], None, pending
    if refresh and row.next_attempt_at is None and (row.expires_at is None or row.expires_at <= stamp):
        from core.contributor_availability import movie_domains

        await movie_domains(db, viewer, 'person', native, ())
        await db.commit()
    profile = dict(row['profile'])
    if all(row[role] is not None for role in roles):
        profile['screen_works'] = {role: row[role] for role in roles}
    else:
        profile['combined_credits'] = {field: row[field] for field in fields}
    return canonical or [], profile, False


async def company_profile(db, native, viewer, row, *, refresh):
    profile, expires_at, next_attempt, attempts, requested_by = row
    current = evidence.now()
    if not profile:
        owner = viewer.id if viewer else None
        return None, bool(requested_by == owner and attempts and (next_attempt or expires_at and expires_at > current))
    if refresh and next_attempt is None and (expires_at is None or expires_at <= current):
        key, config = evidence.company_profile_key(native)
        await evidence.cached_evidence(db, {key: config}, viewer.id if viewer else None)
    return profile, False


async def queue_profile(db, native, viewer, *, studio=False):
    key, config = (evidence.company_profile_key(native) if studio else evidence.evidence_key('person', native, {}, True))
    await evidence.cached_evidence(db, {key: config}, viewer.id if viewer else None, recent_failure=True)


async def remember_company_profile(db, native, profile):
    try:
        payload = evidence.company_evidence(profile, native)
    except ValueError:
        return
    key, config = evidence.company_profile_key(native)
    await remember_profile(db, key, config, payload, 'company_profile')


async def remember_person_profile(db, native, profile):
    """Publish the first complete result without interrupting a verification lease."""
    try:
        payload = await evidence.person_evidence(profile, native)
    except ValueError:
        return
    if 'person_profile' not in payload:
        return
    key, config = evidence.evidence_key('person', native, {}, True)
    await remember_profile(db, key, config, payload, 'person_profile')


async def remember_profile(db, key, config, payload, field):
    table = ContributorEvidence
    stamp = evidence.now()
    values = dict(payload=payload, expires_at=evidence.evidence_expiry(payload), attempts=0,
                  next_attempt_at=None, lease_token=None, lease_until=None)
    await db.execute(insert(table).values(kind=key[0], native_id=key[1], variant=key[2], config=config,
        **values).on_conflict_do_update(index_elements=['kind', 'native_id', 'variant'], set_=values,
        where=table.payload[field].astext.is_(None)
        & or_(table.lease_until.is_(None), table.lease_until <= stamp)))
    await db.commit()
