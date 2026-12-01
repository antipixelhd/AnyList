"""Refresh TMDB-owned series descriptions in the representations already stored."""

from sqlalchemy import select

from core import tmdb
from core.media_details import screen_work
from models import CatalogueEntity, Media, MediaTranslation, ShowTranslation
from models.catalogue import MetadataSnapshot


async def refresh_tmdb_fields(db, media, show, api_key):
    media = await db.get(Media, media.id, populate_existing=True, with_for_update=True)
    work = await screen_work(db, media)
    if work:
        work = await db.get(CatalogueEntity, work.id, populate_existing=True, with_for_update=True)
    protected = set(work.protected_fields or ()) if work else set()
    if 'description' in protected or 'overview' in protected:
        return

    previous = media.tmdb_data or {}
    observed = previous.get('tracking_tmdb_overview')
    if observed is None:
        # Existing installations may already have the exact provider value in
        # a normalized snapshot. Preserve a local description that differs.
        observed = await db.scalar(select(MetadataSnapshot.payload['overview'].astext).where(
            MetadataSnapshot.provider == 'tmdb', MetadataSnapshot.kind == 'series',
            MetadataSnapshot.external_id == str(media.tmdb_id)))
    if observed is None and work and (work.field_sources or {}).get('description') == 'tmdb':
        observed = work.description

    translations = list(await db.scalars(select(MediaTranslation).where(MediaTranslation.media_id == media.id)))
    if show:
        translations.extend(await db.scalars(select(ShowTranslation).where(ShowTranslation.show_id == show.id)))
    languages = {row.language for row in translations}
    values = {}
    for language in [None, *sorted(languages)]:
        raw = await tmdb.get_show_light(media.tmdb_id, api_key=api_key, language=language, cache_ttl=None)
        if raw.get('id') != media.tmdb_id:
            raise ValueError('TMDB detail identity mismatch')
        overview = raw.get('overview')
        if isinstance(overview, str) and overview.strip():
            values[language] = overview

    if overview := values.get(None):
        if not media.overview or media.overview == observed:
            media.overview = overview
        if show and show.canonical_source == 'tmdb' and (not show.overview or show.overview == observed):
            show.overview = overview
        if work and (work.field_sources or {}).get('description') == 'tmdb':
            work.description = overview
        if overview != previous.get('tracking_tmdb_overview'):
            media.tmdb_data = {**previous, 'tracking_tmdb_overview': overview}
    for row in translations:
        if row.language in values and row.overview != values[row.language]:
            row.overview = values[row.language]
