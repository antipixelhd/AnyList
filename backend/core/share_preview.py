"""Preview projections for shareable content, independent of the viewing user."""
import asyncio
import hashlib
import ipaddress
import json
import re
import socket
from collections import OrderedDict
from datetime import date
from time import monotonic
from urllib.parse import unquote, urlsplit

import httpx
from fastapi import HTTPException
from sqlalchemy import func, literal, select, text
from sqlalchemy.exc import SQLAlchemyError

from core.config import settings
from core.share_cards import render_card
from core.credit_roles import creator_role
from core.read_models import DocumentKey, Source, SourceRevision, current_document, observe_sources, publish
from models.base import MediaType
from models.global_settings import GlobalSettings
from models.media import Media
from models.games import GameEntry
from models.tracking import TrackingPreferences

_images = OrderedDict()
_image_owners = {}
_pending = {}
_slots = asyncio.Semaphore(2)
MAX_IMAGES = 64
MAX_BYTES = 16 * 1024 * 1024
MAX_ART_BYTES = 4_000_000
PROFILE_CARD_REVISION = '2026-12-21-profile-card'
_PRIMARY_BACKGROUND_TIMEOUT = 1.5
_BUILD_LOCK = text('SELECT pg_try_advisory_xact_lock(:namespace, :id)')


def target(path):
    """Accept identities, never arbitrary upstream URLs or viewer query state."""
    path = unquote(path)
    if match := re.fullmatch(r'/user/([^/?#]{1,100})/stats/games/?', path):
        return 'game_statistics', match[1]
    games = bool(re.fullmatch(r'/(actors|person|studio)/((catalogue|tmdb):)?[1-9][0-9]{0,9}/?\?media_type=game', path))
    if games:
        path = path[:-len('?media_type=game')]
    if match := re.fullmatch(r'/(title|games)/([1-9][0-9]{0,9})/?', path):
        if int(match[2]) <= 2147483647:
            return match[1], match[2]
    if match := re.fullmatch(r'/user/([^/?#\\]{1,100})(?:/(?:movies|series|games|list|social|stats|favorites|library))?/?', path):
        return 'profile', match[1]
    if match := re.fullmatch(r'/(actors|person|studio)/((?:catalogue|tmdb):[1-9][0-9]{0,9}|[1-9][0-9]{0,9})/?', path):
        key = match[2] if ':' in match[2] else 'tmdb:' + match[2]
        if int(key.split(':')[1]) <= 2147483647:
            kind = {'actors':'actor', 'person':'person', 'studio':'studio'}[match[1]]
            return ('game_' + kind if games else kind), key
    raise HTTPException(404, 'Preview not found')


def age(birthday, deathday=None):
    try:
        born = date.fromisoformat(birthday)
        end = date.fromisoformat(deathday) if deathday else date.today()
        if not born <= end <= date.today():
            return None
        return end.year - born.year - ((end.month, end.day) < (born.month, born.day))
    except (ValueError, TypeError):
        return None


def media_card(data):
    kind = data['type']
    metadata = ['Expansion' if kind == 'game' and data.get('game_class') == 'expansion' else dict(movie='Movie', series='Series', game='Game', book='Book').get(kind), data.get('year')]
    if kind == 'movie' and data.get('runtime'):
        minutes = int(data['runtime'])
        metadata.append(f'{minutes // 60}h {minutes % 60}m' if minutes >= 60 else f'{minutes}m')
    if kind == 'series':
        for field, label in [('season_count', 'seasons'), ('episode_count', 'episodes')]:
            if data.get(field):
                metadata.append(f'{data[field]} {label}')
    creators = [p['name'] for p in data.get('people', []) if p.get('kind') != 'actor'
                and any(creator_role(role) for role in p.get('roles', []))]
    if not creators:
        creators = [p['name'] for p in data.get('creators', [])]
    score = data.get('imdb_score')
    return dict(kind='media', title=data['title'], eyebrow=' · '.join(str(v) for v in metadata if v),
                subtitle=', '.join(dict.fromkeys(creators))[:180], genres=data.get('genres', []),
                stats=[{'value':f'{float(score):.1f}', 'label':'IMDb'}] if score is not None else [],
                primary=data.get('poster'), background=data.get('backdrop'))


def game_preview_artwork(url, *, landscape=False):
    if not isinstance(url, str):
        return url
    parsed = urlsplit(url)
    if parsed.hostname != 'images.igdb.com' or parsed.scheme != 'https':
        return url
    bucket = '1080p' if landscape else 'cover_big_2x'
    return re.sub(r'/t_[^/]+/', f'/t_{bucket}/', url, count=1)


