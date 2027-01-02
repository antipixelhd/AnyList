"""One shared Screen career per contributor, derived from saved public sources."""

import asyncio
import logging
from functools import lru_cache
from types import SimpleNamespace

from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, and_, bindparam, case, cast, column, false, func, literal, literal_column, or_, select, text, true, tuple_
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, aggregate_order_by
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import aliased

from core import contributor_evidence as evidence
from core import contributor_read_model as inputs
from core import ram_warmer, read_model_ram, read_models, screen_membership
from core.catalog_search import matches_result_filters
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


_CAREER_REBUILD_LIMIT = 2
_career_rebuild_pending: set[tuple[int, str, int | None, int | None]] = set()
_STUDIO_IDENTITY_MAP_MAX = 2048
_studio_doc_identities: dict[tuple[str, int], str] = {}
_PUBLIC_CAREER_FIELDS = (
    'views', 'counts', 'profile', 'legacy', 'local_tabs',
    'membership_unbound', 'membership_empty', 'show_anime', 'person_native',
)


def _career_swr_enabled() -> bool:
    return read_model_ram.enabled()


async def _rebuild_career(engine, kind: str, entity_id: int | None, native: int | None) -> None:
    slot = (id(engine), kind, entity_id, native)
    if slot in _career_rebuild_pending or len(_career_rebuild_pending) >= _CAREER_REBUILD_LIMIT:
        return
    _career_rebuild_pending.add(slot)
    try:
        key = document_key(kind, entity_id, native)
        async with asyncio.timeout(10), async_sessionmaker(engine, expire_on_commit=False)() as db:
            if await read_models.is_current(db, key):
                return
            await build(db, kind, entity_id, native)
    except (TimeoutError, SQLAlchemyError) as error:
        log.warning('Screen career SWR rebuild deferred for %s:%s:%s (%s)', kind, entity_id, native, type(error).__name__)
    finally:
        _career_rebuild_pending.discard(slot)


def schedule(engine, kind: str, entity_id: int | None, native: int | None) -> None:
    """Coalesce background SWR rebuilds for stale screen career documents."""
    if engine is None:
        return
    from core.rebuild_coalescer import coalescer, debounce_seconds

    delay = max(0.05, debounce_seconds())
    coalescer.schedule(
        'screen_career',
        (id(engine), kind, entity_id, native),
        lambda: _rebuild_career(engine, kind, entity_id, native),
        delay=delay,
    )


def ram_cached_career(
    db, kind: str, key_namespace: str, raw_id, native, *, include_studio_pages: bool = False,
) -> tuple[str, dict, bool] | None:
    """Return (doc_identity, cached_payload, stale) when push-fresh in RAM without DB TOAST read."""
    if not read_model_ram.enabled():
        return None
    scope = read_model_ram.db_scope(db)
    if not scope:
        return None
    if kind == 'studio':
        if key_namespace != 'catalogue':
            return None
        doc_identity = _studio_doc_identities.get((scope, int(raw_id)))
        if not doc_identity:
            return None
        namespace = 'screen_studio'
    else:
        namespace = 'screen_contributor'
        if key_namespace == 'catalogue':
            doc_identity = str(raw_id)
        elif native is not None:
            doc_identity = f'tmdb:{native}'
        else:
            return None
    hit = read_model_ram.get_push_fresh_document(db, namespace, doc_identity, 'credits', 1)
    if hit is None:
        return None
    payload, _rev, stale = hit
    if not isinstance(payload, dict) or not isinstance(payload.get('career'), dict):
        return None
    if stale and not _career_swr_enabled():
        return None
    if include_studio_pages and payload.get('timeline'):
        # Studios with cached provider timeline pages still use the SQL studio_slice/timeline_awards path.
        return None
    ram_warmer.record_touch('read_model', f'{namespace}:{doc_identity}:credits:1')
    return doc_identity, payload, bool(stale)


def _populate_career_ram(
    db, kind: str, doc_identity: str | None, entity_id: int | None,
    career: dict | None, revision: int | None, stale: bool, timeline: dict | None = None,
) -> None:
    if not read_model_ram.enabled() or not doc_identity or revision is None or not isinstance(career, dict):
        return
    if not isinstance(career.get('views'), dict):
        return
    namespace = 'screen_studio' if kind == 'studio' else 'screen_contributor'
    public_career = {field: career[field] for field in _PUBLIC_CAREER_FIELDS if field in career}
    ram_payload: dict = {'career': public_career}
    if timeline is not None:
        ram_payload['timeline'] = timeline
    read_model_ram.put_document(
        db, namespace, doc_identity, 'credits', 1,
        payload=ram_payload, revision=int(revision), stale=bool(stale),
    )
    if kind == 'studio' and entity_id is not None:
        scope = read_model_ram.db_scope(db)
        if scope:
            if len(_studio_doc_identities) >= _STUDIO_IDENTITY_MAP_MAX:
                _studio_doc_identities.clear()
            _studio_doc_identities[(scope, int(entity_id))] = doc_identity


def extract_overlay_ids(career: dict, role: str | None) -> tuple[list[int], list[int], list[int]]:
    """Extract distinct local/TMDB IDs from a RAM-cached career for the lightweight SQL viewer overlay."""
    media_ids: set[int] = set()
    movie_tmdbs: set[int] = set()
    series_tmdbs: set[int] = set()
    views = career.get('views') or {}
    selected_views = (views.get(role),) if role else views.values()
    for view_obj in selected_views:
        if not isinstance(view_obj, dict):
            continue
        for work in view_obj.get('works') or ():
            wid = work.get('id')
            if isinstance(wid, int) and wid > 0:
                media_ids.add(wid)
            tid = work.get('tmdb_id')
            if isinstance(tid, int) and tid > 0:
                wtype = work.get('type')
                if wtype == 'movie':
                    movie_tmdbs.add(tid)
                elif wtype == 'series':
                    series_tmdbs.add(tid)
    return sorted(media_ids), sorted(movie_tmdbs), sorted(series_tmdbs)


def _hydrate_ram_career(
    sql_data: dict, cached_payload: dict, cached_stale: bool, *, kind: str, role: str | None,
) -> dict:
    cached_career = cached_payload['career']
    selected = role if kind == 'person' else kind
    views = cached_career.get('views') or {}
    if selected:
        views = {selected: views[selected]} if selected in views else {}
    hydrated = {
        'views': views,
        'counts': cached_career.get('counts') or {},
        'profile': sql_data['profile'] if kind == 'studio' else cached_career.get('profile'),
        'legacy': cached_career.get('legacy'),
        'doc_stale': cached_stale,
    }
    if 'local_tabs' in cached_career:
        hydrated['local_tabs'] = cached_career['local_tabs']
    if 'membership_unbound' in cached_career:
        hydrated['membership_unbound'] = cached_career['membership_unbound']
    if 'membership_empty' in cached_career:
        hydrated['membership_empty'] = cached_career['membership_empty']
    for key in (
        'membership_current', 'unbound_library_available', 'tabs', 'provider_tabs',
        'game_tabs', 'viewer_overlay', 'timeline', 'timeline_awards',
    ):
        if key in sql_data:
            hydrated[key] = sql_data[key]
    return hydrated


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


def current_career(content, kind, native):
    # A verified person binding can change without a credit edit. Require
    # the current binding, including explicit null for an unlinked person.
    valid = content['push_version'].as_integer() == 1
    if kind == 'studio':
        return valid
    return valid & content.has_key('person_native') & content['person_native'].astext.is_not_distinct_from(cast(native, String))


