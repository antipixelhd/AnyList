"""Scheduled public Games browse feeds stored as bounded page documents."""
import hashlib
import time
import uuid
from datetime import datetime, timezone

from sqlalchemy import bindparam, text

from core import read_models

NAMESPACE = 'game_browse_feed'
SCHEMA_VERSION = 1
PAGE_SIZE = 48
MAX_EXTENDED_PAGES = 100
SECTIONS_IDENTITY = 'sections'
SECTIONS_PREVIEW_BUFFER = 24
CATEGORY_ORDER = ('trending', 'most_played', 'sellers', 'newest', 'popular', 'score')
PREPARED_CATEGORIES = frozenset(CATEGORY_ORDER)

_READ_MANIFESTS = text("""
    SELECT document.identity, document.payload
    FROM read_model_documents AS document
    WHERE document.namespace = :namespace
      AND document.identity IN :identities
      AND document.variant = 'manifest'
      AND document.schema_version = :schema_version
      AND NOT document.deleted
""").bindparams(bindparam('identities', expanding=True))


def document_key(category: str, variant: str = 'manifest') -> read_models.DocumentKey:
    return read_models.DocumentKey(NAMESPACE, category, variant, SCHEMA_VERSION)


def page_variant(generation: str, offset: int) -> str:
    return f'g:{generation}:page:{offset}'


def retained_generations(new_generation: str, previous_generation: str | None) -> set[str]:
    return {value for value in (new_generation, previous_generation) if value}


def _source(category: str) -> read_models.Source:
    digest = hashlib.sha256(f'{NAMESPACE}:{category}'.encode()).digest()
    return read_models.Source(NAMESPACE, int.from_bytes(digest[:8], 'big') & 0x7fffffffffffffff)


def _dedupe_rows(rows: list[dict]) -> list[dict]:
    unique: list[dict] = []
    seen_igdb: set[int] = set()
    seen_canonical: set[int] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        igdb_id = row.get('igdb_id')
        if igdb_id in seen_igdb:
            continue
        canonical_id = row.get('canonical_id')
        if canonical_id is not None and canonical_id in seen_canonical:
            continue
        if igdb_id is not None:
            seen_igdb.add(igdb_id)
        if canonical_id is not None:
            seen_canonical.add(canonical_id)
        unique.append(row)
    return unique


async def read_manifest(db, category: str):
    if category not in PREPARED_CATEGORIES:
        return None
    document = await read_models.read_document(db, document_key(category), allow_stale=True)
    return document.payload if document and isinstance(document.payload, dict) else None


async def read_all_manifests(db, categories=CATEGORY_ORDER) -> dict[str, dict]:
    from core import read_model_ram

    valid = tuple(category for category in categories if category in PREPARED_CATEGORIES)
    if not valid:
        return {}
    if read_model_ram.enabled():
        cached: dict[str, dict] = {}
        missing: list[str] = []
        for cat in valid:
            fast = read_model_ram.get_fast_document(db, NAMESPACE, cat, 'manifest', SCHEMA_VERSION)
            if fast is not None and isinstance(fast[0], dict):
                cached[cat] = fast[0]
            else:
                missing.append(cat)
        if not missing:
            return cached
        rows = await db.execute(_READ_MANIFESTS, {
            'namespace': NAMESPACE,
            'identities': tuple(missing),
            'schema_version': SCHEMA_VERSION,
        })
        for identity, payload in rows:
            if isinstance(payload, dict):
                cached[identity] = payload
                read_model_ram.put_document(
                    db, NAMESPACE, identity, 'manifest', SCHEMA_VERSION,
                    payload=payload, revision=1, stale=False,
                )
        return cached
    rows = await db.execute(_READ_MANIFESTS, {
        'namespace': NAMESPACE,
        'identities': valid,
        'schema_version': SCHEMA_VERSION,
    })
    return {identity: payload for identity, payload in rows if isinstance(payload, dict)}


async def read_page(db, category: str, offset: int, generation: str | None = None):
    if category not in PREPARED_CATEGORIES or offset < 0 or offset % PAGE_SIZE:
        return None
    if not generation:
        manifest = await read_manifest(db, category)
        if not manifest:
            return None
        if offset == 0 and isinstance(manifest.get('rows'), list):
            return manifest['rows']
        generation = manifest.get('generation')
    if not generation:
        return None
    document = await read_models.read_document(db, document_key(category, page_variant(generation, offset)), allow_stale=True)
    payload = document.payload if document and isinstance(document.payload, dict) else None
    rows = payload.get('rows') if payload else None
    return rows if isinstance(rows, list) else None


