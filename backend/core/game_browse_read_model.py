"""Scheduled public Games browse feeds stored as bounded page documents."""
import hashlib
import time
import uuid
from datetime import datetime, timezone

from core import read_models

NAMESPACE = 'game_browse_feed'
SCHEMA_VERSION = 1
PAGE_SIZE = 48
PREPARED_CATEGORIES = frozenset({'trending', 'sellers', 'most_played', 'newest', 'popular', 'score'})


def document_key(category: str, variant: str = 'manifest') -> read_models.DocumentKey:
    return read_models.DocumentKey(NAMESPACE, category, variant, SCHEMA_VERSION)


def _source(category: str) -> read_models.Source:
    digest = hashlib.sha256(f'{NAMESPACE}:{category}'.encode()).digest()
    return read_models.Source(NAMESPACE, int.from_bytes(digest[:8], 'big') & 0x7fffffffffffffff)


async def read_manifest(db, category: str):
    if category not in PREPARED_CATEGORIES:
        return None
    document = await read_models.read_document(db, document_key(category), allow_stale=True)
    return document.payload if document and isinstance(document.payload, dict) else None


async def read_page(db, category: str, offset: int, generation: str | None = None):
    if category not in PREPARED_CATEGORIES or offset < 0 or offset % PAGE_SIZE:
        return None
    if not generation:
        manifest = await read_manifest(db, category)
        generation = manifest.get('generation') if manifest else None
    if not generation:
        return None
    document = await read_models.read_document(db, document_key(category, f'g:{generation}:page:{offset}'), allow_stale=True)
    payload = document.payload if document and isinstance(document.payload, dict) else None
    rows = payload.get('rows') if payload else None
    return rows if isinstance(rows, list) else None


async def publish(db, category: str, rows: list[dict], *, source: str | None = None,
                  source_at: int | None = None, partial: bool = False) -> bool:
    if category not in PREPARED_CATEGORIES or not rows:
        return False
    dependency = _source(category)
    expected = await read_models.observe_sources(db, (dependency,))
    stamp = datetime.now(timezone.utc).isoformat()
    generation = uuid.uuid4().hex
    metadata = {'generation': generation, 'source': source or f'prepared Games {category}', 'source_at': source_at,
                'published_at': stamp, 'partial': bool(partial), 'count': len(rows)}
    for offset in range(0, len(rows), PAGE_SIZE):
        payload = {'rows': rows[offset:offset + PAGE_SIZE], **metadata}
        if not await read_models.publish(db, document_key(category, f'g:{generation}:page:{offset}'), expected, payload):
            return False
    return await read_models.publish(db, document_key(category), expected, metadata)


def due(payload: dict | None, now: float | None = None) -> bool:
    if not payload:
        return True
    try:
        parsed = datetime.fromisoformat(payload.get('published_at')).timestamp()
    except (TypeError, ValueError, OverflowError):
        return True
    return (now or time.time()) - parsed >= 6 * 60 * 60
