"""Transactional storage for shared documents derived from local authority."""

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import asdict, dataclass

from sqlalchemy import BigInteger, Boolean, String, bindparam, select, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class DocumentKey:
    namespace: str
    identity: str
    variant: str
    schema_version: int


@dataclass(frozen=True, order=True)
class Source:
    scope: str
    source_id: int


@dataclass(frozen=True)
class SourceRevision:
    revision: int
    deleted: bool = False


@dataclass(frozen=True)
class Document:
    payload: dict
    revision: int
    stale: bool


_OBSERVE = """
    SELECT keys.scope, keys.source_id, coalesce(source.revision, 0) AS revision,
           coalesce(source.deleted, false) AS deleted
    FROM unnest(CAST(:scopes AS text[]), CAST(:source_ids AS bigint[])) AS keys(scope, source_id)
    {join} read_model_source_revisions AS source USING (scope, source_id)
    ORDER BY keys.scope, keys.source_id
"""
_READ_REVISIONS = text(_OBSERVE.format(join='LEFT JOIN')).bindparams(
    bindparam('scopes', type_=ARRAY(String)), bindparam('source_ids', type_=ARRAY(BigInteger))
)
_LOCK_REVISIONS = text(
    _OBSERVE.format(join='JOIN') + ' FOR SHARE OF source'
).bindparams(
    bindparam('scopes', type_=ARRAY(String)), bindparam('source_ids', type_=ARRAY(BigInteger))
)
_REGISTER_SOURCES = text("""
    INSERT INTO read_model_source_revisions (scope, source_id)
    SELECT scope, source_id
    FROM unnest(CAST(:scopes AS text[]), CAST(:source_ids AS bigint[])) AS keys(scope, source_id)
    ORDER BY scope, source_id
    ON CONFLICT (scope, source_id) DO NOTHING
""").bindparams(
    bindparam('scopes', type_=ARRAY(String)), bindparam('source_ids', type_=ARRAY(BigInteger))
)
_PUBLISH = text("""
    INSERT INTO read_model_documents (
        namespace, identity, variant, schema_version, payload, dependencies, stale, deleted
    )
    VALUES (:namespace, :identity, :variant, :schema_version, :payload, :dependencies, false, false)
    ON CONFLICT (namespace, identity, variant, schema_version) DO UPDATE SET
        revision = read_model_documents.revision + 1,
        payload = EXCLUDED.payload,
        dependencies = EXCLUDED.dependencies,
        stale = false,
        deleted = false
    WHERE (read_model_documents.payload, read_model_documents.dependencies)
       IS DISTINCT FROM (EXCLUDED.payload, EXCLUDED.dependencies)
       OR read_model_documents.stale
       OR read_model_documents.deleted
    RETURNING revision
""").bindparams(bindparam('payload', type_=JSONB), bindparam('dependencies', type_=JSONB))
_SYNC_DEPENDENCIES = text("""
    WITH desired AS (
        SELECT scope, source_id
        FROM unnest(CAST(:scopes AS text[]), CAST(:source_ids AS bigint[])) AS keys(scope, source_id)
    ), removed AS (
        DELETE FROM read_model_document_dependencies AS dep
        WHERE (dep.namespace, dep.identity, dep.variant, dep.schema_version)
            = (:namespace, :identity, :variant, :schema_version)
          AND NOT EXISTS (
              SELECT 1 FROM desired d
              WHERE d.scope = dep.scope AND d.source_id = dep.source_id
          )
    )
    INSERT INTO read_model_document_dependencies (
        scope, source_id, namespace, identity, variant, schema_version
    )
    SELECT d.scope, d.source_id, :namespace, :identity, :variant, :schema_version
    FROM desired d
    ON CONFLICT (scope, source_id, namespace, identity, variant, schema_version) DO NOTHING
""").bindparams(
    bindparam('scopes', type_=ARRAY(String)), bindparam('source_ids', type_=ARRAY(BigInteger))
)
_READ_QUERY = """
    SELECT document.payload, document.revision, document.stale, document.variant{extra}
    FROM read_model_documents AS document
    WHERE (document.namespace, document.identity, document.schema_version)
        = (:namespace, {identity}, :schema_version)
      AND NOT document.deleted
"""
_READ_META = text("""
    SELECT document.revision, document.stale
    FROM read_model_documents AS document
    WHERE (document.namespace, document.identity, document.schema_version)
        = (:namespace, :identity, :schema_version)
      AND NOT document.deleted
      AND document.variant = :variant
""")
_READ_VARIANTS_META = text("""
    SELECT document.variant, document.revision, document.stale
    FROM read_model_documents AS document
    WHERE (document.namespace, document.identity, document.schema_version)
        = (:namespace, :identity, :schema_version)
      AND NOT document.deleted
      AND NOT document.stale
      AND document.variant IN :variants
""").bindparams(bindparam('variants', expanding=True))
_READ = text(_READ_QUERY.format(identity=':identity', extra='') + ' AND document.variant = :variant')
_READ_WITH_DEPENDENCIES = text(_READ_QUERY.format(identity=':identity', extra=', document.dependencies') + ' AND document.variant = :variant')
_READ_VARIANTS = text(_READ_QUERY.format(identity=':identity', extra='') + ' AND NOT document.stale AND document.variant IN :variants').bindparams(
    bindparam('variants', expanding=True))