async def read_page_document(db, category: str, offset: int, generation: str | None = None):
    """Read a prepared page with its metadata in one query whenever possible."""
    if category not in PREPARED_CATEGORIES or offset < 0 or offset % PAGE_SIZE:
        return None
    if offset == 0 and not generation:
        manifest = await read_manifest(db, category)
        if not manifest or not isinstance(manifest.get('count'), int) or manifest['count'] <= 0:
            return None
        rows = manifest.get('rows')
        if not isinstance(rows, list):
            rows = await read_page(db, category, 0, manifest.get('generation'))
            if not isinstance(rows, list):
                return None
        return {**manifest, 'rows': rows}
    if not generation:
        return None
    document = await read_models.read_document(db, document_key(category, page_variant(generation, offset)), allow_stale=True)
    payload = document.payload if document and isinstance(document.payload, dict) else None
    if not payload or not isinstance(payload.get('rows'), list):
        return None
    return payload


async def read_sections(db) -> dict | None:
    """Read the combined main Games Browse sections document in one query."""
    document = await read_models.read_document(db, document_key(SECTIONS_IDENTITY), allow_stale=True)
    if not document or not isinstance(document.payload, dict):
        return None
    sections = document.payload.get('sections')
    return document.payload if isinstance(sections, dict) else None


async def publish_sections(db, sections: dict[str, dict]) -> bool:
    """Publish all ready Games Browse shelves into one combined read-model document."""
    cleaned = {}
    for category in CATEGORY_ORDER:
        entry = sections.get(category)
        if not isinstance(entry, dict) or not isinstance(entry.get('rows'), list) or not entry['rows']:
            continue
        cleaned[category] = {
            'rows': _dedupe_rows(entry['rows'])[:SECTIONS_PREVIEW_BUFFER],
            'count': int(entry.get('count') or len(entry['rows'])),
            'source': entry.get('source'),
            'source_at': entry.get('source_at'),
            'published_at': entry.get('published_at'),
            'partial': bool(entry.get('partial')),
            'generation': entry.get('generation'),
        }
    if not cleaned:
        return False
    dependency = _source(SECTIONS_IDENTITY)
    expected = await read_models.observe_sources(db, (dependency,))
    payload = {
        'sections': cleaned,
        'published_at': datetime.now(timezone.utc).isoformat(),
    }
    return await read_models.publish(db, document_key(SECTIONS_IDENTITY), expected, payload)