def page_profile(kind, content):
    # Company profiles refresh independently of studio credits. The same
    # query already joins the compact verified company evidence for expiry.
    return ContributorEvidence.payload['company_profile'] if kind == 'studio' else content['profile']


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


def _career_document_lateral(namespace: str, identity_sql: str, *, include_timeline: bool, allow_stale: bool = False):
    """Read career (and optional timeline) directly via PK lookup without detoasting payload repeatedly."""
    timeline_col = ", document.payload -> 'timeline' AS timeline" if include_timeline else ""
    stale_clause = "" if allow_stale else "\n          AND NOT document.stale"
    query = f"""
        SELECT document.payload -> 'career' AS career,
               document.revision AS revision,
               document.stale AS stale{timeline_col}
        FROM read_model_documents AS document
        WHERE (document.namespace, document.identity, document.schema_version)
            = (:namespace, {identity_sql}, :schema_version)
          AND NOT document.deleted{stale_clause}
          AND document.variant = 'credits'
        OFFSET 0
    """
    cols = {'career': JSONB, 'revision': BigInteger, 'stale': Boolean}
    if include_timeline:
        cols['timeline'] = JSONB
    return text(query).bindparams(namespace=namespace, schema_version=1).unique_params().columns(**cols).lateral('career_doc')


def _timeline_awards_subquery():
    """Find cached studio timeline works flagged as Awards Show without triggering cartesian joins."""
    return text("""
        WITH candidates AS (
            SELECT DISTINCT ci.entity_id,
                   split_part(tp.key, ':', 1) || ':' || ci.external_id AS work_key
            FROM jsonb_each(career_timeline_pages.pages) AS tp(key, val)
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE WHEN jsonb_typeof(tp.val -> 'rows') = 'array' THEN tp.val -> 'rows' ELSE '[]'::jsonb END
            ) AS row_el
            JOIN catalogue_identities ci
              ON ci.namespace = 'tmdb.' || split_part(tp.key, ':', 1)
             AND ci.external_id = row_el ->> 'id'
            WHERE career_timeline_pages.pages IS NOT NULL
        )
        SELECT jsonb_agg(c.work_key) AS awards
        FROM candidates c
        WHERE EXISTS (
            SELECT 1
            FROM catalogue_metadata_snapshots cms
            WHERE cms.entity_id = c.entity_id
              AND cms.provider IN ('tmdb', 'tvdb')
              AND cms.kind IN ('movie', 'series')
              AND (
                  (cms.payload -> 'genres') @> '[{"slug": "awards-show"}]'::jsonb
                  OR (cms.payload -> 'genres') @> '["Awards Show"]'::jsonb
                  OR (cms.payload -> 'genres') @> '[{"name": "Awards Show"}]'::jsonb
              )
        )
    """).columns(column('awards', JSONB)).scalar_subquery()


def _studio_page1_lateral(*, signed_in: bool = True, user_id_sql: str = 'users.id'):
    """Project only the first page of eligible studio works plus summary metadata for large studios."""
    from core.result_categories import EXCLUDABLE_CATEGORIES

    list_count_sql = (
        f"""(
                    SELECT count(DISTINCT te.media_id)::integer
                    FROM all_matched_ids ami
                    JOIN tracked_entries te ON te.user_id = {user_id_sql} AND te.media_id = ami.id
                )"""
        if signed_in else "NULL::integer"
    )
    id_sets_ctes = (
        """, id_sets AS (
                SELECT
                    coalesce(array_agg(DISTINCT (w ->> 'id')::integer) FILTER (WHERE (w ->> 'id') ~ '^[1-9][0-9]{0,9}$'), ARRAY[]::integer[]) AS media_ids,
                    coalesce(array_agg(DISTINCT (w ->> 'tmdb_id')::integer) FILTER (WHERE (w ->> 'tmdb_id') ~ '^[1-9][0-9]{0,9}$' AND (w ->> 'type') = 'movie'), ARRAY[]::integer[]) AS movie_tmdbs,
                    coalesce(array_agg(DISTINCT (w ->> 'tmdb_id')::integer) FILTER (WHERE (w ->> 'tmdb_id') ~ '^[1-9][0-9]{0,9}$' AND (w ->> 'type') = 'series'), ARRAY[]::integer[]) AS series_tmdbs
                FROM eligible
            ), all_matched_ids AS (
                SELECT m.id FROM id_sets s JOIN media m ON m.id = ANY(s.media_ids) WHERE cardinality(s.media_ids) > 0
                UNION
                SELECT m.id FROM id_sets s JOIN media m ON m.media_type = 'movie'::mediatype AND m.tmdb_id = ANY(s.movie_tmdbs) WHERE cardinality(s.movie_tmdbs) > 0
                UNION
                SELECT m.id FROM id_sets s JOIN media m ON m.media_type = 'series'::mediatype AND m.tmdb_id = ANY(s.series_tmdbs) WHERE cardinality(s.series_tmdbs) > 0
            )"""
        if signed_in else ""
    )

    return text(f"""
        SELECT CASE WHEN (
            career_timeline_pages.pages IS NOT NULL
            AND jsonb_typeof(career_doc.career -> 'profile') = 'object'
            AND career_doc.career -> 'profile' <> '{{}}'::jsonb
            AND jsonb_typeof(career_doc.career -> 'views' -> 'studio' -> 'works') = 'array'
            AND jsonb_array_length(career_doc.career -> 'views' -> 'studio' -> 'works') > 48
            AND (
                user_profiles.excluded_categories IS NULL
                OR user_profiles.excluded_categories <@ :studio_excludable_cats
            )
        ) THEN (
            WITH raw_studio AS (
                SELECT w, ord
                FROM jsonb_array_elements(career_doc.career -> 'views' -> 'studio' -> 'works') WITH ORDINALITY AS t(w, ord)
            ), eligible AS (
                SELECT w, ord
                FROM raw_studio
                WHERE NOT (
                    w ->> 'type' = 'movie'
                    AND coalesce(user_profiles.minimum_movie_runtime, 0) > 0
                    AND (w -> '_metadata' ->> 'runtime') ~ '^[0-9]+(\\.[0-9]+)?$'
                    AND (w -> '_metadata' ->> 'runtime')::double precision > 0
                    AND (w -> '_metadata' ->> 'runtime')::double precision < coalesce(user_profiles.minimum_movie_runtime, 0)
                )
                AND NOT EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(coalesce(w -> 'category_ids', '[]'::jsonb)) AS cid(val)
                    JOIN jsonb_array_elements(coalesce(user_profiles.excluded_categories, :studio_default_excluded)) AS exc(val)
                      ON cid.val = exc.val
                )
            ), timeline_keys AS (
                SELECT DISTINCT split_part(tp.key, ':', 1) AS kind,
                       CASE WHEN (row_el ->> 'id') ~ '^[1-9][0-9]{{0,9}}$' THEN (row_el ->> 'id')::integer END AS tmdb_id
                FROM jsonb_each(career_timeline_pages.pages) AS tp(key, val)
                CROSS JOIN LATERAL jsonb_array_elements(
                    CASE WHEN jsonb_typeof(tp.val -> 'rows') = 'array' THEN tp.val -> 'rows' ELSE '[]'::jsonb END
                ) AS row_el
                WHERE career_timeline_pages.pages IS NOT NULL
            ), matching_scope AS (
                SELECT w, ord
                FROM eligible
                WHERE :contrib_media_type = 'all' OR (w ->> 'type') = :contrib_media_type
            ), top_works AS (
                SELECT w, ord
                FROM matching_scope
                ORDER BY ord
                LIMIT 24
            ){id_sets_ctes}
            SELECT jsonb_build_object(
                'known_works', (SELECT count(*)::integer FROM eligible),
                'has_more_local', (SELECT count(*)::integer > 24 FROM matching_scope),
                'works', coalesce((SELECT jsonb_agg(w ORDER BY ord) FROM top_works), '[]'::jsonb),
                'roles', coalesce((
                    SELECT jsonb_agg(DISTINCT r)
                    FROM eligible e, jsonb_array_elements_text(coalesce(e.w -> 'roles', '[]'::jsonb)) AS r
                ), '[]'::jsonb),
                'known_external', coalesce((
                    SELECT jsonb_agg(DISTINCT (e.w ->> 'type') || ':' || (e.w ->> 'tmdb_id'))
                    FROM eligible e
                    JOIN timeline_keys tk
                      ON tk.kind = (e.w ->> 'type')
                     AND (e.w ->> 'tmdb_id') ~ '^[1-9][0-9]{{0,9}}$'
                     AND tk.tmdb_id = (e.w ->> 'tmdb_id')::integer
                ), '[]'::jsonb),
                'list_count', {list_count_sql}
            )
        ) END AS slice
        OFFSET 0
    """).bindparams(
        bindparam('studio_excludable_cats', value=sorted(EXCLUDABLE_CATEGORIES), type_=JSONB),
        bindparam('studio_default_excluded', value=default_excluded_categories(), type_=JSONB),
        bindparam('contrib_media_type', type_=String),
    ).columns(column('slice', JSONB)).lateral('studio_page1_slice')


