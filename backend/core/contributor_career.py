"""One shared Screen career per contributor, derived from saved public sources."""

import logging
from functools import lru_cache
from types import SimpleNamespace

from sqlalchemy import BigInteger, Boolean, DateTime, String, and_, bindparam, case, cast, false, func, literal, literal_column, or_, select, text, true
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, aggregate_order_by
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import aliased

from core import contributor_evidence as evidence
from core import contributor_read_model as inputs
from core import read_models, screen_membership
from core.catalog_search import category_exclusion, matches_result_filters
from core.result_categories import AWARDS_SHOW, EXCLUDABLE_CATEGORIES, default_excluded_categories
from core.studio_groups import GROUPS, studio_companies, studio_companies_expression, studio_entity_ids, studio_members
from models import GlobalSettings, Media
from models.base import MediaType
from models.catalogue import CatalogueEntity, CatalogueIdentity, CatalogueLegacyLink, ContributorEvidence, ContributorSearch, MetadataSnapshot
from models.profile import UserProfileData
from models.screen_appearances import ScreenActorAppearance
from models.title_credits import TitleCredits

log = logging.getLogger(__name__)
PROFILE_FIELDS = (*evidence.PERSON_PROFILE_FIELDS, 'logo_path', 'description', 'headquarters', 'image_url')
CARD_FIELDS = ('key', 'id', 'tmdb_id', 'type', 'title', 'poster', 'backdrop', 'href', 'release_date', 'year',
               'roles', 'characters', 'appearance', 'has_episode_credits', '_credit_role')
SCREEN_TYPES = (MediaType.movie, MediaType.series)
_TIMELINE = text("""
    SELECT payload->'timeline' FROM read_model_documents
    WHERE (namespace, identity, variant, schema_version) = (:namespace, :identity, :variant, :schema_version)
    FOR UPDATE
""")
_SAVE_TIMELINE = text("""
    UPDATE read_model_documents SET
        payload = jsonb_set(payload, '{timeline}', coalesce(payload->'timeline', '{}'::jsonb) || :pages),
        revision = revision + 1
    WHERE (namespace, identity, variant, schema_version) = (:namespace, :identity, :variant, :schema_version)
      AND payload ? 'career'
      AND NOT coalesce(payload->'timeline', '{}'::jsonb) @> :pages
""").bindparams(bindparam('pages', type_=JSONB))


async def save_studio_pages(factory, key, pages):
    async with factory() as conn, conn.begin():
        existing = await conn.scalar(_TIMELINE, vars(key)) or {}
        latest = {slot: page for slot, page in pages.items() if (
            page['observed'] > existing.get(slot, {}).get('observed', 0)
            or page['observed'] == existing.get(slot, {}).get('observed')
            and page.get('retry_after', 0) > existing[slot].get('retry_after', 0))}
        if latest:
            await conn.execute(_SAVE_TIMELINE, {**vars(key), 'pages': latest})


def document_key(kind, entity_id, native):
    if kind == 'studio':
        return read_models.DocumentKey('screen_studio', f'{entity_id or 0}:{studio_companies(native) or 0}', 'credits', 1)
    if entity_id is not None:
        return read_models.DocumentKey('screen_contributor', str(entity_id), 'credits', 1)
    return read_models.DocumentKey('screen_contributor', f'tmdb:{native}', 'credits', 1)


def members(kind, entity_id, native):
    if kind == 'studio':
        return studio_entity_ids(native, entity_id)
    return inputs.person_member_ids(entity_id) if entity_id is not None else select(CatalogueEntity.id).where(False)


def observation(kind, native):
    key = evidence.company_profile_key(native)[0] if kind == 'studio' else evidence.evidence_key('person', native, {}, True)[0]
    return and_(ContributorEvidence.kind == key[0], ContributorEvidence.native_id == key[1],
                ContributorEvidence.variant == key[2])


def row_versions(model, condition, *, key=None, source=None):
    key = model.id if key is None else key
    version = literal_column(f'{model.__tablename__}.xmin').cast(String)
    query = select(func.jsonb_agg(aggregate_order_by(func.jsonb_build_array(key, version), key))).where(condition)
    if source is not None:
        query = query.select_from(source)
    return query.scalar_subquery()


