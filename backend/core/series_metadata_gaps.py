"""Complete tracked series during bounded background and admin enrichment."""
from datetime import datetime, timezone

from sqlalchemy import select, update

from core import catalogue, tmdb, tvdb
from core.catalogue_additive import fill_document
from core.catalogue_normalize import normalize_tmdb
from core.media_details import screen_work
from core.screen_metadata_policy import screen_sources
from models.base import MediaType
from models.media import Media
from models.show import Show
from models.catalogue import CatalogueCredit, CatalogueEntity, CatalogueIdentity, MetadataSnapshot


async def verified_poster(providers, name, premiere, native):
    # Search only discovers candidates. A localized title or year cannot prove identity.
    async with providers.http.lane('tvdb'):
        hits = await tvdb.search_series(name, providers.tvdb_key)
    for hit in [h for h in hits if h.get('image_url') and str(h.get('year')) == premiere[:4]][:3]:
        async with providers.http.lane('tvdb'):
            series = await tvdb.get_series_airtime(hit['tvdb_id'], providers.tvdb_key)
        ids = {str(r.get('id')) for r in series.get('remoteIds') or []
               if r.get('sourceName') == 'TheMovieDB.com'}
        image = series.get('image') or ''
        if (series.get('id') == hit['tvdb_id'] and ids == {str(native)}
                and series.get('firstAired') == premiere
                and image.startswith('https://artworks.thetvdb.com/banners/')):
            return image
    return None


async def complete_series_gaps(db, media, providers):
    """Run after primary projection, under the caller's existing batch and retry cadence."""
    if media.media_type != MediaType.series or not media.tmdb_id:
        return False
    native = media.tmdb_id
    mapping = await catalogue.resolve_identity(db, 'tmdb.series', str(native))
    if not mapping:
        return False
    work = await db.get(CatalogueEntity, mapping.entity_id)
    if not work or work.kind != 'series':
        return False
    bridged = await screen_work(db, media)
    if not bridged or bridged.id != work.id:
        return False
    work_id = work.id
    premiere = (work.attributes or {}).get('release_date')
    need_poster = (providers.tvdb_key and not media.tvdb_id and not media.poster_path
                   and not work.image_url and 'image_url' not in (work.protected_fields or [])
                   and isinstance(premiere, str) and len(premiere) == 10
                   and not dict(await screen_sources(db, media)).get('tvdb'))
    need_cast = providers.tmdb_key and not await db.scalar(select(CatalogueCredit.id).where(
        CatalogueCredit.work_id == work_id, CatalogueCredit.role == 'actor').limit(1))
    if not need_cast and not need_poster:
        return False
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    snapshot = (await db.execute(select(
        MetadataSnapshot.coverage, MetadataSnapshot.lease_until, MetadataSnapshot.next_attempt_at,
        MetadataSnapshot.payload['aggregate_credits']['cast'].is_not(None).label('aggregate')
    ).where(MetadataSnapshot.provider == 'tmdb', MetadataSnapshot.kind == 'series',
            MetadataSnapshot.external_id == str(native), MetadataSnapshot.entity_id == work_id))).one_or_none()
    if not snapshot or any(t and t > now for t in (snapshot.lease_until, snapshot.next_attempt_at)):
        return False
    name, media_id = work.name, media.id
    await db.commit()
    changed = False
    if need_cast and not snapshot.aggregate and not (snapshot.coverage or {}).get('credits_complete'):
        async with providers.http.lane('tmdb'):
            data = await tmdb.get_show_aggregate_credits(native, providers.tmdb_key)
        if data.get('id') != native or not isinstance(data.get('cast'), list):
            raise catalogue.IdentityConflict('Unexpected series aggregate response')
        if data['cast']:
            doc = normalize_tmdb({'id': native, 'name': name,
                                  'aggregate_credits': {'cast': data['cast']}}, 'series')
            repaired = await fill_document(db, doc, 'tmdb', credit_groups={'cast'})
            if repaired.id != work_id:
                await db.rollback()
                raise catalogue.IdentityConflict('Series identity changed during cast repair')
            await db.commit()
            changed = True
    if need_poster:
        image = await verified_poster(providers, name, premiere, native)
        if image:
            await catalogue.write_lock(db)
            work = await db.get(CatalogueEntity, work_id, populate_existing=True, with_for_update=True)
            linked = await db.scalar(select(CatalogueIdentity.entity_id).where(
                CatalogueIdentity.namespace == 'tmdb.series', CatalogueIdentity.external_id == str(native)))
            if work and linked == work_id and not work.image_url:
                catalogue.merge_fields(work, {'image_url': image, 'attributes': {}}, 'tvdb')
                if work.image_url == image:
                    await db.execute(update(Media).where(
                        Media.id == media_id, Media.media_type == MediaType.series,
                        Media.tmdb_id == native, Media.poster_path.is_(None)
                    ).values(poster_path=image))
                    await db.execute(update(Show).where(
                        Show.tmdb_id == native, Show.poster_path.is_(None)
                    ).values(poster_path=image))
                    changed = True
            await db.commit()
    return changed