def _viewer_overlay_subquery(viewer_id_sql: str, *, include_timeline: bool, use_studio_slice: bool = False):
    """Co-load viewer membership and card editor state for local media in this career."""
    timeline_union = """
        UNION ALL
        SELECT NULL::integer AS id,
               split_part(tp.key, ':', 1) AS kind,
               CASE WHEN (row_el ->> 'id') ~ '^[1-9][0-9]{0,9}$' THEN (row_el ->> 'id')::integer END AS tmdb_id
        FROM jsonb_each(career_timeline_pages.pages) AS tp(key, val)
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE WHEN jsonb_typeof(tp.val -> 'rows') = 'array' THEN tp.val -> 'rows' ELSE '[]'::jsonb END
        ) AS row_el
        WHERE career_timeline_pages.pages IS NOT NULL
    """ if include_timeline else ""
    career_works_sql = """
            SELECT CASE WHEN (w ->> 'id') ~ '^[1-9][0-9]{0,9}$' THEN (w ->> 'id')::integer END AS id,
                   w ->> 'type' AS kind,
                   CASE WHEN (w ->> 'tmdb_id') ~ '^[1-9][0-9]{0,9}$' THEN (w ->> 'tmdb_id')::integer END AS tmdb_id
            FROM jsonb_array_elements(
                CASE WHEN studio_page1_slice.slice IS NOT NULL THEN studio_page1_slice.slice -> 'works' ELSE '[]'::jsonb END
            ) AS w
            WHERE studio_page1_slice.slice IS NOT NULL
            UNION ALL
            SELECT CASE WHEN (w ->> 'id') ~ '^[1-9][0-9]{0,9}$' THEN (w ->> 'id')::integer END AS id,
                   w ->> 'type' AS kind,
                   CASE WHEN (w ->> 'tmdb_id') ~ '^[1-9][0-9]{0,9}$' THEN (w ->> 'tmdb_id')::integer END AS tmdb_id
            FROM jsonb_each(career_doc.career -> 'views') AS v(role, view_obj)
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE WHEN jsonb_typeof(view_obj -> 'works') = 'array' THEN view_obj -> 'works' ELSE '[]'::jsonb END
            ) AS w
            WHERE studio_page1_slice.slice IS NULL
    """ if use_studio_slice else """
            SELECT CASE WHEN (w ->> 'id') ~ '^[1-9][0-9]{0,9}$' THEN (w ->> 'id')::integer END AS id,
                   w ->> 'type' AS kind,
                   CASE WHEN (w ->> 'tmdb_id') ~ '^[1-9][0-9]{0,9}$' THEN (w ->> 'tmdb_id')::integer END AS tmdb_id
            FROM jsonb_each(career_doc.career -> 'views') AS v(role, view_obj)
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE WHEN jsonb_typeof(view_obj -> 'works') = 'array' THEN view_obj -> 'works' ELSE '[]'::jsonb END
            ) AS w
    """
    return text(f"""
        WITH raw_works AS (
            {career_works_sql}
            {timeline_union}
        ), id_sets AS (
            SELECT
                coalesce(array_agg(DISTINCT id) FILTER (WHERE id IS NOT NULL), ARRAY[]::integer[]) AS media_ids,
                coalesce(array_agg(DISTINCT tmdb_id) FILTER (WHERE tmdb_id IS NOT NULL AND kind = 'movie'), ARRAY[]::integer[]) AS movie_tmdbs,
                coalesce(array_agg(DISTINCT tmdb_id) FILTER (WHERE tmdb_id IS NOT NULL AND kind = 'series'), ARRAY[]::integer[]) AS series_tmdbs
            FROM raw_works
        ), matched_ids AS (
            SELECT m.id
            FROM id_sets s
            JOIN media m ON m.id = ANY(s.media_ids)
            WHERE cardinality(s.media_ids) > 0
            UNION
            SELECT m.id
            FROM id_sets s
            JOIN media m ON m.media_type = 'movie'::mediatype AND m.tmdb_id = ANY(s.movie_tmdbs)
            WHERE cardinality(s.movie_tmdbs) > 0
            UNION
            SELECT m.id
            FROM id_sets s
            JOIN media m ON m.media_type = 'series'::mediatype AND m.tmdb_id = ANY(s.series_tmdbs)
            WHERE cardinality(s.series_tmdbs) > 0
        ), lib AS (
            SELECT EXISTS (
                SELECT 1 FROM media_server_connections msc
                WHERE msc.user_id = {viewer_id_sql} AND msc.type IN ('stremio', 'nuvio')
            ) AS available
        )
        SELECT jsonb_build_object(
            'available', (SELECT available FROM lib),
            'rows', coalesce((
                SELECT jsonb_agg(jsonb_build_object(
                    'id', m.id,
                    'media_type', m.media_type::text,
                    'tmdb_id', m.tmdb_id,
                    'imdb_id', m.imdb_id,
                    'release_date', m.release_date,
                    'poster_path', m.poster_path,
                    'backdrop_path', m.backdrop_path,
                    'tmdb_data', (
                        SELECT jsonb_object_agg(kv.key, kv.value)
                        FROM jsonb_each(CASE WHEN jsonb_typeof(m.tmdb_data) = 'object' THEN m.tmdb_data ELSE '{{}}'::jsonb END) AS kv(key, value)
                        WHERE kv.key IN ('external_ids', 'imdb_id', '_anylist_backdrop', '_anylist_images', '_anylist_artwork_preview')
                    ),
                    'favorite', (mf.media_id IS NOT NULL),
                    'desired', CASE WHEN lib.available THEN coalesce(
                        sli.desired,
                        EXISTS (
                            SELECT 1 FROM collections col
                            JOIN collection_files cf ON cf.collection_id = col.id
                            WHERE col.user_id = {viewer_id_sql} AND col.media_id = m.id
                              AND cf.source IN ('stremio', 'nuvio') AND cf.connection_id IS NOT NULL
                        )
                    ) ELSE false END,
                    'entry', CASE WHEN te.id IS NOT NULL THEN jsonb_build_object(
                        'status', te.status,
                        'progress', te.progress,
                        'manual_score', te.manual_score,
                        'rating_mode', te.rating_mode,
                        'season_scores', te.season_scores,
                        'favorite', te.favorite,
                        'start_date', te.start_date,
                        'finish_date', te.finish_date,
                        'rewatch_count', te.rewatch_count,
                        'notes', te.notes
                    ) END
                ) ORDER BY m.id)
                FROM matched_ids mi
                JOIN media m ON m.id = mi.id
                CROSS JOIN lib
                LEFT JOIN tracked_entries te ON te.user_id = {viewer_id_sql} AND te.media_id = m.id
                LEFT JOIN media_favorites mf ON mf.user_id = {viewer_id_sql} AND mf.media_id = m.id
                LEFT JOIN streaming_library_intents sli ON lib.available AND sli.user_id = {viewer_id_sql} AND sli.media_id = m.id
            ), '[]'::jsonb)
        ) AS overlay
    """).columns(column('overlay', JSONB)).scalar_subquery()