def public_work(row, provider_categories):
    metadata = row.get('_metadata', {})
    category_ids = set(provider_categories)
    category_ids.update(category for category in EXCLUDABLE_CATEGORIES
                        if not matches_result_filters(metadata, row['type'], excluded_genres=(category,)))
    return {**{field: row[field] for field in CARD_FIELDS if field in row},
            '_metadata': {field: metadata[field] for field in inputs.SCREEN_POLICY_FIELDS if field in metadata},
            'category_ids': sorted(category_ids)}


def work_order(row):
    return row.get('release_date') or '', row['title'], row['key']


def source_signature(kind, entity_id, native, references, *, include_local_keys=False):
    """Validate compatibility inputs in the document read without hydrating their payloads."""
    studio = kind == 'studio'
    dynamic_native = native is not None and not isinstance(native, int)
    native_ids = () if dynamic_native else tuple(value for value in (studio_members(native) if studio else (native,)) if value)

    def contains_credit(field):
        if not dynamic_native:
            return or_(*(field.contains([{'id': native_id}]) for native_id in native_ids))
        # Avoid VOLATILE jsonb_build_array/jsonb_build_object so PostgreSQL can use GIN indexes.
        primary = native.is_not(None) & field.contains(cast(func.concat('[{"id":', cast(native, String), '}]'), JSONB))
        return or_(primary, *(and_(native == root, field.contains([{'id': member}]))
                              for root, group in (GROUPS.items() if studio else ())
                              for member in group['members'] if member != root))
    membership = members(kind, entity_id, native).subquery()
    current_members = select(func.jsonb_agg(aggregate_order_by(membership.c.id, membership.c.id))).scalar_subquery()
    works = func.jsonb_array_elements_text(func.jsonb_extract_path(references, 'canonical')).column_valued('canonical_work_id')
    work_ids = select(cast(works, BigInteger).label('id')).subquery()
    titles = func.jsonb_to_recordset(func.jsonb_extract_path(references, 'titles')).table_valued(
        literal_column('namespace', String), literal_column('external_id', String)
    ).render_derived(name='career_title_keys', with_types=True)
    identities = CatalogueIdentity
    identity_ids = select(identities.id).select_from(work_ids.join(identities, identities.entity_id == work_ids.c.id)
        ).where(identities.namespace.in_(('tmdb.movie', 'tmdb.series', 'tvdb.movie', 'tvdb.series'))).union(
        select(identities.id).select_from(titles.join(identities,
            and_(titles.c.namespace == identities.namespace, titles.c.external_id == identities.external_id))))
    links = CatalogueLegacyLink
    work_links = select(links.media_id).select_from(work_ids.join(links, links.entity_id == work_ids.c.id))
    media = Media.__table__.alias('career_media')
    known_media = func.jsonb_array_elements_text(func.jsonb_extract_path(references, 'media')).column_valued('legacy_media_id')
    media_sources = [select(cast(known_media, BigInteger).label('id')), work_links]
    if dynamic_native or native_ids:
        legacy_field = 'production_companies' if studio else 'created_by'
        media_sources.append(select(media.c.id).where(
            media.c.media_type.in_(SCREEN_TYPES), contains_credit(media.c.tmdb_data[legacy_field])))
    if native is not None and not studio:
        media_sources.append(select(media.c.id).where(media.c.media_type == MediaType.person, media.c.tmdb_id == native))
    # Match new/removed local aliases for already credited provider works.
    for provider in ('tmdb', 'tvdb'):
        for media_type in SCREEN_TYPES:
            media_sources.append(select(media.c.id).select_from(titles.join(media,
                media.c[f'{provider}_id'] == cast(titles.c.external_id, BigInteger))).where(
                    titles.c.namespace == f'{provider}.{media_type.value}', media.c.media_type == media_type))
    media_ids = media_sources[0].union(*media_sources[1:]).subquery()
    credit_versions = literal(None, String)
    if dynamic_native or native_ids:
        fields = ('studios',) if studio else ('cast', 'directors', 'writers')
        credit_versions = row_versions(TitleCredits, or_(*(contains_credit(getattr(TitleCredits, field)) for field in fields)))
    snapshot = MetadataSnapshot
    snapshot_ids = select(work_ids.c.id).union(select(identities.entity_id).where(identities.id.in_(identity_ids)))
    snapshots = row_versions(snapshot, snapshot.provider.in_(('tmdb', 'tvdb')) & snapshot.kind.in_(('movie', 'series'))
                             & snapshot.entity_id.in_(snapshot_ids))
    profile_version = select(func.coalesce(ContributorEvidence.payload['career_revision'].astext,
        literal_column('catalogue_contributor_evidence.xmin').cast(String))).where(
        observation(kind, native)).correlate_except(ContributorEvidence).scalar_subquery() if native is not None else literal(None, String)
    appearances = select(func.max(ScreenActorAppearance.id)).where(
        ScreenActorAppearance.person_id == native).scalar_subquery() if native is not None and not studio else literal(None, BigInteger)
    media_versions = row_versions(Media, true(), source=media_ids.join(Media, Media.id == media_ids.c.id))
    if include_local_keys:
        # Return the typed aliases from the same rows that back the revision at publication.
        facts = media_versions.add_columns(func.jsonb_agg(func.jsonb_build_array(Media.media_type, Media.tmdb_id))
            .filter(Media.media_type.in_(SCREEN_TYPES), Media.tmdb_id.is_not(None)).label('local_keys')
        ).cte('career_media_facts')
        media_versions = select(facts.c[0]).scalar_subquery()
    episode_versions = []
    if not studio:
        from core.season_archive import REVISION
        series = select(titles.c.external_id).where(titles.c.namespace == 'tmdb.series')
        episode_versions.append(row_versions(snapshot, (snapshot.provider == 'tmdb') &
            (snapshot.kind == REVISION) & snapshot.external_id.in_(series)))
    stamp = func.md5(cast(func.jsonb_build_array(current_members, row_versions(identities, identities.id.in_(identity_ids)),
        row_versions(links, links.media_id.in_(work_links), key=links.media_id), media_versions,
        credit_versions, snapshots, profile_version, appearances, *episode_versions), String))
    if include_local_keys:
        return stamp, select(facts.c.local_keys).scalar_subquery()
    return stamp