def game_card(data):
    from core.game_artwork import hero_thumbnail

    backdrop = data.get('backdrop')
    scene = game_preview_artwork(data.get('ranked_scene'), landscape=True)
    background = hero_thumbnail(backdrop) or game_preview_artwork(backdrop, landscape=True) or scene
    card = media_card({'type': 'game', 'title': data['title'], 'game_class': data.get('game_class'),
                       'year': data.get('year'), 'genres': data.get('genres', []),
                       'poster': game_preview_artwork(data.get('poster')),
                       'backdrop': background})
    if scene and scene != background:
        card['background_fallback'] = scene
    ratings = data.get('game_ratings') or {}
    if overall := ratings.get('all_time'):
        value = f"{overall['positive'] / overall['total']:.0%}"
        card['stats'] = [{'value': value, 'label': 'Steam · All time', 'icon': 'steam'}]
    elif critic := ratings.get('critic'):
        card['stats'] = [{'value': f"{critic['score']}/100", 'label': 'Metacritic'}]
    return card


def profile_card(user, overview, game_stats=None):
    formats = {row['key']:row['titles'] for row in (overview or {}).get('formats', [])}
    screen = []
    if overview is not None:
        movies, series = formats.get('movie', 0), formats.get('series', 0)
        if movies: screen.append({'value':str(movies), 'label':'Movies'})
        if series: screen.append({'value':str(series), 'label':'Series'})
        days = overview.get('totals', {}).get('watch_days', 0)
        if days and days > 0: screen.append({'value':f'{days:.1f}', 'label':'Days watched'})
        if screen and not game_stats:
            screen = [dict(stat, label={'Movies':'Movies watched', 'Series':'Series watched'}.get(stat['label'], stat['label'])) for stat in screen]
    groups = [group for group in (screen, game_stats or []) if group]
    stats = [stat for group in groups for stat in group]
    background=user.profile.background_url if user.profile else None
    local=bool(getattr(user,'id',None) and background==f'/api/proxy/profile/background/{user.id}')
    title = (getattr(user.profile, 'display_name', None) if user.profile else None) or getattr(user, 'display_name', None) or user.username
    return dict(kind='profile', title=title, eyebrow=f'@{user.username}', subtitle='',
                stats=stats, stat_groups=groups, primary=None, profile_user_id=getattr(user, 'id', None), background=background,
                background_crop=getattr(user.profile, 'background_crop', None) if user.profile else None,
                **({'background_upload_user_id':user.id} if local else {}))


def card_revision(card):
    if card.get('kind') != 'profile':
        return None
    payload = dict(card)
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return f'{PROFILE_CARD_REVISION}-{digest[:12]}'


def invalidate_profile_share_cache(user_id: int):
    for key, owner in list(_image_owners.items()):
        if owner == user_id:
            _images.pop(key, None)
            _image_owners.pop(key, None)


async def _live_screen_card(db, media, *, include_sources=False):
    from core.media_details import screen_work, work_details
    from core.movie_read_model import screen_sources
    from core.tracking_projection import media_data

    work = await screen_work(db, media)
    sources = screen_sources(media, work) if include_sources else None
    details = await work_details(db, work, extras=False, projection_sources=sources)
    return media_card({**media_data(media), **details}), sources


async def _build_screen_card(db, key, media):
    from core.movie_read_model import screen_key
    from core.tracking_projection import media_data

    prepared = current_document(screen_key(media.id, media.media_type), include_dependencies=True).subquery()
    row = (await db.execute(select(prepared.c.payload['details']['people'], prepared.c.dependencies))).one_or_none()
    if row is not None:
        people, dependencies = row
        card = media_card({**media_data(media), 'people': people or []})
        revisions = {Source(item['scope'], item['source_id']): SourceRevision(item['revision'])
                     for item in dependencies}
    else:
        card, sources = await _live_screen_card(db, media, include_sources=True)
        revisions = await observe_sources(db, sources)
    try:
        async with db.begin_nested():
            await publish(db, key, revisions, card)
    except SQLAlchemyError:
        # A concurrent correction can reject publication. The next read can retry.
        pass
    return card