def _viewer_overlay_from_ids_subquery(viewer_id_sql: str):
    """Co-load viewer membership and card editor state using pre-extracted ID arrays (zero JSONB detoast)."""
    return text(f"""
        WITH matched_ids AS (
            SELECT m.id
            FROM media m
            WHERE m.id = ANY(CAST(:overlay_media_ids AS integer[]))
            UNION
            SELECT m.id
            FROM media m
            WHERE m.media_type = 'movie'::mediatype AND m.tmdb_id = ANY(CAST(:overlay_movie_tmdbs AS integer[]))
            UNION
            SELECT m.id
            FROM media m
            WHERE m.media_type = 'series'::mediatype AND m.tmdb_id = ANY(CAST(:overlay_series_tmdbs AS integer[]))
        ), lib AS (
            SELECT EXISTS (
                SELECT 1 FROM media_server_connections msc
                WHERE msc.user_id = {viewer_id_sql} AND msc.type IN ('stremio', 'nuvio')
            ) AS available
        )
        SELECT jsonb_build_object(
            'available', (SELECT available FROM lib),
            'rows', coalesce((
                SELECT jsonb_agg(jsonb_build_object(
                    'id', m.id,
                    'media_type', m.media_type::text,
                    'tmdb_id', m.tmdb_id,
                    'imdb_id', m.imdb_id,
                    'release_date', m.release_date,
                    'poster_path', m.poster_path,
                    'backdrop_path', m.backdrop_path,
                    'tmdb_data', (
                        SELECT jsonb_object_agg(kv.key, kv.value)
                        FROM jsonb_each(CASE WHEN jsonb_typeof(m.tmdb_data) = 'object' THEN m.tmdb_data ELSE '{{}}'::jsonb END) AS kv(key, value)
                        WHERE kv.key IN ('external_ids', 'imdb_id', '_anylist_backdrop', '_anylist_images', '_anylist_artwork_preview')
                    ),
                    'favorite', (mf.media_id IS NOT NULL),
                    'desired', CASE WHEN lib.available THEN coalesce(
                        sli.desired,
                        EXISTS (
                            SELECT 1 FROM collections col
                            JOIN collection_files cf ON cf.collection_id = col.id
                            WHERE col.user_id = {viewer_id_sql} AND col.media_id = m.id
                              AND cf.source IN ('stremio', 'nuvio') AND cf.connection_id IS NOT NULL
                        )
                    ) ELSE false END,
                    'entry', CASE WHEN te.id IS NOT NULL THEN jsonb_build_object(
                        'status', te.status,
                        'progress', te.progress,
                        'manual_score', te.manual_score,
                        'rating_mode', te.rating_mode,
                        'season_scores', te.season_scores,
                        'favorite', te.favorite,
                        'start_date', te.start_date,
                        'finish_date', te.finish_date,
                        'rewatch_count', te.rewatch_count,
                        'notes', te.notes
                    ) END
                ) ORDER BY m.id)
                FROM matched_ids mi
                JOIN media m ON m.id = mi.id
                CROSS JOIN lib
                LEFT JOIN tracked_entries te ON te.user_id = {viewer_id_sql} AND te.media_id = m.id
                LEFT JOIN media_favorites mf ON mf.user_id = {viewer_id_sql} AND mf.media_id = m.id
                LEFT JOIN streaming_library_intents sli ON lib.available AND sli.user_id = {viewer_id_sql} AND sli.media_id = m.id
            ), '[]'::jsonb)
        ) AS overlay
    """).bindparams(
        bindparam('overlay_media_ids', type_=ARRAY(Integer)),
        bindparam('overlay_movie_tmdbs', type_=ARRAY(Integer)),
        bindparam('overlay_series_tmdbs', type_=ARRAY(Integer)),
    ).columns(column('overlay', JSONB)).scalar_subquery()