def game_tab_evidence(kind, entity_id, now):
    """Project only source readiness and verified role negatives."""
    snapshot = MetadataSnapshot
    ready = and_(snapshot.expires_at > now, snapshot.next_attempt_at.is_(None),
                 or_(snapshot.lease_until.is_(None), snapshot.lease_until <= now),
                 snapshot.coverage['complete'].as_boolean().is_(True))
    if kind == 'studio':
        from core.game_company_works import JOB

        companies = select(CatalogueIdentity.external_id).join(CatalogueEntity).where(
            CatalogueIdentity.namespace == 'igdb.company',
            or_(CatalogueEntity.id == entity_id, CatalogueEntity.canonical_company_id == entity_id))
        verified = select(snapshot.external_id).where(snapshot.provider == 'igdb', snapshot.kind == JOB,
            snapshot.coverage['state'].astext == 'complete', ready)
        linked = companies.exists()
        complete = linked & ~companies.where(CatalogueIdentity.external_id.not_in(verified)).exists()
        games = ContributorSearch.game_work_count > 0
        return func.jsonb_build_object('linked', linked, 'ready', complete,
                                       'studio', case((games, 'available'), (complete, 'empty')))

    from core.game_imdb_bindings import BINDING_REVISION
    from core.game_imdb_person import COMPONENT, CREDIT_POLICY_VERSION, JOB, VERSION

    component = aliased(snapshot)
    identity = CatalogueIdentity
    revision = aliased(snapshot)
    binding = select(revision.coverage['revision'].astext).where(
        revision.provider == 'imdb', revision.kind == BINDING_REVISION, revision.external_id == 'current'
    ).scalar_subquery()
    coverage = component.coverage
    roles = select(coverage['role_coverage']).select_from(identity).join(snapshot, and_(
        snapshot.provider == 'imdb', snapshot.kind == JOB, snapshot.external_id == identity.external_id,
    )).join(component, and_(
        component.provider == 'imdb', component.kind == COMPONENT, component.external_id == identity.external_id,
    )).where(
        identity.entity_id == entity_id, identity.namespace == 'imdb.person', ready,
        coverage['person_version'].as_integer() == VERSION, coverage['source_complete'].as_boolean().is_(True),
        coverage['credit_policy_version'].as_integer() == CREDIT_POLICY_VERSION,
        coverage['binding_revision'].astext.is_not_distinct_from(binding),
    ).order_by(snapshot.id).limit(1).scalar_subquery()
    retry_after = select(case((
        func.max(snapshot.next_attempt_at).is_not(None),
        func.greatest(60, func.ceil(func.extract('epoch', func.max(snapshot.next_attempt_at) - now))),
    ))).select_from(identity).join(snapshot, and_(
        snapshot.provider == 'imdb', snapshot.kind == JOB, snapshot.external_id == identity.external_id,
    )).where(
        identity.entity_id == entity_id, identity.namespace == 'imdb.person',
        snapshot.error_code.is_not(None), snapshot.next_attempt_at > now,
    ).scalar_subquery()
    return func.jsonb_build_object('roles', roles, 'retry_after', retry_after)


