"""Optional SteamGridDB artwork, shared durably and fetched only on exposure."""
import asyncio
import logging
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from sqlalchemy import case, select
from sqlalchemy.exc import SQLAlchemyError

from core.artwork_freshness import artwork_expiry, cache_time, saved_expiry
from core.catalogue_providers import ProviderHTTP, ProviderError
from core.config import settings
from models.catalogue import CatalogueEntity, CatalogueIdentity

VERSION=2
BANNER_ARTWORK_IDS = '_artwork_ids'
ANIMATED_HERO = 'steamgriddb_animated_hero'
log = logging.getLogger(__name__)


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def asset_url(value):
    if not isinstance(value,str):return None
    parsed=urlsplit(value)
    return value if parsed.scheme=='https' and parsed.hostname=='cdn2.steamgriddb.com' and not parsed.username else None


def igdb_artwork_id(url):
    match = re.fullmatch(r'https://images\.igdb\.com/igdb/image/upload/t_[^/]+/([A-Za-z0-9]{1,40})\.[a-z]+', url or '')
    return f'igdb.image:{match[1]}' if match else None


def banner_artwork_id(banners, work_id):
    key = str(work_id)
    reference = banners.get(BANNER_ARTWORK_IDS, {}).get(key)
    return reference['id'] if reference and reference['url'] == banners.get(key) else None


def banner_artwork_column(banners, key):
    reference = banners[BANNER_ARTWORK_IDS][key]
    return case((reference['url'].astext == banners[key].astext, reference['id'].astext))


def set_banner(banners, work_id, url, artwork_id=None):
    """Keep the deployed URL map readable by older application revisions."""
    banners = dict(banners or {})
    previous_artwork_id = banner_artwork_id(banners, work_id)
    artwork_ids = dict(banners.pop(BANNER_ARTWORK_IDS, {}))
    key = str(work_id)
    if not url:
        banners.pop(key, None)
        artwork_ids.pop(key, None)
    else:
        artwork_id = artwork_id or (previous_artwork_id if banners.get(key) == url else None)
        banners[key] = url
        if artwork_id:
            artwork_ids[key] = {'url': url, 'id': artwork_id}
        else:
            artwork_ids.pop(key, None)
    if artwork_ids:
        banners[BANNER_ARTWORK_IDS] = artwork_ids
    return banners


def candidates(rows,kind):
    """Keep provider vote order (the API ranks by score), including tied scores."""
    animated=kind=="heroes_animated"
    kind="heroes" if animated else kind
    result=[]
    for row in rows:
        if not isinstance(row,dict):continue
        width,height=row.get('width'),row.get('height')
        if (row.get('style')!='alternate' or row.get('language') not in ('en',None)
            or any(row.get(flag) for flag in (('humor','nsfw','epilepsy') if animated else ('humor','nsfw','epilepsy','animated')))
            or row.get('mime') not in ('image/png','image/jpeg','image/webp')
            or not all(type(value) is int and value>0 for value in (width,height))):continue
        if kind=='grids' and not .6<=width/height<=.75:continue
        if kind=='heroes' and not 1.5<=width/height<=4:continue
        url=asset_url(row.get('url'))
        if url and url not in [value['url'] for value in result]:
            result.append({'url':url,'thumbnail':asset_url(row.get('thumb')),'id':row.get('id'),'upvotes':row.get('upvotes',0),'score':row.get('score',0)})
    return result


def cycling(rows):
    # Some API responses redact every vote counter to zero. In that case
    # retain the provider's ranked order rather than interpreting it as dislike.
    rated=any((row.get('upvotes') or 0)!=0 or (row.get('score') or 0)!=0 for row in rows)
    eligible=[row for row in rows if (row.get('upvotes') or 0)>=2 or (row.get('score') or 0)>=2] if rated else rows
    return [row['url'] for row in eligible[:6]]