@lru_cache(maxsize=128)
def read_statement(kind, key_namespace, *, role, include_studio_pages, include_tab_snapshot, signed_in, include_games,
                   check_membership=False, include_viewer_overlay=False, slice_studio_page1=False,
                   allow_stale=False, skip_career_doc=False):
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
    prefs = UserProfileData
    settings = GlobalSettings
    counts = ContributorSearch
    selected = role if kind == 'person' else kind

    if skip_career_doc:
        fields: list = ['ram_hit', literal(True)]
        if kind == 'studio':
            fields.extend(('profile', ContributorEvidence.payload['company_profile']))
        if check_membership:
            current_membership = screen_membership.is_current(bindparam('viewer_id', type_=BigInteger),
                settings.show_anime, bindparam('membership_revision', type_=String))
            fields.extend(('membership_current', current_membership))
        elif signed_in and not include_studio_pages:
            from core.tracking_editor import editor_library_available

            library_available = editor_library_available(bindparam('viewer_id', type_=BigInteger))
            fields.extend(('unbound_library_available', case((bindparam('ram_need_lib', type_=Boolean), library_available))))
        if include_tab_snapshot and kind in ('studio', 'person'):
            from core.contributor_availability import STUDIO_TAB_SNAPSHOT, TAB_SNAPSHOT
            schema = STUDIO_TAB_SNAPSHOT if kind == 'studio' else TAB_SNAPSHOT
            external_id = cast(entity_id, String)
            if kind == 'studio':
                external_id = case((entity_id.is_not(None), func.concat('catalogue:', entity_id)),
                                   else_=func.concat('tmdb:', native))
            tabs = select(MetadataSnapshot.payload).where(MetadataSnapshot.provider == 'anylist',
                MetadataSnapshot.kind == schema, MetadataSnapshot.external_id == external_id).correlate(binding).scalar_subquery()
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
            fields.extend(('tabs', tabs, 'provider_tabs', domains))
            if include_games:
                fields.extend(('game_tabs', game_tab_evidence(kind, entity_id, now)))
        if signed_in and include_viewer_overlay:
            fields.extend(('viewer_overlay', _viewer_overlay_from_ids_subquery(':viewer_id')))
        valid_cond = (
            (binding.c.document_identity == bindparam('cached_doc_identity', type_=String))
            & (func.coalesce(settings.show_anime, True) == bindparam('cached_show_anime', type_=Boolean))
        )
        if kind != 'studio':
            valid_cond = valid_cond & cast(native, String).is_not_distinct_from(bindparam('cached_person_native', type_=String))
        result = case((valid_cond, func.jsonb_build_object(*fields, type_=JSONB)))
        statement = (
            select(*contributor_binding_columns(binding), result, ContributorEvidence.expires_at, ContributorEvidence.next_attempt_at,
                ContributorEvidence.attempts, ContributorEvidence.requested_by,
                settings.show_anime, prefs.minimum_movie_runtime, prefs.excluded_categories,
                counts.game_actor_count, counts.game_staff_count, ContributorEvidence.native_id.is_not(None))
            .select_from(binding)
            .outerjoin(CatalogueEntity, CatalogueEntity.id == entity_id)
            .outerjoin(ContributorEvidence, observation(kind, native))
            .outerjoin(settings, settings.id == 1)
            .outerjoin(prefs, prefs.user_id == bindparam('viewer_id', type_=BigInteger) if signed_in else false())
            .outerjoin(counts, counts.entity_id == entity_id if kind == 'person' or include_tab_snapshot and include_games else false())
        )
        return statement

    current = _career_document_lateral(
        namespace, 'career_binding.document_identity', include_timeline=include_studio_pages, allow_stale=allow_stale,
    )
    content = current.c.career
    use_studio_slice = bool(slice_studio_page1 and kind == 'studio' and include_studio_pages)
    studio_slice = _studio_page1_lateral(signed_in=signed_in, user_id_sql=':viewer_id') if use_studio_slice else None
    # Read the profile's soft expiry without loading the upstream payload.
    views = content['views']
    if selected:
        views = func.jsonb_build_object(selected, views[selected], type_=JSONB)
    if studio_slice is not None:
        views = case(
            (studio_slice.c.slice.is_not(None),
             func.jsonb_build_object('studio', func.jsonb_build_object('works', studio_slice.c.slice['works']), type_=JSONB)),
            else_=views,
        )
    fields = [
        'views', views, 'counts', content['counts'], 'profile', page_profile(kind, content), 'legacy', content['legacy'],
        'doc_stale', current.c.stale, 'doc_revision', current.c.revision, 'doc_identity', binding.c.document_identity,
        'show_anime', content['show_anime'],
    ]
    if kind != 'studio':
        fields.extend(('person_native', content['person_native']))
    if studio_slice is not None:
        fields.extend(('studio_slice', studio_slice.c.slice))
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
    if include_tab_snapshot and kind in ('studio', 'person'):
        from core.contributor_availability import STUDIO_TAB_SNAPSHOT, TAB_SNAPSHOT
        schema = STUDIO_TAB_SNAPSHOT if kind == 'studio' else TAB_SNAPSHOT
        external_id = cast(entity_id, String)
        if kind == 'studio':
            external_id = case((entity_id.is_not(None), func.concat('catalogue:', entity_id)),
                               else_=func.concat('tmdb:', native))
        tabs = select(MetadataSnapshot.payload).where(MetadataSnapshot.provider == 'anylist',
            MetadataSnapshot.kind == schema, MetadataSnapshot.external_id == external_id).correlate(binding).scalar_subquery()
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
        fields.extend(('tabs', tabs, 'local_tabs', content['local_tabs'], 'provider_tabs', domains))
        if include_games:
            fields.extend(('game_tabs', game_tab_evidence(kind, entity_id, now)))
    timeline_pages = None
    if include_studio_pages:
        slots = func.unnest(bindparam('timeline_slots', type_=ARRAY(String))).column_valued('timeline_slot')
        slot_value = current.c.timeline[slots]
        timeline_pages = select(
            func.jsonb_object_agg(slots, slot_value).label('pages')
        ).where(current.c.timeline.is_not(None), slot_value.is_not(None)).offset(0).correlate(current).lateral('career_timeline_pages')
        excludes_awards = func.coalesce(prefs.excluded_categories, literal(default_excluded_categories(), JSONB)
                                        ).op('@>', return_type=Boolean)(literal([AWARDS_SHOW], JSONB))
        fields.extend((
            'timeline', timeline_pages.c.pages,
            'timeline_awards', case((excludes_awards & timeline_pages.c.pages.is_not(None), _timeline_awards_subquery()))))
    if signed_in and include_viewer_overlay:
        overlay_sub = _viewer_overlay_subquery(':viewer_id', include_timeline=include_studio_pages, use_studio_slice=use_studio_slice)
        fields.extend(('viewer_overlay', overlay_sub))
    result = func.jsonb_build_object(*fields, type_=JSONB)
    result = case((
        current_career(content, kind, native),
        case((content['local_tabs'].is_not(None) & (content['show_anime'].as_boolean() == func.coalesce(settings.show_anime, True)),
              result)),
    ))
    statement = select(*contributor_binding_columns(binding), result, ContributorEvidence.expires_at, ContributorEvidence.next_attempt_at,
        ContributorEvidence.attempts, ContributorEvidence.requested_by,
        settings.show_anime, prefs.minimum_movie_runtime, prefs.excluded_categories,
        counts.game_actor_count, counts.game_staff_count, ContributorEvidence.native_id.is_not(None)).select_from(binding
        ).outerjoin(CatalogueEntity, CatalogueEntity.id == entity_id
        ).outerjoin(current, true())
    if timeline_pages is not None:
        statement = statement.outerjoin(timeline_pages, true())
    statement = (statement
        .outerjoin(ContributorEvidence, observation(kind, native))
        .outerjoin(settings, settings.id == 1)
        .outerjoin(prefs, prefs.user_id == bindparam('viewer_id', type_=BigInteger) if signed_in else false())
        .outerjoin(counts, counts.entity_id == entity_id if kind == 'person' or include_tab_snapshot and include_games else false()))
    if studio_slice is not None:
        statement = statement.outerjoin(studio_slice, timeline_pages.c.pages.is_not(None))
    return statement


def _ram_needs_lib(cached_career: dict, kind: str, role: str | None) -> bool:
    selected = role if kind == 'person' else kind
    empty_lists = cached_career.get('membership_empty') or {}
    counts = cached_career.get('counts') or {}
    if selected:
        empty = bool(empty_lists.get(selected))
        has_works = int(counts.get(selected) or 0) > 0
    else:
        empty = bool(empty_lists.get('actor') and empty_lists.get('staff'))
        has_works = (int(counts.get('actor') or 0) + int(counts.get('staff') or 0)) > 0
    return empty and has_works