@lru_cache(maxsize=64)
def read_statement(kind, key_namespace, *, role, include_studio_pages, include_tab_snapshot, signed_in, include_games,
                   check_membership=False):
    from core.contributor_details import contributor_binding, contributor_binding_columns

    resolved = contributor_binding(kind, key_namespace,
        bindparam('route_key', type_=BigInteger if key_namespace == 'catalogue' else String),
        bindparam('route_native', type_=BigInteger))
    entity_id, native = resolved.c.entity_id, resolved.c.native
    companies = studio_companies_expression(native) if kind == 'studio' else None
    if kind == 'studio':
        namespace = 'screen_studio'
        identity = func.concat(func.coalesce(entity_id, 0), ':', func.coalesce(companies, '0'))
    else:
        namespace = 'screen_contributor'
        identity = func.coalesce(cast(entity_id, String), func.concat('tmdb:', native))
    binding = select(resolved, identity.label('document_identity')).cte('career_binding')
    entity_id, native = binding.c.entity_id, binding.c.native
    current = read_models.current_variants_lateral(namespace, 'career_binding.document_identity', 1, ('credits',))
    content = current.c.payload['career']
    stamp = source_signature(kind, entity_id, native, content['references'])
    prefs = UserProfileData
    settings = GlobalSettings
    # Read the profile's soft expiry without loading the upstream payload.
    selected = role if kind == 'person' else kind
    views = content['views']
    if selected:
        views = func.jsonb_build_object(selected, views[selected], type_=JSONB)
    fields = ['views', views, 'counts', content['counts'], 'profile', content['profile'], 'legacy', content['legacy']]
    if check_membership:
        current_membership = screen_membership.is_current(bindparam('viewer_id', type_=BigInteger),
            settings.show_anime, bindparam('membership_revision', type_=String))
        fields.extend((
            'membership_current', current_membership,
            'membership_unbound', content['membership_unbound']))
    elif signed_in and not include_studio_pages:
        from core.tracking_editor import editor_library_available

        empty_lists = content['membership_empty']
        empty = empty_lists[selected].as_boolean() if selected else empty_lists.contains({'actor': True, 'staff': True})
        has_works = (content['counts'][selected].as_integer() > 0) if selected else (
            (content['counts']['actor'].as_integer() + content['counts']['staff'].as_integer()) > 0)
        library_available = editor_library_available(bindparam('viewer_id', type_=BigInteger))
        fields.extend((
            'membership_unbound', content['membership_unbound'], 'membership_empty', empty_lists,
            'unbound_library_available', case((empty & has_works, library_available))))
    result = func.jsonb_build_object(*fields, type_=JSONB)
    if include_tab_snapshot and kind in ('studio', 'person'):
        from core.contributor_availability import STUDIO_TAB_SNAPSHOT, TAB_SNAPSHOT
        schema = STUDIO_TAB_SNAPSHOT if kind == 'studio' else TAB_SNAPSHOT
        external_id = cast(entity_id, String)
        if kind == 'studio':
            external_id = case((entity_id.is_not(None), func.concat('catalogue:', entity_id)),
                               else_=func.concat('tmdb:', native))
        tabs = select(MetadataSnapshot.payload).where(MetadataSnapshot.provider == 'anylist',
            MetadataSnapshot.kind == schema, MetadataSnapshot.external_id == external_id).correlate(binding).scalar_subquery()
        extras = ['tabs', tabs]
        now = bindparam('observed_at', type_=DateTime)
        provider = aliased(ContributorEvidence)
        if kind == 'studio':
            company_filter = case((native.in_(tuple(GROUPS)), func.to_jsonb(studio_companies_expression(native))),
                                  else_=func.to_jsonb(native))
            summary = and_(provider.kind == 'studio', provider.native_id == native, provider.config ==
                           func.jsonb_build_object('version', 1, 'scope', 'domain_availability', 'companies', company_filter))
        else:
            provider_key, _ = evidence.evidence_key('person', None, {}, True)
            summary = and_(provider.kind == provider_key[0], provider.native_id == native, provider.variant == provider_key[2])
        domains = select(provider.payload['domain_availability']).where(summary,
            provider.expires_at > now, provider.attempts == 0,
            provider.next_attempt_at.is_(None), or_(provider.lease_until.is_(None), provider.lease_until <= now)
        ).correlate(binding).scalar_subquery()
        extras.extend(('local_tabs', content['local_tabs'], 'provider_tabs', domains))
        if include_games:
            extras.extend(('game_tabs', game_tab_evidence(kind, entity_id, now)))
        result = result.op('||', return_type=JSONB)(func.jsonb_build_object(*extras))
    if include_studio_pages:
        slots = func.unnest(bindparam('timeline_slots', type_=ARRAY(String))).column_valued('timeline_slot')
        timeline = current.c.payload['timeline'][slots]
        pages = select(func.jsonb_object_agg(slots, timeline)).where(timeline.is_not(None)).correlate(current)
        pages = pages.scalar_subquery()
        page = func.jsonb_each(pages).table_valued('key', 'value')
        row = func.jsonb_array_elements(func.jsonb_extract_path(page.c.value, 'rows')).table_valued(
            'value').render_derived()
        media = func.split_part(page.c.key, ':', 1)
        identity = CatalogueIdentity
        binding_for_title = select(identity.entity_id, identity.external_id).where(
            identity.namespace == literal('tmdb.') + media,
            identity.external_id == func.jsonb_extract_path_text(row.c.value, 'id')).limit(1).lateral()
        candidates = select(binding_for_title.c.entity_id,
            (media + literal(':') + binding_for_title.c.external_id).label('work_key')
            ).select_from(page.join(row, true()).join(binding_for_title, true())).distinct().subquery()
        snapshot = MetadataSnapshot
        award_match = select(literal(1)).where(
            snapshot.entity_id == candidates.c.entity_id, snapshot.provider.in_(('tmdb', 'tvdb')),
            snapshot.kind.in_(('movie', 'series')), category_exclusion(snapshot.payload, (AWARDS_SHOW,))
        ).limit(1).lateral()
        awards = select(func.jsonb_agg(candidates.c.work_key)).select_from(candidates.join(award_match, true()))
        excludes_awards = func.coalesce(prefs.excluded_categories, literal(default_excluded_categories(), JSONB)
                                        ).op('@>', return_type=Boolean)(literal([AWARDS_SHOW], JSONB))
        result = result.op('||', return_type=JSONB)(func.jsonb_build_object(
            'timeline', pages, 'timeline_awards', case((excludes_awards, awards.scalar_subquery()))))
    counts = ContributorSearch
    result = case((content['local_tabs'].is_not(None) & (content['show_anime'].as_boolean() == func.coalesce(settings.show_anime, True)),
                   case((content['stamp'].astext == stamp, result))))
    return select(*contributor_binding_columns(binding), result, ContributorEvidence.expires_at, ContributorEvidence.next_attempt_at,
        ContributorEvidence.attempts, ContributorEvidence.requested_by,
        settings.show_anime, prefs.minimum_movie_runtime, prefs.excluded_categories,
        counts.game_actor_count, counts.game_staff_count, ContributorEvidence.native_id.is_not(None)).select_from(binding
        ).outerjoin(CatalogueEntity, CatalogueEntity.id == entity_id
        ).outerjoin(current, true()
        ).outerjoin(ContributorEvidence, observation(kind, native)
        ).outerjoin(settings, settings.id == 1
        ).outerjoin(prefs, prefs.user_id == bindparam('viewer_id', type_=BigInteger) if signed_in else false()
        ).outerjoin(counts, counts.entity_id == entity_id if kind == 'person' or include_tab_snapshot and include_games else false())