async def publish(db, category: str, rows: list[dict], *, source: str | None = None,
                  source_at: int | None = None, partial: bool = False,
                  next_cursor: str | None = None, pages_prepared: int | None = None,
                  exhausted: bool | None = None) -> bool:
    if category not in PREPARED_CATEGORIES or not rows:
        return False
    rows = _dedupe_rows(rows)
    if not rows:
        return False
    dependency = _source(category)
    expected = await read_models.observe_sources(db, (dependency,))
    previous = await read_manifest(db, category)
    previous_generation = previous.get('generation') if previous else None
    stamp = datetime.now(timezone.utc).isoformat()
    generation = uuid.uuid4().hex
    computed_pages = pages_prepared if pages_prepared is not None else (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE
    is_exhausted = bool(exhausted) if exhausted is not None else (not next_cursor or computed_pages >= MAX_EXTENDED_PAGES)
    metadata = {
        'generation': generation,
        'source': source or f'prepared Games {category}',
        'source_at': source_at,
        'published_at': stamp,
        'partial': bool(partial),
        'count': len(rows),
        'next_cursor': None if is_exhausted else next_cursor,
        'pages_prepared': min(computed_pages, MAX_EXTENDED_PAGES),
        'exhausted': is_exhausted,
    }
    for offset in range(0, len(rows), PAGE_SIZE):
        payload = {'rows': rows[offset:offset + PAGE_SIZE], **metadata}
        if not await read_models.publish(db, document_key(category, page_variant(generation, offset)), expected, payload):
            return False
    # Inline page 0 inside the manifest so opening any Games Browse tab loads in one read.
    manifest_payload = {**metadata, 'rows': rows[:PAGE_SIZE]}
    published = await read_models.publish(db, document_key(category), expected, manifest_payload)
    if published:
        await db.execute(text("""
            DELETE FROM read_model_documents
            WHERE namespace = :namespace
              AND identity = :identity
              AND schema_version = :schema_version
              AND variant LIKE 'g:%:page:%'
              AND variant NOT LIKE :new_pattern
              AND (CAST(:old_pattern AS text) IS NULL OR variant NOT LIKE CAST(:old_pattern AS text))
        """), {'namespace': NAMESPACE, 'identity': category,
                'schema_version': SCHEMA_VERSION,
                'new_pattern': f'g:{generation}:page:%',
                'old_pattern': f'g:{previous_generation}:page:%' if previous_generation else None})
    return published


async def append_pages(
    db,
    category: str,
    generation: str,
    new_rows: list[dict],
    *,
    next_cursor: str | None = None,
    pages_prepared: int | None = None,
    exhausted: bool = False,
    partial: bool = False,
) -> int:
    """Append newly fetched rows into an existing generation in-place.

    Active viewers stay on the same immutable generation and seamlessly read
    past the old end once the manifest count and new page documents are written.
    """
    if category not in PREPARED_CATEGORIES:
        return 0
    manifest = await read_manifest(db, category)
    if not manifest or manifest.get('generation') != generation:
        return 0
    existing_count = int(manifest.get('count') or 0)
    if existing_count <= 0:
        return 0

    # Dedupe incoming rows against already-published pages in this generation.
    seen_igdb: set[int] = set()
    seen_canonical: set[int] = set()
    last_offset = ((existing_count - 1) // PAGE_SIZE) * PAGE_SIZE
    last_page_rows: list[dict] = []
    for offset in range(0, existing_count, PAGE_SIZE):
        page_rows = manifest.get('rows') if offset == 0 and isinstance(manifest.get('rows'), list) else await read_page(db, category, offset, generation)
        if not isinstance(page_rows, list):
            return 0
        if offset == last_offset:
            last_page_rows = list(page_rows)
        for row in page_rows:
            if not isinstance(row, dict):
                continue
            igdb_id = row.get('igdb_id')
            canonical_id = row.get('canonical_id')
            if igdb_id is not None:
                seen_igdb.add(igdb_id)
            if canonical_id is not None:
                seen_canonical.add(canonical_id)

    added: list[dict] = []
    for row in new_rows:
        if not isinstance(row, dict):
            continue
        igdb_id = row.get('igdb_id')
        canonical_id = row.get('canonical_id')
        if igdb_id in seen_igdb or (canonical_id is not None and canonical_id in seen_canonical):
            continue
        if igdb_id is not None:
            seen_igdb.add(igdb_id)
        if canonical_id is not None:
            seen_canonical.add(canonical_id)
        added.append(row)

    new_total = existing_count + len(added)
    computed_pages = pages_prepared if pages_prepared is not None else (new_total + PAGE_SIZE - 1) // PAGE_SIZE
    is_exhausted = bool(exhausted) or not next_cursor or computed_pages >= MAX_EXTENDED_PAGES
    metadata = {
        **{k: v for k, v in manifest.items() if k != 'rows'},
        'count': new_total,
        'partial': bool(manifest.get('partial')) or bool(partial),
        'next_cursor': None if is_exhausted else next_cursor,
        'pages_prepared': min(computed_pages, MAX_EXTENDED_PAGES),
        'exhausted': is_exhausted,
    }
    dependency = _source(category)
    expected = await read_models.observe_sources(db, (dependency,))

    if added:
        combined_tail = last_page_rows + added
        for chunk_idx in range(0, len(combined_tail), PAGE_SIZE):
            offset = last_offset + chunk_idx
            chunk = combined_tail[chunk_idx:chunk_idx + PAGE_SIZE]
            payload = {'rows': chunk, **metadata}
            if not await read_models.publish(db, document_key(category, page_variant(generation, offset)), expected, payload):
                return 0
            if offset == 0:
                manifest_rows = chunk
            else:
                manifest_rows = manifest.get('rows') or []
    else:
        manifest_rows = manifest.get('rows') or []

    manifest_payload = {**metadata, 'rows': manifest_rows[:PAGE_SIZE]}
    if not await read_models.publish(db, document_key(category), expected, manifest_payload):
        return 0
    return new_total


def due(payload: dict | None, now: float | None = None) -> bool:
    if not payload:
        return True
    try:
        parsed = datetime.fromisoformat(payload.get('published_at')).timestamp()
    except (TypeError, ValueError, OverflowError):
        return True
    return (now or time.time()) - parsed >= 6 * 60 * 60