async def read(db, kind, route_key, viewer, *, role, studio_pages=(), include_tab_snapshot=False,
               membership_revision=None, include_viewer_overlay=False, slice_studio_page1=False,
               media_type='all'):
    from core.contributor_details import contributor_route_key
    from core.game_access import allowed

    namespace, raw_id, native = contributor_route_key(kind, route_key)
    allow_stale = _career_swr_enabled()
    use_overlay = bool(include_viewer_overlay and viewer is not None)
    ram_hit = ram_cached_career(db, kind, namespace, raw_id, native, include_studio_pages=bool(studio_pages))
    if ram_hit is not None:
        doc_identity, cached_payload, cached_stale = ram_hit
        cached_career = cached_payload['career']
        ram_stmt = read_statement(
            kind, namespace, role=role, include_studio_pages=bool(studio_pages),
            include_tab_snapshot=include_tab_snapshot, signed_in=viewer is not None, include_games=allowed(viewer),
            check_membership=membership_revision is not None,
            include_viewer_overlay=use_overlay, slice_studio_page1=False,
            allow_stale=allow_stale, skip_career_doc=True,
        )
        ram_params = {
            'route_key': raw_id, 'route_native': native, 'observed_at': evidence.now(),
            'viewer_id': viewer.id if viewer else None, 'membership_revision': membership_revision,
            'cached_doc_identity': doc_identity,
            'cached_show_anime': bool(cached_career.get('show_anime', True)),
        }
        if kind != 'studio':
            pn = cached_career.get('person_native')
            ram_params['cached_person_native'] = str(pn) if pn is not None else None
        if viewer is not None and not studio_pages and membership_revision is None:
            ram_params['ram_need_lib'] = _ram_needs_lib(cached_career, kind, role)
        if use_overlay:
            m_ids, mv_tmdbs, sr_tmdbs = extract_overlay_ids(cached_career, role if kind == 'person' else None)
            ram_params['overlay_media_ids'] = m_ids
            ram_params['overlay_movie_tmdbs'] = mv_tmdbs
            ram_params['overlay_series_tmdbs'] = sr_tmdbs
        row = (await db.execute(ram_stmt, ram_params)).one_or_none()
        if row is None:
            return None, None, False
        entity, r_native, identities, *prepared, observed = row
        if prepared[0] is not None:
            prepared[0] = _hydrate_ram_career(prepared[0], cached_payload, cached_stale, kind=kind, role=role)
            return ((entity, r_native, [SimpleNamespace(**identity) for identity in identities or ()]),
                    prepared, observed)

    statement = read_statement(kind, namespace, role=role, include_studio_pages=bool(studio_pages),
        include_tab_snapshot=include_tab_snapshot, signed_in=viewer is not None, include_games=allowed(viewer),
        check_membership=membership_revision is not None,
        include_viewer_overlay=use_overlay,
        slice_studio_page1=bool(slice_studio_page1 and kind == 'studio' and studio_pages),
        allow_stale=allow_stale, skip_career_doc=False)
    params = {'route_key': raw_id, 'route_native': native, 'observed_at': evidence.now(),
        'timeline_slots': studio_pages, 'viewer_id': viewer.id if viewer else None,
        'membership_revision': membership_revision}
    if slice_studio_page1 and kind == 'studio' and studio_pages:
        params['contrib_media_type'] = media_type
    row = (await db.execute(statement, params)).one_or_none()
    if row is None:
        return None, None, False
    entity, native, identities, *prepared, observed = row
    if prepared[0] is not None and role is None and not prepared[0].get('studio_slice'):
        career_data = prepared[0]
        _populate_career_ram(
            db, kind, career_data.get('doc_identity'), entity.id if entity else None,
            career_data, career_data.get('doc_revision'), bool(career_data.get('doc_stale')),
            timeline=career_data.get('timeline'),
        )
    return ((entity, native, [SimpleNamespace(**identity) for identity in identities or ()]),
            prepared if prepared[0] is not None else None, observed)