async def retrieve(http,app,kind):
    animated=kind=='heroes_animated'
    endpoint='heroes' if animated else kind
    params={'styles':'alternate','types':'animated' if animated else 'static','nsfw':'false','humor':'false',
        'epilepsy':'false','languages':'en','mimes':'image/png,image/jpeg,image/webp','limit':50}
    if kind=='grids':params['dimensions']='600x900,342x482'
    try:
        raw=await http.request('steamgriddb','GET',f'https://www.steamgriddb.com/api/v2/{endpoint}/steam/{app}',
            headers={'Authorization':'Bearer '+settings.steamgriddb_api_key},params=params,attempts=1)
    except ProviderError as error:
        if error.code=='not_found':return []
        raise
    if not isinstance(raw,dict) or raw.get('success') is not True or not isinstance(raw.get('data'),list):
        raise ProviderError('bad_response')
    return candidates(raw['data'],kind)


def artwork_apps(work, identities):
    apps=sorted({row.external_id for row in identities if row.namespace=='steam.app'
        and row.external_id.isascii() and row.external_id.isdecimal() and 0<int(row.external_id)<=4294967295},key=int)
    primary=str((work.attributes or {}).get('steam_primary_app_id') or '')
    return [primary] if primary in apps else apps if len(apps)<=8 else []


async def bound_artwork_apps(db, work):
    identities = await db.scalars(select(CatalogueIdentity).where(CatalogueIdentity.entity_id == work.id,
        CatalogueIdentity.namespace == 'steam.app'))
    return artwork_apps(work, identities)


def animation_overview(work, identities):
    """Project the latest usable animation from the already-loaded game row."""
    apps = artwork_apps(work, identities)
    key = f'{VERSION}:'+','.join(apps)
    saved = (work.game_refresh_observations or {}).get(ANIMATED_HERO, {})
    expiry = saved_expiry(saved, work.attributes or {}, legacy_days=14)
    data = {'binding': key}
    if apps and saved.get('binding') == key and expiry and expiry > now():
        data.update(animation=asset_url(saved.get('image')), until=int(expiry.replace(tzinfo=timezone.utc).timestamp()*1000))
    return data


async def publish_animation(sessions, work, apps, observation):
    prior = (work.game_refresh_observations or {}).get(ANIMATED_HERO, {})
    if prior.get('binding') == observation['binding'] and prior.get('fetched_at', '') >= observation['fetched_at']:
        return
    # A busy or merged title must not delay an already available image.
    try:
        async with asyncio.timeout(.2), sessions.begin() as writer:
            current = await writer.get(CatalogueEntity, work.id, with_for_update={'nowait': True})
            if not current:
                return
            observations = current.game_refresh_observations or {}
            prior = observations.get(ANIMATED_HERO, {})
            if prior.get('binding') == observation['binding'] and prior.get('fetched_at', '') >= observation['fetched_at']:
                return
            if await bound_artwork_apps(writer, current) == apps:
                current.game_refresh_observations = {**observations, ANIMATED_HERO: observation}
    except (TimeoutError, SQLAlchemyError) as error:
        log.debug('Animated hero preparation deferred for %s (%s)', work.id, type(error).__name__)