async def _screen_card(db, media_id, *, allow_build):
    from core.tracking_access import require_catalog_access
    from core.tracking_projection import is_anime_data

    key = DocumentKey('screen_share_card', str(media_id), 'default', 1)
    document = current_document(key).subquery()
    # Keep the anonymous gate and only the live visibility fields in the same
    # read as the prepared card. The anchor also covers an unset global row.
    anchor = select(literal(1).label('id')).subquery()
    allow_guests = GlobalSettings.enable_logged_out_navigation
    visibility_fields = ('genres', 'origin_country', 'production_countries', 'original_language')
    row = (await db.execute(select(allow_guests, GlobalSettings.show_anime, Media.id.label('media_id'),
        document.c.payload, *(Media.tmdb_data[field].label(field) for field in visibility_fields))
        .select_from(anchor).outerjoin(GlobalSettings, GlobalSettings.id == anchor.c.id)
        .outerjoin(Media, allow_guests.is_(True) & (Media.id == media_id)
                   & Media.media_type.in_((MediaType.movie, MediaType.series)))
        .outerjoin(document, Media.id.is_not(None)))).one()
    require_catalog_access(None, bool(row.enable_logged_out_navigation))
    if row.media_id is None or (not row.show_anime and is_anime_data(row._mapping)):
        raise HTTPException(404, 'Title not found')
    if row.payload is not None:
        return row.payload
    media = await db.get(Media, media_id)
    if not media or media.media_type not in (MediaType.movie, MediaType.series):
        raise HTTPException(404, 'Title not found')
    if allow_build and await db.scalar(_BUILD_LOCK, {'namespace': 724174, 'id': media_id}):
        for slot in range(2):
            if await db.scalar(_BUILD_LOCK, {'namespace': 724175, 'id': slot}):
                return await _build_screen_card(db, key, media)
    card, _ = await _live_screen_card(db, media)
    return card


async def card_data(db, path):
    from core.tracking_access import catalog_access, profile_access
    from models.statistics import UserStatsSnapshot, UserStatsState
    from core.statistics_snapshots import CONTRACT_VERSION

    kind, key = target(path)
    if kind == 'game_statistics':
        raise HTTPException(403, 'Games access requires approval')
    if kind == 'games':
        from core.game_public_detail import read

        return game_card(await read(db, int(key))), None
    game_contributor = kind.startswith('game_')
    if game_contributor or re.fullmatch(r'/user/[^/?#\\]{1,100}/games/?', unquote(path)):
        raise HTTPException(403, 'Games access requires approval')
    if game_contributor:
        kind = kind.removeprefix('game_')
    # Check anonymous access before delivering any cached output, even with a cookie.
    new_screen_transaction = kind == 'title' and not db.in_transaction()
    if new_screen_transaction:
        await db.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
    if kind != 'title':
        await catalog_access(db, None)
    avatar = None
    if kind == 'profile':
        user, _ = await profile_access(db, key, None)
        state = await db.get(UserStatsState, user.id)
        snapshot = await db.get(UserStatsSnapshot, state.active_snapshot_id) if state and state.active_snapshot_id else None
        overview = snapshot.payload.get('all') if snapshot and snapshot.contract_version == CONTRACT_VERSION else None
        game_stats = []
        show_games = await db.scalar(select(TrackingPreferences.show_games).where(TrackingPreferences.user_id == user.id))
        if user.can_access_games and show_games is not False:
            total, completed, seconds = (await db.execute(select(
                func.count(GameEntry.id),
                func.count(GameEntry.id).filter(GameEntry.status == 'completed'),
                func.coalesce(func.sum(GameEntry.total_seconds), 0),
            ).where(GameEntry.user_id == user.id))).one()
            if total:
                game_stats.append({'value': str(completed) if completed else str(total),
                                   'label': 'Games completed' if completed else 'Games'})
                hours = float(seconds or 0) / 3600
                if hours > 0:
                    game_stats.append({'value': f'{hours:.1f}' if hours < 10 and hours % 1 else f'{int(round(hours)):,}',
                                       'label': 'Hours played'})
        card = profile_card(user, overview, game_stats)
        if card.get('background_upload_user_id'):
            background = settings.data_dir / 'avatars' / f'{user.id}.banner.webp'
            if not background.is_symlink():
                try:
                    card['background_revision'] = background.stat().st_mtime_ns
                except OSError:
                    pass
        if user.profile and user.profile.avatar_path:
            avatar = settings.data_dir / 'avatars' / user.profile.avatar_path
            if not avatar.resolve().is_relative_to((settings.data_dir / 'avatars').resolve()):
                avatar = None
        # The file revision changes the render key after an avatar replacement.
        if avatar:
            try:
                card['avatar_revision'] = avatar.stat().st_mtime_ns
            except OSError:
                avatar = None
    elif kind == 'title':
        card = await _screen_card(db, int(key), allow_build=new_screen_transaction)
        if new_screen_transaction:
            await db.commit()
    else:
        from core.contributor_details import contributor_page
        async with asyncio.timeout(6):
            data = await contributor_page(db, None, kind=kind, key=key, source='local', sharing=True,
                media_type='game' if game_contributor else 'all')
        if not data:
            raise HTTPException(404, 'Contributor not found')
        summary = data['share_summary']
        years = age(data.get('birthday'), data.get('deathday')) if kind != 'studio' else None
        stats = ([{'value':str(years), 'label':'Age at death' if data.get('deathday') else 'Age'}] if years is not None else [])
        stats += ([{'value':str(summary['games']), 'label':'Known games'}] if game_contributor else
            [{'value':str(summary['movies']), 'label':'Movies'}, {'value':str(summary['series']), 'label':'Series'}])
        card = dict(kind=kind, title=data['name'], eyebrow=data.get('primary_label') or ' · '.join(data['roles'][:3]) or ('Studio' if kind == 'studio' else 'Actor' if data['kind'] == 'actor' else data.get('department') or 'Person'),
                    subtitle='', stats=stats, primary=data.get('image'),
                    background=game_preview_artwork(summary['background'], landscape=True) if game_contributor else summary['background'])
    return card, avatar