def attach_contributor_read(query, kind: str, route_key: str | None, viewer_id, *, role, studio_pages,
                            include_tab_snapshot: bool, check_screen_pref: bool,
                            key_namespace: str | None = None, include_studio_pages: bool | None = None,
                            slice_studio_page1: bool = False, allow_stale: bool = False,
                            skip_career_doc: bool = False):
    """Attach a warm push-invalidated contributor career + viewer overlay onto an outer viewer-context query."""
    from core.contributor_details import contributor_binding, contributor_binding_columns, contributor_route_key
    from models import TrackingPreferences, User, UserSettings

    is_parameterized = route_key is None
    if is_parameterized:
        assert key_namespace in ('catalogue', 'tmdb')
        route_key_expr = bindparam('contrib_route_key', type_=BigInteger if key_namespace == 'catalogue' else String)
        route_native_expr = bindparam('contrib_route_native', type_=BigInteger)
        now_expr = bindparam('contrib_now', type_=DateTime)
        use_studio_pages = bool(include_studio_pages)
        slots_expr = bindparam('contrib_timeline_slots', type_=ARRAY(String))
    else:
        key_namespace, raw_id, route_native = contributor_route_key(kind, route_key)
        route_key_expr = literal(raw_id, type_=BigInteger if key_namespace == 'catalogue' else String)
        route_native_expr = literal(route_native, type_=BigInteger)
        now_expr = literal(evidence.now(), type_=DateTime)
        use_studio_pages = bool(studio_pages)
        slots_expr = literal(list(studio_pages), type_=ARRAY(String))
    use_studio_slice = bool(slice_studio_page1 and kind == 'studio' and use_studio_pages and is_parameterized and not skip_career_doc)

    want_screen = ~(
        (func.coalesce(User.is_admin, false()) | func.coalesce(User.games_access, false()))
        & (TrackingPreferences.show_movies_series.is_(False))
        & (TrackingPreferences.show_games.is_(True))
    ) if check_screen_pref else true()

    resolved = contributor_binding(kind, key_namespace, route_key_expr, route_native_expr)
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
    games_allowed = func.coalesce(User.is_admin, false()) | func.coalesce(User.games_access, false())
    counts = ContributorSearch

    if skip_career_doc:
        fields: list = ['ram_hit', literal(True)]
        if kind == 'studio':
            fields.extend(('profile', ContributorEvidence.payload['company_profile']))
        if not use_studio_pages:
            from core.tracking_editor import editor_library_available

            library_available = editor_library_available(viewer_id)
            fields.extend(('unbound_library_available', case((bindparam('ram_need_lib', type_=Boolean), library_available))))
        if include_tab_snapshot and kind in ('studio', 'person'):
            from core.contributor_availability import STUDIO_TAB_SNAPSHOT, TAB_SNAPSHOT

            schema = STUDIO_TAB_SNAPSHOT if kind == 'studio' else TAB_SNAPSHOT
            external_id = cast(entity_id, String)
            if kind == 'studio':
                external_id = case((entity_id.is_not(None), func.concat('catalogue:', entity_id)),
                                   else_=func.concat('tmdb:', native))
            tabs = select(MetadataSnapshot.payload).where(
                MetadataSnapshot.provider == 'anylist',
                MetadataSnapshot.kind == schema, MetadataSnapshot.external_id == external_id,
            ).correlate(binding).scalar_subquery()
            provider = aliased(ContributorEvidence)
            if kind == 'studio':
                company_filter = case((native.in_(tuple(GROUPS)), func.to_jsonb(studio_companies_expression(native))),
                                      else_=func.to_jsonb(native))
                summary = and_(provider.kind == 'studio', provider.native_id == native, provider.config ==
                               func.jsonb_build_object('version', 1, 'scope', 'domain_availability', 'companies', company_filter))
            else:
                provider_key, _ = evidence.evidence_key('person', None, {}, True)
                summary = and_(provider.kind == provider_key[0], provider.native_id == native, provider.variant == provider_key[2])
            domains = select(provider.payload['domain_availability']).where(
                summary, provider.expires_at > now_expr, provider.attempts == 0,
                provider.next_attempt_at.is_(None), or_(provider.lease_until.is_(None), provider.lease_until <= now_expr),
            ).correlate(binding).scalar_subquery()
            game_tabs = case((games_allowed, game_tab_evidence(kind, entity_id, now_expr)))
            fields.extend(('tabs', tabs, 'provider_tabs', domains, 'game_tabs', game_tabs))
        fields.extend(('viewer_overlay', _viewer_overlay_from_ids_subquery('users.id')))
        valid_cond = (
            (binding.c.document_identity == bindparam('cached_doc_identity', type_=String))
            & (func.coalesce(GlobalSettings.show_anime, True) == bindparam('cached_show_anime', type_=Boolean))
        )
        if kind != 'studio':
            valid_cond = valid_cond & cast(native, String).is_not_distinct_from(bindparam('cached_person_native', type_=String))
        result = case((valid_cond, func.jsonb_build_object(*fields, type_=JSONB)))
        query = (
            query.outerjoin(binding, want_screen)
            .outerjoin(CatalogueEntity, CatalogueEntity.id == entity_id)
            .outerjoin(ContributorEvidence, observation(kind, native))
            .outerjoin(counts, (counts.entity_id == entity_id) & (true() if kind == 'person' else (literal(include_tab_snapshot) & games_allowed)))
            .add_columns(
                *contributor_binding_columns(binding),
                result.label('contrib_career'),
                ContributorEvidence.expires_at.label('contrib_expires_at'),
                ContributorEvidence.next_attempt_at.label('contrib_next_attempt_at'),
                ContributorEvidence.attempts.label('contrib_attempts'),
                ContributorEvidence.requested_by.label('contrib_requested_by'),
                GlobalSettings.show_anime.label('contrib_show_anime'),
                UserProfileData.minimum_movie_runtime.label('contrib_min_runtime'),
                UserProfileData.excluded_categories.label('contrib_excluded_categories'),
                counts.game_actor_count.label('contrib_game_actor_count'),
                counts.game_staff_count.label('contrib_game_staff_count'),
                ContributorEvidence.native_id.is_not(None).label('contrib_observed'),
                (binding.c.entity_id.is_not(None) | binding.c.native.is_not(None)).label('contrib_found'),
                UserSettings.tmdb_api_key.label('contrib_user_tmdb_key'),
                GlobalSettings.tmdb_api_key.label('contrib_global_tmdb_key'),
            )
        )
        names = [
            'entity', 'native', 'identities', 'career', 'expires', 'scheduled', 'attempts',
            'requested_by', 'show_anime', 'runtime', 'categories', 'game_actor', 'game_staff',
            'observed', 'found', 'user_tmdb_key', 'global_tmdb_key',
        ]
        return query, names

    current = _career_document_lateral(
        namespace, 'career_binding.document_identity', include_timeline=use_studio_pages, allow_stale=allow_stale,
    )
    content = current.c.career
    selected = role if kind == 'person' else kind
    studio_slice = _studio_page1_lateral() if use_studio_slice else None
    views = content['views']
    if selected:
        views = func.jsonb_build_object(selected, views[selected], type_=JSONB)
    if studio_slice is not None:
        views = case(
            (studio_slice.c.slice.is_not(None),
             func.jsonb_build_object('studio', func.jsonb_build_object('works', studio_slice.c.slice['works']), type_=JSONB)),
            else_=views,
        )
    fields = [
        'views', views, 'counts', content['counts'], 'profile', page_profile(kind, content), 'legacy', content['legacy'],
        'doc_stale', current.c.stale, 'doc_revision', current.c.revision, 'doc_identity', binding.c.document_identity,
        'show_anime', content['show_anime'],
    ]
    if kind != 'studio':
        fields.extend(('person_native', content['person_native']))
    if studio_slice is not None:
        fields.extend(('studio_slice', studio_slice.c.slice))
    if not use_studio_pages:
        from core.tracking_editor import editor_library_available

        empty_lists = content['membership_empty']
        empty = empty_lists[selected].as_boolean() if selected else empty_lists.contains({'actor': True, 'staff': True})
        has_works = (content['counts'][selected].as_integer() > 0) if selected else (
            (content['counts']['actor'].as_integer() + content['counts']['staff'].as_integer()) > 0)
        library_available = editor_library_available(viewer_id)
        fields.extend((
            'membership_unbound', content['membership_unbound'], 'membership_empty', empty_lists,
            'unbound_library_available', case((empty & has_works, library_available))))
    if include_tab_snapshot and kind in ('studio', 'person'):
        from core.contributor_availability import STUDIO_TAB_SNAPSHOT, TAB_SNAPSHOT

        schema = STUDIO_TAB_SNAPSHOT if kind == 'studio' else TAB_SNAPSHOT
        external_id = cast(entity_id, String)
        if kind == 'studio':
            external_id = case((entity_id.is_not(None), func.concat('catalogue:', entity_id)),
                               else_=func.concat('tmdb:', native))
        tabs = select(MetadataSnapshot.payload).where(
            MetadataSnapshot.provider == 'anylist',
            MetadataSnapshot.kind == schema, MetadataSnapshot.external_id == external_id,
        ).correlate(binding).scalar_subquery()
        provider = aliased(ContributorEvidence)
        if kind == 'studio':
            company_filter = case((native.in_(tuple(GROUPS)), func.to_jsonb(studio_companies_expression(native))),
                                  else_=func.to_jsonb(native))
            summary = and_(provider.kind == 'studio', provider.native_id == native, provider.config ==
                           func.jsonb_build_object('version', 1, 'scope', 'domain_availability', 'companies', company_filter))
        else:
            provider_key, _ = evidence.evidence_key('person', None, {}, True)
            summary = and_(provider.kind == provider_key[0], provider.native_id == native, provider.variant == provider_key[2])
        domains = select(provider.payload['domain_availability']).where(
            summary, provider.expires_at > now_expr, provider.attempts == 0,
            provider.next_attempt_at.is_(None), or_(provider.lease_until.is_(None), provider.lease_until <= now_expr),
        ).correlate(binding).scalar_subquery()
        game_tabs = case((games_allowed, game_tab_evidence(kind, entity_id, now_expr)))
        fields.extend(('tabs', tabs, 'local_tabs', content['local_tabs'], 'provider_tabs', domains, 'game_tabs', game_tabs))
    timeline_pages = None
    if use_studio_pages:
        slots = func.unnest(slots_expr).column_valued('timeline_slot')
        slot_value = current.c.timeline[slots]
        timeline_pages = select(
            func.jsonb_object_agg(slots, slot_value).label('pages')
        ).where(current.c.timeline.is_not(None), slot_value.is_not(None)).offset(0).correlate(current).lateral('career_timeline_pages')
        excludes_awards = func.coalesce(UserProfileData.excluded_categories, literal(default_excluded_categories(), JSONB)
                                        ).op('@>', return_type=Boolean)(literal([AWARDS_SHOW], JSONB))
        fields.extend((
            'timeline', timeline_pages.c.pages,
            'timeline_awards', case((excludes_awards & timeline_pages.c.pages.is_not(None), _timeline_awards_subquery()))))
    overlay_sub = _viewer_overlay_subquery('users.id', include_timeline=use_studio_pages, use_studio_slice=use_studio_slice)
    fields.extend(('viewer_overlay', overlay_sub))
    result = func.jsonb_build_object(*fields, type_=JSONB)
    result = case((
        current_career(content, kind, native),
        case((content['local_tabs'].is_not(None) & (content['show_anime'].as_boolean() == func.coalesce(GlobalSettings.show_anime, True)),
              result)),
    ))
    query = (
        query.outerjoin(binding, want_screen)
        .outerjoin(CatalogueEntity, CatalogueEntity.id == entity_id)
        .outerjoin(current, entity_id.is_not(None) | native.is_not(None))
    )
    if timeline_pages is not None:
        query = query.outerjoin(timeline_pages, current.c.timeline.is_not(None))
    if studio_slice is not None:
        query = query.outerjoin(studio_slice, timeline_pages.c.pages.is_not(None))
    query = (
        query.outerjoin(ContributorEvidence, observation(kind, native))
        .outerjoin(counts, (counts.entity_id == entity_id) & (true() if kind == 'person' else (literal(include_tab_snapshot) & games_allowed)))
        .add_columns(
            *contributor_binding_columns(binding),
            result.label('contrib_career'),
            ContributorEvidence.expires_at.label('contrib_expires_at'),
            ContributorEvidence.next_attempt_at.label('contrib_next_attempt_at'),
            ContributorEvidence.attempts.label('contrib_attempts'),
            ContributorEvidence.requested_by.label('contrib_requested_by'),
            GlobalSettings.show_anime.label('contrib_show_anime'),
            UserProfileData.minimum_movie_runtime.label('contrib_min_runtime'),
            UserProfileData.excluded_categories.label('contrib_excluded_categories'),
            counts.game_actor_count.label('contrib_game_actor_count'),
            counts.game_staff_count.label('contrib_game_staff_count'),
            ContributorEvidence.native_id.is_not(None).label('contrib_observed'),
            (binding.c.entity_id.is_not(None) | binding.c.native.is_not(None)).label('contrib_found'),
            UserSettings.tmdb_api_key.label('contrib_user_tmdb_key'),
            GlobalSettings.tmdb_api_key.label('contrib_global_tmdb_key'),
        )
    )
    names = [
        'entity', 'native', 'identities', 'career', 'expires', 'scheduled', 'attempts',
        'requested_by', 'show_anime', 'runtime', 'categories', 'game_actor', 'game_staff',
        'observed', 'found', 'user_tmdb_key', 'global_tmdb_key',
    ]
    return query, names