async def images(db,work,kind,*,http=None):
    from core.game_source_cache import GameSourceCache,session_factory
    apps = await bound_artwork_apps(db, work)
    if not apps:return [],{'state':'unavailable'}
    key=f'{VERSION}:'+','.join(apps)
    if not settings.steamgriddb_api_key:
        row = await db.scalar(GameSourceCache.query('steamgriddb', 'game_art_'+kind, key))
        return (row.payload or {}).get('images', []) if row else [], {'state':'unavailable'}
    factory=session_factory(db.bind)
    cache=GameSourceCache(factory,max_records=1024)
    http=http or ProviderHTTP(session_factory=factory)
    release = work.attributes or {}

    def expiry(fetched):
        return artwork_expiry(release, fetched)

    async def load():
        values=[]
        async with asyncio.timeout(20):
            for app in apps:values.extend(await retrieve(http,app,kind))
        return {'images':list({value['url']:value for value in values}.values())}
    # The shared cache owns its sessions, durable leases, concurrent flights,
    # cancellation and retry cooldowns. No page transaction spans provider I/O.
    await db.commit()
    fetched = None
    try:
        result=await cache.get('steamgriddb','game_art_'+kind,key,load,
            expiry=expiry,max_stale=None)
        values=result['data']['images']
        state=({'state':'deferred','error':'unavailable','retry_after':60} if result['error'] else
            {'state':'pending','retry_after':2} if result['stale'] else {'state':'ready'})
        fetched = result['fetched_at']
    except ProviderError as error:
        values=[];state={'state':'deferred','error':'unavailable','retry_after':max(60,error.retry_after or 0)}
    if kind=='heroes':
        await db.refresh(work,with_for_update=True)
        previous=(work.attributes or {}).get('steamgriddb_hero') or {}
        projection={'image':values[0]['url'] if values else previous.get('image') if state['state'] != 'ready' else None,
            'thumbnail':values[0].get('thumbnail') if values else previous.get('thumbnail') if state['state'] != 'ready' else None,
            'fetched_at':fetched or previous.get('fetched_at'),'version':VERSION,'retry':state['state'] != 'ready'}
        if projection!=previous:
            work.attributes={**(work.attributes or {}),'steamgriddb_hero':projection}
        await db.commit()
    if kind in ('heroes', 'heroes_animated') and state['state']=='ready' and (observed := cache_time(fetched)):
        if kind == 'heroes_animated':
            await publish_animation(factory, work, apps, {'binding': key, 'fetched_at': fetched,
                'image': values[0]['url'] if values else None})
        state['banner_until'] = int(expiry(observed).replace(tzinfo=timezone.utc).timestamp()*1000)
        state['banner_binding'] = key
    return values,state


def background_status(work):
    if not settings.steamgriddb_api_key:return {'state':'unavailable'}
    cache=(work.attributes or {}).get('steamgriddb_hero') or {}
    expiry = saved_expiry(cache, work.attributes or {}, legacy_days=14)
    fresh = cache.get('version') == VERSION and expiry and expiry > now()
    return {'state':'ready' if fresh and not cache.get('retry') else 'pending'}


def list_editor_hero(work, source):
    """Resolve the compact banner from local artwork facts, without provider I/O."""
    cache = (work.attributes or {}).get('steamgriddb_hero') or {}
    thumb = asset_url(cache.get('thumbnail'))
    if source and source == cache.get('image') and thumb and '/hero_thumb/' in urlsplit(thumb).path:
        return thumb
    # Older projections, and alternate pins, may have only the ranked original.
    # The CDN keys wide thumbnails by the same hash. JPEG is a best-effort
    # legacy candidate and the client retains the existing fallback artwork.
    return hero_thumbnail(source)


def hero_thumbnail(source):
    if asset_url(source):
        match = re.fullmatch(r'/(?:file/sgdb-cdn/)?hero/([a-f0-9]{32})\.(?:png|jpe?g|webp)', urlsplit(source).path)
        if match:
            return f'https://cdn2.steamgriddb.com/hero_thumb/{match[1]}.jpg'
    return None


def ranked_scene(attrs):
    """Return the first locally ranked scene used by mobile details."""
    from core.catalogue_normalize import image, GAME_ARTWORK_VERSION

    field = 'scene_artwork' if attrs.get('artwork_policy_version') in range(1, GAME_ARTWORK_VERSION + 1) else 'artwork'
    return next((url for value in attrs.get(field) or [] if (url := image(value))), None)


def primary_background(work):
    """The detail hero policy, without constructing galleries or doing I/O."""
    from core.catalogue_normalize import image

    attrs = work.attributes or {}
    selected = image(attrs.get('backdrop_path'))
    if not selected and 'attributes.artwork' in (work.protected_fields or []):
        selected = next((url for value in attrs.get('artwork') or [] if (url := image(value))), None)
    scene = ranked_scene(attrs)
    hero = asset_url((attrs.get('steamgriddb_hero') or {}).get('image'))
    return {'backdrop': selected or hero or scene, 'backdrop_mobile': selected or scene or hero,
            'background_status': background_status(work)}