def description(card):
    return ' · '.join(filter(None, [card.get('eyebrow'), card.get('subtitle'), ', '.join(card.get('genres', [])),
        *[f"{s['value']} {s['label']}" for s in card.get('stats', [])]]))[:350]


async def fetch_image(url):
    """Public HTTPS artwork only, pinned to a validated IP; no redirects/cookies."""
    if not url:
        return None
    if url.startswith('/') and not url.startswith('//'):
        url = 'https://image.tmdb.org/t/p/w780' + url
    try:
        parsed = urlsplit(url)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password or parsed.port not in (None, 443):
            return None
        if parsed.hostname == 'image.tmdb.org':
            url = re.sub(r'(/t/p/)(?:w[0-9]+|original)/', r'\g<1>w780/', url)
            parsed = urlsplit(url)
        async with asyncio.timeout(3):
            addresses = await asyncio.get_running_loop().getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
            ips = [address[4][0] for address in addresses]
            if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
                return None
            ip = f'[{ips[0]}]' if ':' in ips[0] else ips[0]
            pinned = f'https://{ip}{parsed.path}' + (f'?{parsed.query}' if parsed.query else '')
            async with httpx.AsyncClient(timeout=3, follow_redirects=False, trust_env=False) as client:
                async with client.stream('GET', pinned, headers={'Host':parsed.hostname}, extensions={'sni_hostname':parsed.hostname}) as response:
                    if response.status_code != 200 or not response.headers.get('content-type', '').startswith('image/'):
                        return None
                    size = response.headers.get('content-length', '')
                    if size.isdecimal() and len(size) < 16 and int(size) > MAX_ART_BYTES:
                        return None
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > MAX_ART_BYTES:
                            return None
                    return bytes(content)
    except (OSError, ValueError, httpx.HTTPError, TimeoutError):
        return None


async def image_bytes(card, avatar=None):
    cache_payload = {'template_revision': PROFILE_CARD_REVISION, 'card': card} if card.get('kind') == 'profile' else card
    key = hashlib.sha256(json.dumps(cache_payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    cached = _images.get(key)
    if cached and monotonic() - cached[0] < 300:
        _images.move_to_end(key)
        return cached[1]
    if key in _pending:
        return await asyncio.shield(_pending[key])
    if len(_pending) >= 8:
        raise HTTPException(503, 'Preview renderer busy')

    async def build():
        async with _slots:
            async def background_image():
                owner=card.get('background_upload_user_id')
                if card.get('kind')=='profile' and type(owner) is int and owner>0:
                    # Only profile_card emits this marker after public-profile
                    # access checks. Generic metadata URLs never read local files.
                    from core.config import settings
                    def read():
                        path=settings.data_dir/'avatars'/f'{owner}.banner.webp'
                        try:return path.read_bytes() if not path.is_symlink() and path.stat().st_size<=5*1024*1024 else None
                        except OSError:return None
                    return await asyncio.to_thread(read)
                background_url = card.get('background')
                fallback = card.get('background_fallback')
                if not fallback:
                    return await fetch_image(background_url)
                try:
                    async with asyncio.timeout(3):
                        try:
                            background = await asyncio.wait_for(fetch_image(background_url), _PRIMARY_BACKGROUND_TIMEOUT)
                        except TimeoutError:
                            background = None
                        if background is None:
                            background = await fetch_image(fallback)
                        return background
                except TimeoutError:
                    return None
            primary, background = await asyncio.gather(fetch_image(card.get('primary')), background_image())
            if avatar:
                try:
                    primary = await asyncio.to_thread(avatar.read_bytes)
                except OSError:
                    pass
            result = await asyncio.to_thread(render_card, card, primary, background)
            _images[key] = (monotonic(), result)
            if card.get('kind') == 'profile' and type(card.get('profile_user_id')) is int:
                _image_owners[key] = card['profile_user_id']
            while len(_images) > MAX_IMAGES or sum(len(row[1]) for row in _images.values()) > MAX_BYTES:
                evicted, _ = _images.popitem(last=False)
                _image_owners.pop(evicted, None)
            return result

    task = _pending[key] = asyncio.create_task(build())
    task.add_done_callback(lambda _: _pending.pop(key, None))
    return await asyncio.shield(task)