def unpack_attached_contributor(values, names, *, db=None, kind: str | None = None, role: str | None = None, ram_hit=None):
    from core.config import settings

    mapping = dict(zip(names, values))
    tmdb_key = mapping.get('user_tmdb_key') or mapping.get('global_tmdb_key') or getattr(settings, 'tmdb_api_key', None) or None
    if not mapping.get('found'):
        return (None, None, False), tmdb_key
    entity = mapping['entity']
    native = mapping['native']
    identities = [SimpleNamespace(**identity) for identity in mapping.get('identities') or ()]
    career_data = mapping.get('career')
    if career_data is not None:
        if ram_hit is not None and career_data.get('ram_hit'):
            _doc_identity, cached_payload, cached_stale = ram_hit
            career_data = _hydrate_ram_career(career_data, cached_payload, cached_stale, kind=kind or 'person', role=role)
        elif db is not None and kind is not None and role is None and not career_data.get('studio_slice'):
            _populate_career_ram(
                db, kind, career_data.get('doc_identity'), entity.id if entity else None,
                career_data, career_data.get('doc_revision'), bool(career_data.get('doc_stale')),
                timeline=career_data.get('timeline'),
            )
    prepared = (
        [career_data, mapping['expires'], mapping['scheduled'], mapping['attempts'],
         mapping['requested_by'], mapping['show_anime'], mapping['runtime'], mapping['categories'],
         mapping['game_actor'], mapping['game_staff']]
        if career_data is not None else None
    )
    return ((entity, native, identities), prepared, bool(mapping.get('observed'))), tmdb_key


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
            captured_identities: set[tuple[str, int]] = set()
            captured_links: set[int] = set()
            local = await known_works(conn, entity, native, 'studio' if studio else 'person', None,
                                      canonical_facts=canonical, captured_media=captured,
                                      captured_identities=captured_identities, captured_links=captured_links)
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
            refs.update(captured_identities)
            normalized_refs = sorted({
                (namespace if '.' in namespace else f'tmdb.{namespace}', int(identifier))
                for namespace, identifier in refs
            })
            references = {'canonical': sorted(ids), 'media': sorted(captured), 'titles': [
                {'namespace': namespace, 'external_id': str(identifier)}
                for namespace, identifier in normalized_refs]}
            extra_entities = set()
            if normalized_refs:
                title_pairs = [(ns, str(ext)) for ns, ext in normalized_refs]
                extra_entities = set(await conn.scalars(
                    select(CatalogueIdentity.entity_id).where(
                        tuple_(CatalogueIdentity.namespace, CatalogueIdentity.external_id).in_(title_pairs)
                    )
                ))
            link_media_ids = captured_links
            media_predicates = []
            if known_ids := captured | link_media_ids:
                media_predicates.append(Media.id.in_(known_ids))
            for provider in ('tmdb', 'tvdb'):
                for media_type in SCREEN_TYPES:
                    ext_ids = [ext for ns, ext in normalized_refs if ns == f'{provider}.{media_type.value}']
                    if ext_ids:
                        media_predicates.append(
                            (Media.media_type == media_type) & (getattr(Media, f'{provider}_id').in_(ext_ids))
                        )
            local_media = (await conn.execute(
                select(Media.id, Media.media_type, Media.tmdb_id).where(or_(*media_predicates))
            )).all() if media_predicates else []
            local_keys = {(m_type.value, m_tmdb) for _, m_type, m_tmdb in local_media
                          if m_type in SCREEN_TYPES and m_tmdb is not None}
            all_media_ids = known_ids | {m_id for m_id, _, _ in local_media}
            work_entities = ids | extra_entities
            sources = {
                inputs._WORK_KINDS,
                *(read_models.Source('screen_contributor', identifier) for identifier in member_ids),
                *(read_models.Source('contributor_work_display', identifier) for identifier in work_entities),
                *(read_models.Source('entity_display', identifier) for identifier in member_ids),
                *(read_models.Source('career_entity_identities', identifier) for identifier in ids),
                *(read_models.Source('entity_link', identifier) for identifier in ids),
                *(read_models.Source('career_work_snapshot', identifier) for identifier in ids | extra_entities),
                *(read_models.Source('media', mid) for mid in all_media_ids),
                *(read_models.Source('media_link', mid) for mid in all_media_ids),
            }
            for ns, identifier in normalized_refs:
                scope_suffix = ns.replace('.', '_')
                sources.add(read_models.Source(f'career_title_id_{scope_suffix}', identifier))
                sources.add(read_models.Source(f'career_media_{scope_suffix}', identifier))
                if ns == 'tmdb.series' and not studio:
                    sources.add(read_models.Source('career_series_season_rev', identifier))
            for nid in native_ids:
                sources.add(read_models.Source('career_legacy_studio' if studio else 'career_legacy_person', nid))
                if studio:
                    sources.add(read_models.Source('career_title_id_tmdb_company', nid))
            if native is not None and not studio:
                # Only person evidence contains career rows. Studio evidence
                # is a separate tab/discovery sample, not the company profile.
                sources.add(read_models.Source('career_evidence_person', native))
                sources.add(read_models.Source('career_person_media', native))
                sources.add(read_models.Source('career_appearances', native))
            dependencies = await read_models.observe_sources(conn, sources)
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
                      'references': references, 'push_version': 1, 'legacy': legacy, 'show_anime': show_anime,
                      'membership_unbound': membership_unbound, 'membership_empty': membership_empty,
                      'profile': {field: profile[field] for field in PROFILE_FIELDS if field in (profile or {})}}
            # A newly bound or corrected TMDB identity changes the evidence
            # dependencies even if no catalogue credit has changed.
            if not studio:
                career['person_native'] = native
            payload = {'works': canonical, 'career': career}
            built_timeline = None
            if studio:
                payload['contributor_ids'] = sorted(member_ids)
                built_timeline = await conn.scalar(_TIMELINE, vars(key))
                if built_timeline:
                    payload['timeline'] = built_timeline
            published = await read_models.publish(conn, key, dependencies, payload)
            published_rev = conn.info.get('_last_published_revision')
        if published and published_rev is not None:
            _populate_career_ram(
                db, kind, key.identity, entity_id, career, published_rev, False, timeline=built_timeline,
            )
        return published
    except SQLAlchemyError as error:
        if isinstance(error, DBAPIError) and getattr(error.orig, 'sqlstate', None) == '40001':
            return False
        log.warning('Screen career publication failed', exc_info=True)
        return False


def legacy_profile(career):
    return SimpleNamespace(**career['legacy']) if career['legacy'] else None