async def read(db, kind, route_key, viewer, *, role, studio_pages=(), include_tab_snapshot=False, membership_revision=None):
    from core.contributor_details import contributor_route_key
    from core.game_access import allowed

    namespace, raw_id, native = contributor_route_key(kind, route_key)
    statement = read_statement(kind, namespace, role=role, include_studio_pages=bool(studio_pages),
        include_tab_snapshot=include_tab_snapshot, signed_in=viewer is not None, include_games=allowed(viewer),
        check_membership=membership_revision is not None)
    row = (await db.execute(statement, {'route_key': raw_id, 'route_native': native, 'observed_at': evidence.now(),
        'timeline_slots': studio_pages, 'viewer_id': viewer.id if viewer else None,
        'membership_revision': membership_revision})).one_or_none()
    if row is None:
        return None, None, False
    entity, native, identities, *prepared, observed = row
    return ((entity, native, [SimpleNamespace(**identity) for identity in identities or ()]),
            prepared if prepared[0] is not None else None, observed)


async def build(db, kind, entity_id, native):
    """Build and publish from one consistent local snapshot without provider I/O."""
    from core.browse import anime_visible
    from core.contributor_details import known_works, merge_works, prepare_person_works, provider_category_flags
    from core.screen_appearances import apply_appearances

    studio = kind == 'studio'
    key = document_key(kind, entity_id, native)
    # Release the route's read transaction before opening a consistent source
    # snapshot. First visits must not each hold two pool connections.
    await db.commit()
    factory = async_sessionmaker(db.bind, expire_on_commit=False)
    try:
        async with factory() as conn, conn.begin():
            await conn.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ'))
            if not await conn.scalar(select(func.pg_try_advisory_xact_lock(
                    func.hashtextextended(f'{key.namespace}:{key.identity}', 724166)))):
                return False
            profile_field = 'company_profile' if studio else 'person_profile'
            data = ContributorEvidence.payload
            prepared = data['screen_works']
            columns = [data[profile_field].label('profile')]
            if not studio:
                columns += [prepared.label('screen_works'), *(case((prepared.astext.is_(None), data[field]), else_=None)
                             .label(field) for field in ('cast', 'crew'))]
            saved = (await conn.execute(select(*columns).where(observation(kind, native)))).one_or_none() if native else None
            profile = saved.profile if saved else None
            if native and not profile and entity_id is None:
                # Provider-only routes still need a verified profile. A
                # canonical catalogue entity can publish from local credits.
                return False
            entity = await conn.get(CatalogueEntity, entity_id) if entity_id is not None else None
            if entity_id is not None and not entity:
                return False
            member_ids = list(await conn.scalars(members(kind, entity_id, native)))
            canonical = await inputs.credit_facts(conn, member_ids, studio=studio, key=None, revisions=None) if member_ids else []
            captured = set()
            local = await known_works(conn, entity, native, 'studio' if studio else 'person', None,
                                      canonical_facts=canonical, captured_media=captured)
            if None in captured:
                # Let the existing viewer-aware path resolve ambiguous legacy rows.
                return False
            if not (entity or profile) or not local and studio and not native:
                return False
            sections = {'studio': []} if studio else {'actor': [], 'staff': []}
            if not studio and saved:
                sections = saved.screen_works or prepare_person_works({
                    'combined_credits': {'cast': saved.cast, 'crew': saved.crew}})
            refs = {(work['type'], work['tmdb_id']) for work in local if work.get('tmdb_id')}
            for rows in sections.values():
                refs.update((work['type'], work['tmdb_id']) for work in rows)
            native_ids = tuple(value for value in (studio_members(native) if studio else (native,)) if value)
            if native_ids:
                credits = TitleCredits
                fields = ('studios',) if studio else ('cast', 'directors', 'writers')
                legacy_ids = select(credits.media_type, credits.tmdb_id).where(
                    credits.media_type.in_(('movie', 'series')),
                    or_(*(getattr(credits, field).contains([{'id': native_id}])
                          for native_id in native_ids for field in fields)))
                refs.update(await conn.execute(legacy_ids))
            ids = {work['id'] for work in canonical}
            for namespace, identifier in await conn.execute(select(CatalogueIdentity.namespace, CatalogueIdentity.external_id)
                    .where(CatalogueIdentity.entity_id.in_(ids), CatalogueIdentity.namespace.in_(
                        ('tmdb.movie', 'tmdb.series', 'tvdb.movie', 'tvdb.series')))):
                if identifier.isascii() and identifier.isdecimal() and len(identifier) <= 10:
                    refs.add((namespace, int(identifier)))
            references = {'canonical': sorted(ids), 'media': sorted(captured), 'titles': [
                {'namespace': namespace if '.' in namespace else f'tmdb.{namespace}', 'external_id': str(identifier)}
                for namespace, identifier in sorted(refs)]}
            plan = literal(references, JSONB)
            stamp, local_keys = (await conn.execute(select(
                *source_signature(kind, entity_id, native, plan, include_local_keys=True)))).one()
            local_keys = {tuple(key) for key in local_keys or ()}
            dependencies = await read_models.observe_sources(conn, (
                inputs._WORK_KINDS, *(read_models.Source('screen_contributor', identifier) for identifier in member_ids),
                *(read_models.Source('entity', identifier) for identifier in ids | set(member_ids)),
            ))
            views, membership_unbound, membership_empty = {}, {}, {}
            show_anime = await conn.scalar(select(GlobalSettings.show_anime).where(GlobalSettings.id == 1))
            show_anime = show_anime if show_anime is not None else True
            blocked_titles = {(row['type'], row['tmdb_id']) for row in local if row.get('tmdb_id') and (
                row.get('_metadata', {}).get('adult') or not anime_visible(row.get('_metadata', {}), show_anime))}
            for role, provider in sections.items():
                raw = [*(row for row in local if studio or row['_credit_role'] == role), *provider]
                hard_visible = [row for row in raw if not row.get('_metadata', {}).get('adult')
                                and anime_visible(row.get('_metadata', {}), show_anime)
                                and (row['type'], row.get('tmdb_id')) not in blocked_titles]
                rows = merge_works(hard_visible)
                flags = await provider_category_flags(conn, rows, studio=studio)
                revision = await apply_appearances(conn, native, rows) if role == 'actor' and native else None
                if role == 'staff' and native:
                    from core.season_archive import apply_episode_credits
                    await apply_episode_credits(conn, native, rows)
                rows.sort(key=work_order, reverse=True)
                views[role] = {'revision': revision, 'works': [public_work(row, flags.get(row['key'], [])) for row in rows]}
                # The existing revision detects a new or rebound typed Media alias.
                membership_unbound[role] = all(row.get('id') or
                    (row['type'], row.get('tmdb_id')) not in local_keys for row in rows)
                membership_empty[role] = membership_unbound[role] and not any(row.get('id') for row in rows)
            legacy = None
            if native and not studio:
                person = (await conn.execute(select(Media.title, Media.overview, Media.poster_path,
                    *(Media.tmdb_data[field].label(field) for field in PROFILE_FIELDS)
                ).where(Media.media_type == MediaType.person, Media.tmdb_id == native).order_by(Media.id).limit(1)
                )).mappings().one_or_none()
                if person:
                    legacy = {'title': person.title, 'overview': person.overview, 'poster_path': person.poster_path,
                              'tmdb_data': {field: person[field] for field in PROFILE_FIELDS if person[field] is not None}}
            from core.contributor_availability import screen_flags
            career = {'local_tabs': screen_flags(views), 'views': views, 'counts': {role: len(view['works']) for role, view in views.items()},
                      'references': references, 'stamp': stamp, 'legacy': legacy, 'show_anime': show_anime,
                      'membership_unbound': membership_unbound, 'membership_empty': membership_empty,
                      'profile': {field: profile[field] for field in PROFILE_FIELDS if field in (profile or {})}}
            payload = {'works': canonical, 'career': career}
            if studio:
                payload['contributor_ids'] = sorted(member_ids)
                timeline = await conn.scalar(_TIMELINE, vars(key))
                if timeline:
                    payload['timeline'] = timeline
            return await read_models.publish(conn, key, dependencies, payload)
    except DBAPIError as error:
        if getattr(error.orig, 'sqlstate', None) == '40001':
            return False
        log.warning('Screen career publication failed', exc_info=True)
        return False


def legacy_profile(career):
    return SimpleNamespace(**career['legacy']) if career['legacy'] else None