def _source_arrays(ordered_sources: list[Source]) -> dict[str, list]:
    return {
        'scopes': [s.scope for s in ordered_sources],
        'source_ids': [s.source_id for s in ordered_sources],
    }


async def observe_sources(db: AsyncSession, sources: Iterable[Source]) -> dict[Source, SourceRevision]:
    """Capture each revision before reading the corresponding projection inputs."""
    ordered = sorted(set(sources))
    if not ordered:
        return {}
    result = await db.execute(_READ_REVISIONS, _source_arrays(ordered))
    return {Source(scope, identifier): SourceRevision(revision, deleted)
            for scope, identifier, revision, deleted in result}


async def lock_sources(db: AsyncSession, expected: Mapping[Source, SourceRevision]) -> bool:
    """Fence a replacement against concurrent source writes until commit."""
    if not expected:
        raise ValueError('A shared document requires an authoritative dependency')
    if any(revision.deleted for revision in expected.values()):
        return False
    ordered = sorted(expected)
    arrays = _source_arrays(ordered)
    # Register untouched pre-migration keys so a concurrent writer and
    # publication always serialize on the same row, even on a first build.
    await db.execute(_REGISTER_SOURCES, arrays)
    current = await db.execute(_LOCK_REVISIONS, arrays)
    revisions = {Source(scope, identifier): SourceRevision(revision, deleted)
                 for scope, identifier, revision, deleted in current}
    return revisions == expected


def encode_dependencies(expected: Mapping[Source, SourceRevision]) -> list[dict]:
    return [{'scope': s.scope, 'source_id': s.source_id, 'revision': expected[s].revision} for s in sorted(expected)]


async def publish(
    db: AsyncSession, key: DocumentKey, expected: Mapping[Source, SourceRevision], payload: dict,
) -> bool:
    """Stage an atomic replacement. The caller owns commit and transaction retries."""
    if not await lock_sources(db, expected):
        return False
    ordered = sorted(expected)
    dependencies = [{'scope': s.scope, 'source_id': s.source_id, 'revision': expected[s].revision} for s in ordered]
    params = asdict(key)
    written = (await db.execute(_PUBLISH, {**params, 'payload': payload, 'dependencies': dependencies})).scalar_one_or_none()
    if written is not None:
        await db.execute(_SYNC_DEPENDENCIES, {**params, **_source_arrays(ordered)})
        db.info['_last_published_revision'] = int(written)
    else:
        db.info.pop('_last_published_revision', None)
    from core import read_model_ram
    read_model_ram.invalidate_document(db, key.namespace, key.identity, key.variant, key.schema_version)
    return True


async def available_document(
    db: AsyncSession, key: DocumentKey, *, authorize: Callable[[], Awaitable[None]],
    enabled: bool, allow_stale: bool = True,
) -> Document | None:
    """Check current access before serving shared data or allowing live fallback."""
    await authorize()
    if not enabled:
        return None
    return await read_document(db, key, allow_stale=allow_stale)


async def is_current(db: AsyncSession, key: DocumentKey) -> bool:
    """Zero-TOAST PK check for builders verifying whether a fresh document already exists."""
    row = (await db.execute(_READ_META, asdict(key))).one_or_none()
    return row is not None and not row.stale


async def read_document(db: AsyncSession, key: DocumentKey, *, allow_stale: bool = True) -> Document | None:
    """Read shared data after access is checked, or from a local builder."""
    from core import read_model_ram, ram_warmer

    params = asdict(key)
    if read_model_ram.enabled():
        ram_warmer.record_touch('read_model', f'{key.namespace}:{key.identity}:{key.variant}:{key.schema_version}')
        fast = read_model_ram.get_fast_document(db, key.namespace, key.identity, key.variant, key.schema_version)
        if fast is not None:
            payload, revision, stale = fast
            if stale and not allow_stale:
                return None
            return Document(payload, revision, stale)
        cached = read_model_ram.get_document_entry(db, key.namespace, key.identity, key.variant, key.schema_version)
        if cached is not None:
            meta = (await db.execute(_READ_META, params)).one_or_none()
            if meta is None:
                read_model_ram.invalidate_document(db, key.namespace, key.identity, key.variant, key.schema_version)
                return None
            if meta.stale and not allow_stale:
                return None
            if int(meta.revision) == int(cached['revision']):
                return Document(cached['payload'], meta.revision, meta.stale)

    row = (await db.execute(_READ, params)).one_or_none()
    if row is None or row.stale and not allow_stale:
        if row is None and read_model_ram.enabled():
            read_model_ram.invalidate_document(db, key.namespace, key.identity, key.variant, key.schema_version)
        return None
    if read_model_ram.enabled():
        read_model_ram.put_document(
            db, key.namespace, key.identity, key.variant, key.schema_version,
            payload=row.payload, revision=row.revision, stale=row.stale,
        )
    return Document(row.payload, row.revision, row.stale)


def current_document(key: DocumentKey, *, include_dependencies: bool = False):
    """Revision-checked document selectable for readers that co-load local inputs."""
    types = dict(payload=JSONB, revision=BigInteger, stale=Boolean)
    if include_dependencies:
        types['dependencies'] = JSONB
    query = _READ_WITH_DEPENDENCIES if include_dependencies else _READ
    # Each document can be a different key in the same outer statement.
    document = query.bindparams(**asdict(key)).unique_params().columns(**types).subquery()
    columns = (document.c.payload, document.c.revision, document.c.dependencies) if include_dependencies else (document.c.payload, document.c.revision)
    return select(*columns).where(document.c.stale.is_(False))


def stale_or_current_document(key: DocumentKey):
    """Non-deleted document selectable for SWR readers that serve stale payloads while rebuilding."""
    types = dict(payload=JSONB, revision=BigInteger, stale=Boolean)
    document = _READ.bindparams(**asdict(key)).unique_params().columns(**types).subquery()
    return select(document.c.payload, document.c.revision, document.c.stale)


def current_profile_document(namespace: str, variant: str, schema_version: int, *,
                             identity_sql: str = 'CAST(users.id AS text)'):
    """Join a revision-checked document to a query whose owner is identified by identity_sql."""
    query = _READ_QUERY.format(identity=identity_sql, extra='')
    return text(query + ' AND NOT document.stale AND document.variant = :variant').bindparams(
        namespace=namespace, variant=variant, schema_version=schema_version,
    ).unique_params().columns(payload=JSONB, revision=BigInteger, stale=Boolean).lateral()


async def read_current_variants(db: AsyncSession, namespace: str, identity: str, schema_version: int,
                                variants: Iterable[str]) -> dict[str, Document]:
    """Load related current documents after the route has checked access."""
    from core import read_model_ram

    variant_tuple = tuple(variants)
    if not variant_tuple:
        return {}
    if read_model_ram.enabled():
        push_docs: dict[str, Document] = {}
        for v in variant_tuple:
            push_hit = read_model_ram.get_push_fresh_document(db, namespace, identity, v, schema_version)
            if push_hit is not None:
                payload, revision, stale = push_hit
                if not stale:
                    push_docs[v] = Document(payload, revision, stale)
        if len(push_docs) == len(variant_tuple):
            return push_docs

        cached_map = {}
        for v in variant_tuple:
            entry = read_model_ram.get_document_entry(db, namespace, identity, v, schema_version)
            if entry is not None:
                cached_map[v] = entry
        if len(cached_map) == len(variant_tuple):
            meta_rows = (await db.execute(_READ_VARIANTS_META, dict(
                namespace=namespace, identity=identity, schema_version=schema_version, variants=variant_tuple,
            ))).all()
            result: dict[str, Document] = {}
            missing_variants: list[str] = []
            for row in meta_rows:
                entry = cached_map.get(row.variant)
                if entry is not None and int(entry['revision']) == int(row.revision):
                    result[row.variant] = Document(entry['payload'], row.revision, row.stale)
                else:
                    missing_variants.append(row.variant)
            if not missing_variants:
                return result
            refreshed = await db.execute(_READ_VARIANTS, dict(
                namespace=namespace, identity=identity, schema_version=schema_version, variants=tuple(missing_variants),
            ))
            for row in refreshed:
                read_model_ram.put_document(
                    db, namespace, identity, row.variant, schema_version,
                    payload=row.payload, revision=row.revision, stale=row.stale,
                )
                result[row.variant] = Document(row.payload, row.revision, row.stale)
            return result

    rows = await db.execute(_READ_VARIANTS, dict(namespace=namespace, identity=identity,
        schema_version=schema_version, variants=variant_tuple))
    docs = {row.variant: Document(row.payload, row.revision, row.stale) for row in rows}
    if read_model_ram.enabled():
        for variant, doc in docs.items():
            read_model_ram.put_document(
                db, namespace, identity, variant, schema_version,
                payload=doc.payload, revision=doc.revision, stale=doc.stale,
            )
    return docs


def current_variants_lateral(namespace: str, identity_sql: str, schema_version: int, variants: Iterable[str]):
    """Co-load current variants using a trusted SQL expression from the outer query."""
    query = _READ_QUERY.format(identity=identity_sql, extra='')
    return text(query + ' AND NOT document.stale AND document.variant IN :variants').bindparams(
        bindparam('variants', expanding=True, value=tuple(variants)), namespace=namespace, schema_version=schema_version,
    ).unique_params().columns(payload=JSONB, revision=BigInteger, stale=Boolean, variant=String).lateral()


def swr_variants_lateral(namespace: str, identity_sql: str, schema_version: int, variants: Iterable[str]):
    """Co-load non-deleted variants (including stale) for SWR readers that rebuild in the background."""
    query = _READ_QUERY.format(identity=identity_sql, extra='')
    return text(query + ' AND document.variant IN :variants').bindparams(
        bindparam('variants', expanding=True, value=tuple(variants)), namespace=namespace, schema_version=schema_version,
    ).unique_params().columns(payload=JSONB, revision=BigInteger, stale=Boolean, variant=String).lateral()
