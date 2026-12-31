from core import settings_store
from core.profile_images import background_url as profile_background_url
import asyncio
from collections import defaultdict
from html import escape

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, UploadFile, File, Form
from fastapi.responses import FileResponse, Response, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import func, case, or_, text
from sqlalchemy.orm import aliased
from sqlalchemy.exc import IntegrityError
from datetime import date as DateType, timedelta as TimeDelta
from typing import Annotated, Optional

from db import get_db, AsyncSessionLocal
from core import tmdb as tmdb_client
from core.credits import credits_stats, maybe_backfill_credits
from core.translations import upsert_media_translation, upsert_show_translation

from dependencies import get_current_user, get_current_user_or_api_key, get_optional_user_or_api_key
from models.users import User
from models.profile import UserProfileData, PrivacyLevel
from models.events import WatchEvent
from models.collection import Collection
from models.media import Media
from models.ratings import Rating
from models.show import Show as ShowModel
from models.comments import Comment as CommentModel
from models.lists import List as ListModel, ListItem
from models.follows import Follow
from models.global_settings import GlobalSettings
from core.config import settings
from core.backup import AVATAR_WRITE_LOCK_SQL
from core.api_roles import reader
from core.fast_json import FastJSONRoute
import schemas

router = APIRouter(route_class=FastJSONRoute)


@router.get("/public-access-status")
@reader
async def get_public_access_status(
    db: AsyncSession = Depends(get_db, scope="function"),
):
    """Public display flags used before authenticating anonymous navigation.

    This response contains no provider credentials or private account data.
    Each destination still checks its own access and privacy policy.
    """
    result = await db.execute(select(GlobalSettings).where(GlobalSettings.id == 1))
    gs = result.scalar_one_or_none()
    return {
        "enable_logged_out_navigation": bool(gs and gs.enable_logged_out_navigation),
        "disable_comments": bool(gs and gs.disable_comments),
        "image_cache_enabled": bool(gs and gs.image_cache_enabled),
        "show_anime": bool(gs and gs.show_anime),
    }


async def _check_profile_access(user_id: int, current_user, db: AsyncSession):
    """Returns (user, profile) or raises 404/403."""
    if current_user is None:
        enabled = await db.scalar(select(GlobalSettings.enable_logged_out_navigation).where(GlobalSettings.id == 1))
        if not enabled:
            raise HTTPException(status_code=404, detail="User not found")
    user = await db.scalar(select(User).where(User.id == user_id))
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    profile = await db.scalar(select(UserProfileData).where(UserProfileData.user_id == user_id))
    await _require_profile_access(user_id, current_user, db, profile.privacy_level if profile else None)
    return user, profile


async def _require_profile_access(user_id: int, current_user: User | None, db: AsyncSession,
                                  privacy: PrivacyLevel | None):
    is_owner = current_user and current_user.id == user_id

    # Stage two exposes profiles through one-way following only when the
    # profile itself is public. Treat the inherited friends-only value as
    # private, matching the current settings UI and the tracking endpoints.
    if not (is_owner or privacy == PrivacyLevel.public):
        raise HTTPException(status_code=403, detail="This profile is private")

    # A request with no valid session (no JWT, or an API key that doesn't match
    # any user) reaches here as current_user=None and only gets this far because
    # privacy is public. Gate that specific case on the admin's global toggle too,
    # server-side, rather than trusting the frontend's page-level gate alone,
    # since that gate lives in middleware and can be bypassed by any request
    # carrying an api_key query param (even an invalid one), which the proxy
    # treats as "public route" before ever checking this setting.
    if not current_user and privacy == PrivacyLevel.public:
        enabled = await db.scalar(select(GlobalSettings.enable_logged_out_navigation).where(GlobalSettings.id == 1))
        if not enabled:
            raise HTTPException(status_code=403, detail="This profile is private")


def _latest_episode_per_show_subquery(user_id: int):
    """One row per show: the id of that show's single most-recently-watched
    episode. DISTINCT ON (show_id) picks it (Postgres requires the leading
    ORDER BY to match the DISTINCT ON expression); callers re-sort the joined
    rows by watched_at themselves to rank shows by recency."""
    return (
        select(WatchEvent.id.label("we_id"))
        .distinct(Media.show_id)
        .join(Media, WatchEvent.media_id == Media.id)
        .where(
            WatchEvent.user_id == user_id,
            WatchEvent.completed == True,
            Media.media_type == "episode",
            WatchEvent.watched_at.isnot(None),
            Media.show_id.isnot(None),
        )
        .order_by(Media.show_id, WatchEvent.watched_at.desc())
    ).subquery()


@router.get("/me", response_model=schemas.UserProfileResponse)
@reader
async def get_profile(
    current_user: User = Depends(get_current_user_or_api_key),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    result = await db.execute(
        select(UserProfileData).where(UserProfileData.user_id == current_user.id)
    )
    profile = result.scalar_one_or_none()
    resp = schemas.UserProfileResponse.model_validate(profile) if profile else schemas.UserProfileResponse()
    if profile:
        from core.profile_images import background_url
        resp.background_url=await background_url(db,profile)
    if profile and profile.avatar_path:
        resp.avatar_url = f"/profile/avatar/{current_user.id}"
    return resp


@router.get('/me/countries')
@reader
async def account_countries(current_user: Annotated[User, Depends(get_current_user)]) -> list[dict[str,str]]:
    import pycountry
    return sorted([{'code':country.alpha_2,'name':country.name} for country in pycountry.countries],key=lambda row:row['name'])


@router.patch("/me", response_model=schemas.UserProfileResponse)
async def update_profile(
    body: schemas.UserProfileUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    result = await db.execute(
        select(UserProfileData).where(UserProfileData.user_id == current_user.id)
    )
    profile = result.scalar_one_or_none()

    if profile is None:
        profile = UserProfileData(user_id=current_user.id)
        db.add(profile)

    values = body.model_dump(exclude_unset=True)
    if "background_url" in values and "background_crop" not in values:values["background_crop"]=None
    for field, value in values.items():
        setattr(profile, field, value)

    await db.commit()
    await db.refresh(profile)
    if {'display_name', 'background_url', 'background_crop'} & values.keys():
        from core.share_preview import invalidate_profile_share_cache
        invalidate_profile_share_cache(current_user.id)
    resp = schemas.UserProfileResponse.model_validate(profile)
    return resp


CurrentAccount = Annotated[User, Depends(get_current_user)]
ProfileDB = Annotated[AsyncSession, Depends(get_db, scope="function")]


@router.patch("/me/account-name", response_model=schemas.AccountNameResponse)
async def rename_account(body: schemas.AccountNameUpdate, current_user: CurrentAccount, db: ProfileDB):
    # Use the same exact-match uniqueness rules as registration and login.
    taken = await db.scalar(select(User.id).where(
        User.username == body.username, User.id != current_user.id,
    ))
    if taken is not None:
        raise HTTPException(status_code=409, detail="This account name is already taken. Choose another name.")
    current_user.username = body.username
    try:
        await db.commit()
    except IntegrityError:
        # The database constraint also protects simultaneous renames/registration.
        await db.rollback()
        raise HTTPException(status_code=409, detail="This account name is already taken. Choose another name.")
    return {"username": body.username}


async def save_profile_upload(kind,file,crop,current_user,db):
    from core import profile_images
    from pydantic import ValidationError
    try:framing=schemas.BackgroundCrop.model_validate_json(crop)
    except ValidationError:raise HTTPException(422,'Invalid crop selection') from None
    content=await profile_images.read_upload(file,kind,framing)
    await db.execute(text(AVATAR_WRITE_LOCK_SQL))
    profile=await db.scalar(select(UserProfileData).where(UserProfileData.user_id==current_user.id).with_for_update())
    if profile is None:profile=UserProfileData(user_id=current_user.id);db.add(profile)
    await profile_images.store(current_user.id,kind,content)
    if kind=='avatar':profile.avatar_path=profile_images.filename(current_user.id,kind)
    else:profile.background_url=profile_images.background_route(current_user.id);profile.background_crop=None
    await db.commit()
    from core.share_preview import invalidate_profile_share_cache
    invalidate_profile_share_cache(current_user.id)
    return {'avatar_url':f'/profile/avatar/{current_user.id}'} if kind=='avatar' else {'background_url':profile.background_url,'background_crop':None}


@router.post('/me/avatar')
async def upload_avatar(file:Annotated[UploadFile,File()],db:Annotated[AsyncSession,Depends(get_db, scope="function")],
    current_user:Annotated[User,Depends(get_current_user)],crop:Annotated[str,Form()]='{}') -> dict:
    return await save_profile_upload('avatar',file,crop,current_user,db)


@router.post('/me/background')
async def upload_background(file:Annotated[UploadFile,File()],db:Annotated[AsyncSession,Depends(get_db, scope="function")],
    current_user:Annotated[User,Depends(get_current_user)],crop:Annotated[str,Form()]='{}') -> dict:
    return await save_profile_upload('background',file,crop,current_user,db)


@router.put('/me/background')
async def select_background(body:schemas.ProfileBackgroundSource,background_tasks:BackgroundTasks,
    db:Annotated[AsyncSession,Depends(get_db, scope="function")],current_user:Annotated[User,Depends(get_current_user)]) -> dict:
    from core.image_cache import parse_image_url,upstream_image_url
    try:
        size,path=parse_image_url(body.image)
        valid=bool(size and path and upstream_image_url(size,path)==body.image)
    except ValueError:valid=False
    if not valid:
        raise HTTPException(422,'Choose artwork from a supported gallery')
    await db.execute(text(AVATAR_WRITE_LOCK_SQL))
    profile=await db.scalar(select(UserProfileData).where(UserProfileData.user_id==current_user.id).with_for_update())
    if profile is None:profile=UserProfileData(user_id=current_user.id);db.add(profile)
    profile.background_url=body.image;profile.background_crop=body.crop.model_dump()
    await db.commit()
    from core.share_preview import invalidate_profile_share_cache
    invalidate_profile_share_cache(current_user.id)
    config=await settings_store.get_global_settings(db)
    if config and config.image_cache_enabled:background_tasks.add_task(cache_profile_background,size,path,config.image_cache_limit_gb)
    from core.profile_images import background_url
    return {'background_url':await background_url(db,profile),'background_crop':profile.background_crop}


async def cache_profile_background(size,path,limit_gb):
    from core.image_cache import download_and_cache_image,prune_cache_bg
    async with AsyncSessionLocal() as db:await download_and_cache_image(db,size,path)
    await prune_cache_bg(limit_gb)


@router.delete('/me/background')
async def delete_background(db:Annotated[AsyncSession,Depends(get_db, scope="function")],current_user:Annotated[User,Depends(get_current_user)]) -> dict:
    await db.execute(text(AVATAR_WRITE_LOCK_SQL))
    profile=await db.scalar(select(UserProfileData).where(UserProfileData.user_id==current_user.id).with_for_update())
    if profile:
        profile.background_url=None;profile.background_crop=None
        from core.profile_images import filename
        await asyncio.to_thread((settings.data_dir/'avatars'/filename(current_user.id,'background')).unlink,missing_ok=True)
        await db.commit()
        from core.share_preview import invalidate_profile_share_cache
        invalidate_profile_share_cache(current_user.id)
    return {'background_url':None,'background_crop':None}


@router.get('/background/{user_id}')
@reader
async def get_background(user_id:int,db:Annotated[AsyncSession,Depends(get_db, scope="function")],
    current_user:Annotated[User|None,Depends(get_optional_user_or_api_key)]) -> Response:
    _,profile=await _check_profile_access(user_id,current_user,db)
    if not profile or not profile.background_url:raise HTTPException(404,'No profile background')
    from core import profile_images
    headers={'Cache-Control':'private, no-cache','Vary':'Authorization, Cookie'}
    if profile.background_url==profile_images.background_route(user_id):
        path=settings.data_dir/'avatars'/profile_images.filename(user_id,'background')
        if not path.is_file() or path.is_symlink():raise HTTPException(404,'No profile background')
        return FileResponse(path,media_type='image/webp',headers=headers)
    from core.image_cache import download_and_cache_image,parse_image_url,prune_cache_bg
    size,path=parse_image_url(profile.background_url)
    config=await settings_store.get_global_settings(db)
    if config and config.image_cache_enabled and size and path:
        local=await download_and_cache_image(db,size,path)
        if local:
            from starlette.background import BackgroundTask
            return FileResponse(local,media_type='image/jpeg' if size=='metahub' else None,headers=headers,background=BackgroundTask(prune_cache_bg,limit_gb=config.image_cache_limit_gb))
    return RedirectResponse(profile.background_url,headers=headers)


@router.delete("/me/avatar")
async def delete_avatar(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    await db.execute(text(AVATAR_WRITE_LOCK_SQL))
    result = await db.execute(select(UserProfileData).where(UserProfileData.user_id == current_user.id))
    profile = result.scalar_one_or_none()
    if profile and profile.avatar_path:
        avatars_dir = settings.data_dir / "avatars"
        for ext in ("jpg","png","webp"):
            (avatars_dir/f"{current_user.id}.{ext}").unlink(missing_ok=True)
        profile.avatar_path = None
        await db.commit()
        from core.share_preview import invalidate_profile_share_cache
        invalidate_profile_share_cache(current_user.id)
    return {"status": "ok"}


# ── Translation backfill ──────────────────────────────────────────────────────

_TRANSLATION_BACKFILL: dict[int, dict] = {}


@router.post("/me/translations/backfill")
async def start_translation_backfill(
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    user_id = current_user.id
    if _TRANSLATION_BACKFILL.get(user_id, {}).get("running"):
        raise HTTPException(status_code=409, detail="Backfill already running")

    profile_result = await db.execute(select(UserProfileData).where(UserProfileData.user_id == user_id))
    profile = profile_result.scalar_one_or_none()
    if not profile or not profile.metadata_language:
        raise HTTPException(status_code=400, detail="No metadata language set")

    language = profile.metadata_language

    tmdb_key = await settings_store.get_user_tmdb_key(db, user_id)
    if not tmdb_key:
        raise HTTPException(status_code=400, detail="TMDB API key not configured")

    _TRANSLATION_BACKFILL[user_id] = {
        "running": True, "progress": 0, "total": 0, "done": False, "error": None,
    }
    background_tasks.add_task(_run_translation_backfill, user_id, language, tmdb_key)
    return {"status": "started"}


@router.get("/me/translations/backfill/status")
async def get_backfill_status(current_user: User = Depends(get_current_user_or_api_key)):
    state = _TRANSLATION_BACKFILL.get(current_user.id)
    if not state:
        return {"running": False, "progress": 0, "total": 0, "done": False, "error": None}
    return state


@router.delete("/me/translations/backfill")
async def abort_backfill(current_user: User = Depends(get_current_user)):
    state = _TRANSLATION_BACKFILL.get(current_user.id)
    if state and state.get("running"):
        state["abort"] = True
    return {"status": "ok"}


async def _run_translation_backfill(user_id: int, language: str, tmdb_key: str) -> None:
    state = _TRANSLATION_BACKFILL[user_id]
    try:
        # ── 1. Read all user-linked items from DB ─────────────────────────────
        async with AsyncSessionLocal() as db:
            has_items_filter = or_(
                Media.id.in_(select(Collection.media_id).where(Collection.user_id == user_id)),
                Media.id.in_(
                    select(WatchEvent.media_id).where(
                        WatchEvent.user_id == user_id, WatchEvent.completed == True
                    )
                ),
                # Items that only live in one of the user's lists (never
                # collected or watched) render on the list pages too, so they
                # need translations as well (#235 follow-up).
                Media.id.in_(
                    select(ListItem.media_id)
                    .join(ListModel, ListModel.id == ListItem.list_id)
                    .where(ListModel.user_id == user_id)
                ),
            )

            movie_q = await db.execute(
                select(Media.id, Media.tmdb_id)
                .where(Media.media_type == "movie", Media.tmdb_id.isnot(None), has_items_filter)
                .distinct()
            )
            movies = movie_q.all()

            show_q = await db.execute(
                select(ShowModel.id, ShowModel.tmdb_id)
                .join(Media, Media.show_id == ShowModel.id)
                .where(Media.media_type == "episode", ShowModel.tmdb_id.isnot(None), has_items_filter)
                .distinct()
            )
            shows = show_q.all()

            ep_q = await db.execute(
                select(Media.id, Media.episode_number, Media.season_number, ShowModel.tmdb_id.label("show_tmdb_id"))
                .join(ShowModel, Media.show_id == ShowModel.id)
                .where(
                    Media.media_type == "episode",
                    Media.season_number.isnot(None),
                    Media.episode_number.isnot(None),
                    ShowModel.tmdb_id.isnot(None),
                    has_items_filter,
                )
                .distinct()
            )
            eps = ep_q.all()

            # Series-type media (a show sitting in a list as a whole, #235):
            # the list cards read MediaTranslation on the Media row itself,
            # plus ShowTranslation on the linked Show row when one exists -
            # cover both. The episode-based show query above misses these
            # when the user never collected/watched an episode.
            series_q = await db.execute(
                select(Media.id, Media.tmdb_id)
                .where(Media.media_type == "series", Media.tmdb_id.isnot(None), has_items_filter)
                .distinct()
            )
            series_rows = series_q.all()

            series_show_q = await db.execute(
                select(ShowModel.id, ShowModel.tmdb_id)
                .join(Media, or_(Media.show_id == ShowModel.id, Media.tmdb_id == ShowModel.tmdb_id))
                .where(Media.media_type == "series", ShowModel.tmdb_id.isnot(None), has_items_filter)
                .distinct()
            )
            shows = list({tuple(r) for r in [*shows, *series_show_q.all()]})

        season_map: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
        for media_id, ep_num, season_num, show_tmdb_id in eps:
            season_map[(show_tmdb_id, season_num)].append((media_id, ep_num))

        total = len(movies) + len(shows) + len(season_map) + len(series_rows)
        state["total"] = total
        if total == 0:
            return

        # ── 2. Fetch all translations from TMDB in parallel ───────────────────
        sem = asyncio.Semaphore(5)

        # Collected results written to DB after all fetches complete
        movie_results: list[tuple[int, dict]] = []   # (media_id, data)
        show_results: list[tuple[int, dict]] = []    # (show_id, data)
        series_results: list[tuple[int, dict]] = []  # (media_id, show data)
        season_results: list[tuple[list[tuple[int, int]], dict]] = []  # (ep_list, season_data)

        async def fetch_movie(media_id: int, tmdb_id: int) -> None:
            async with sem:
                if not state.get("abort"):
                    try:
                        data = await tmdb_client.get_movie_light(tmdb_id, api_key=tmdb_key, language=language)
                        movie_results.append((media_id, data))
                    except Exception:
                        pass
            state["progress"] += 1

        async def fetch_show(show_id: int, show_tmdb_id: int) -> None:
            async with sem:
                if not state.get("abort"):
                    try:
                        data = await tmdb_client.get_show_light(show_tmdb_id, api_key=tmdb_key, language=language)
                        show_results.append((show_id, data))
                    except Exception:
                        pass
            state["progress"] += 1

        async def fetch_series_media(media_id: int, tmdb_id: int) -> None:
            async with sem:
                if not state.get("abort"):
                    try:
                        data = await tmdb_client.get_show_light(tmdb_id, api_key=tmdb_key, language=language)
                        series_results.append((media_id, data))
                    except Exception:
                        pass
            state["progress"] += 1

        async def fetch_season(show_tmdb_id: int, season_num: int, ep_list: list[tuple[int, int]]) -> None:
            async with sem:
                if not state.get("abort"):
                    try:
                        data = await tmdb_client.get_season(show_tmdb_id, season_num, api_key=tmdb_key, language=language)
                        season_results.append((ep_list, data))
                    except Exception:
                        pass
            state["progress"] += 1

        await asyncio.gather(
            *[fetch_movie(mid, tid) for mid, tid in movies],
            *[fetch_show(sid, stid) for sid, stid in shows],
            *[fetch_series_media(mid, tid) for mid, tid in series_rows],
            *[fetch_season(stid, snum, ep_list) for (stid, snum), ep_list in season_map.items()],
        )

        # ── 3. Write collected results to DB in one batch ─────────────────────
        async with AsyncSessionLocal() as db:
            for media_id, data in movie_results:
                await upsert_media_translation(
                    db, media_id, language,
                    data.get("title"), data.get("overview"),
                    data.get("tagline"), data.get("poster_path"),
                )
            for show_id, data in show_results:
                await upsert_show_translation(
                    db, show_id, language,
                    data.get("name"), data.get("overview"),
                    data.get("tagline"), data.get("poster_path"),
                )
            for media_id, data in series_results:
                await upsert_media_translation(
                    db, media_id, language,
                    data.get("name"), data.get("overview"),
                    data.get("tagline"), data.get("poster_path"),
                )
            for ep_list, season_data in season_results:
                ep_by_num = {ep["episode_number"]: ep for ep in (season_data.get("episodes") or [])}
                for media_id, ep_num in ep_list:
                    ep_data = ep_by_num.get(ep_num)
                    if ep_data:
                        await upsert_media_translation(
                            db, media_id, language,
                            ep_data.get("name"), ep_data.get("overview"),
                            None, ep_data.get("still_path"),
                        )
            await db.commit()

    except Exception as e:
        state["error"] = str(e)
    finally:
        state["running"] = False
        state["done"] = True


# ─────────────────────────────────────────────────────────────────────────────

@router.get("/avatar/{user_id}")
@reader
async def get_avatar(
    user_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    user, _ = await _check_profile_access(user_id, current_user, db)

    result = await db.execute(select(UserProfileData).where(UserProfileData.user_id == user_id))
    profile = result.scalar_one_or_none()
    name = profile.avatar_path if profile else None
    path = settings.data_dir / "avatars" / name if name in (f"{user_id}.jpg", f"{user_id}.png", f"{user_id}.webp") else None
    headers = {"Cache-Control": "private, no-cache", "Vary": "Authorization, Cookie"}
    if not path or not path.is_file() or path.is_symlink():
        initial = escape((user.username.strip()[:1] or "?").upper())
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 140 140"><rect width="140" height="140" fill="#2b435a"/><text x="70" y="92" text-anchor="middle" fill="#badcf5" font-family="sans-serif" font-size="70" font-weight="700">{initial}</text></svg>'
        from core.http_cache import etag_matches, weak_etag_for_bytes
        etag = weak_etag_for_bytes(svg.encode("utf-8"))
        headers["ETag"] = etag
        if etag_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=304, headers=headers)
        return Response(svg, media_type="image/svg+xml", headers=headers)

    ext = path.suffix.lstrip(".")
    media_type = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(ext, "image/jpeg")
    return FileResponse(str(path), media_type=media_type, headers=headers)


@router.get("/search")
@reader
async def search_users(
    q: str = "",
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    """Unlike viewing a single profile/list by ID, this is a directory-style
    enumeration of every public user matching a pattern, so it
    stays behind real authentication regardless of the enable_logged_out_navigation
    toggle, there's no anonymous "browse all public users" use case to support."""
    if len(q.strip()) < 1:
        return {"results": []}

    pattern = f"%{q.strip()}%"

    # Match on account name, only public profiles (+ own profile)
    users_q = await db.execute(
        select(User, UserProfileData)
        .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
        .where(
            User.username.ilike(pattern),
            (UserProfileData.privacy_level == PrivacyLevel.public)
            | (User.id == current_user.id),
        )
        .order_by(User.username)
        .limit(24)
    )
    rows = users_q.all()
    if not rows:
        return {"results": []}

    user_ids = [u.id for u, _ in rows]

    # Batch stats
    movies_q = await db.execute(
        select(WatchEvent.user_id, func.count(func.distinct(WatchEvent.media_id)))
        .join(Media, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id.in_(user_ids), WatchEvent.completed == True, Media.media_type == "movie")
        .group_by(WatchEvent.user_id)
    )
    movies_map = dict(movies_q.all())

    shows_q = await db.execute(
        select(WatchEvent.user_id, func.count(func.distinct(ShowModel.id)))
        .join(Media, WatchEvent.media_id == Media.id)
        .join(ShowModel, Media.show_id == ShowModel.id)
        .where(WatchEvent.user_id.in_(user_ids), WatchEvent.completed == True)
        .group_by(WatchEvent.user_id)
    )
    shows_map = dict(shows_q.all())

    collected_q = await db.execute(
        select(Collection.user_id, func.count(func.distinct(Collection.media_id)))
        .where(Collection.user_id.in_(user_ids))
        .group_by(Collection.user_id)
    )
    collected_map = dict(collected_q.all())

    rated_q = await db.execute(
        select(Rating.user_id, func.count(Rating.id))
        .where(Rating.user_id.in_(user_ids), Rating.rating.isnot(None))
        .group_by(Rating.user_id)
    )
    rated_map = dict(rated_q.all())

    followers_q = await db.execute(
        select(Follow.following_id, func.count(Follow.id))
        .where(Follow.following_id.in_(user_ids))
        .group_by(Follow.following_id)
    )
    followers_map = dict(followers_q.all())

    # Which of these users is the current viewer already following?
    following_set: set[int] = set()
    if current_user:
        fol_q = await db.execute(
            select(Follow.following_id)
            .where(Follow.follower_id == current_user.id, Follow.following_id.in_(user_ids))
        )
        following_set = {row[0] for row in fol_q.all()}

    results = []
    for u, p in rows:
        display_name = u.username
        results.append({
            "id": u.id,
            "username": u.username,
            "display_name": display_name,
            "avatar_url": f"/profile/avatar/{u.id}" if (p and p.avatar_path) else None,
            "country": p.country if p else None,
            "movies_watched": movies_map.get(u.id, 0),
            "shows_watched": shows_map.get(u.id, 0),
            "total_collected": collected_map.get(u.id, 0),
            "total_rated": rated_map.get(u.id, 0),
            "follower_count": followers_map.get(u.id, 0),
            "is_following": u.id in following_set,
            "is_self": current_user is not None and current_user.id == u.id,
        })

    return {"results": results}


@router.post("/{user_id}/follow")
async def follow_user(
    user_id: int,
    background: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    from core import profile_social

    if current_user.id == user_id:
        raise HTTPException(status_code=400, detail="You cannot follow yourself.")
    target = await db.execute(
        select(User.id)
        .join(UserProfileData, UserProfileData.user_id == User.id)
        .where(User.id == user_id, UserProfileData.privacy_level == PrivacyLevel.public)
        .with_for_update(of=User, read=True, key_share=True)
    )
    if not target.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Public profile not found.")
    await profile_social.add_follow(db, background, current_user.id, user_id)
    return {"status": "following"}


@router.delete("/{user_id}/follow")
async def unfollow_user(
    user_id: int,
    background: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    from core import profile_social

    await profile_social.remove_follow(db, background, current_user.id, user_id)
    return {"status": "unfollowed"}


@router.get('/{user_id}/redirect-target')
@reader
async def profile_redirect_target(
    user_id: int,
    db: Annotated[AsyncSession, Depends(get_db, scope='function')],
    current_user: Annotated[User | None, Depends(get_optional_user_or_api_key)],
    response: Response,
) -> dict[str, str]:
    row = (await db.execute(select(User.username, UserProfileData.privacy_level).outerjoin(
        UserProfileData, UserProfileData.user_id == User.id).where(User.id == user_id))).one_or_none()
    if current_user is None:
        enabled = await db.scalar(select(GlobalSettings.enable_logged_out_navigation).where(GlobalSettings.id == 1))
        if not enabled:
            raise HTTPException(404, 'User not found')
    if row is None:
        raise HTTPException(404, 'User not found')
    await _require_profile_access(user_id, current_user, db, row.privacy_level)
    response.headers['Cache-Control'] = 'private, no-store'
    return {'username': row.username}


@router.get("/{user_id}", response_model=schemas.PublicProfileResponse)
@reader
async def get_public_profile(
    user_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User | None = Depends(get_optional_user_or_api_key),
):
    user, profile = await _check_profile_access(user_id, current_user, db)
    is_owner = current_user and current_user.id == user_id
    is_admin = current_user and current_user.is_admin

    # --- Stats ---
    watched_q = await db.execute(
        select(func.count(func.distinct(WatchEvent.media_id)))
        .where(WatchEvent.user_id == user_id, WatchEvent.completed == True)
    )
    total_watched = watched_q.scalar_one()

    collected_q = await db.execute(
        select(func.count(func.distinct(Collection.media_id)))
        .where(Collection.user_id == user_id)
    )
    total_collected = collected_q.scalar_one()

    movies_q = await db.execute(
        select(func.count(func.distinct(WatchEvent.media_id)))
        .join(Media, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, WatchEvent.completed == True, Media.media_type == "movie")
    )
    movies_watched = movies_q.scalar_one()

    shows_q = await db.execute(
        select(func.count(func.distinct(ShowModel.id)))
        .join(Media, Media.show_id == ShowModel.id)
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, WatchEvent.completed == True)
    )
    shows_watched = shows_q.scalar_one()

    rated_q = await db.execute(
        select(func.count(Rating.id))
        .where(Rating.user_id == user_id, Rating.rating.isnot(None))
    )
    total_rated = rated_q.scalar_one()

    # --- Recently Watched Movies ---
    rw_movies_q = await db.execute(
        select(WatchEvent, Media)
        .join(Media, WatchEvent.media_id == Media.id)
        .where(
            WatchEvent.user_id == user_id,
            WatchEvent.completed == True,
            Media.media_type == "movie",
            WatchEvent.watched_at.isnot(None),
        )
        .order_by(WatchEvent.watched_at.desc())
        .limit(12)
    )
    recently_watched_movies = [
        {
            "tmdb_id": media.tmdb_id,
            "media_type": "movie",
            "title": media.title,
            "poster_path": media.poster_path,
            "watched_at": we.watched_at.isoformat(),
        }
        for we, media in rw_movies_q.all()
    ]

    # --- Recently Watched Shows (episodes) ---
    # One card per show, not per episode - a binge session shouldn't fill the
    # whole rail with the same show.
    latest_episode_per_show = _latest_episode_per_show_subquery(user_id)

    rw_shows_q = await db.execute(
        select(WatchEvent, Media, ShowModel)
        .join(latest_episode_per_show, WatchEvent.id == latest_episode_per_show.c.we_id)
        .join(Media, WatchEvent.media_id == Media.id)
        .outerjoin(ShowModel, Media.show_id == ShowModel.id)
        .order_by(WatchEvent.watched_at.desc())
        .limit(12)
    )
    recently_watched_shows = [
        {
            "tmdb_id": media.tmdb_id,
            "media_type": "episode",
            "title": media.title,
            "backdrop_path": show.backdrop_path if show else media.backdrop_path,
            "poster_path": show.poster_path if show else media.poster_path,
            "watched_at": we.watched_at.isoformat(),
            "show_title": show.title if show else None,
            "show_tmdb_id": show.tmdb_id if show else None,
            "show_tvdb_id": show.tvdb_id if show else None,
            "season_number": media.season_number,
            "episode_number": media.episode_number,
        }
        for we, media, show in rw_shows_q.all()
    ]

    # --- Top Rated Movies ---
    tr_movies_q = await db.execute(
        select(Rating, Media)
        .join(Media, Rating.media_id == Media.id)
        .where(
            Rating.user_id == user_id,
            Rating.season_number.is_(None),
            Media.media_type == "movie",
            Rating.rating.isnot(None),
        )
        .order_by(Rating.rating.desc())
        .limit(16)
    )
    top_rated_movies = [
        {
            "tmdb_id": media.tmdb_id,
            "media_type": "movie",
            "title": media.title,
            "poster_path": media.poster_path,
            "user_rating": rating.rating,
        }
        for rating, media in tr_movies_q.all()
    ]

    # --- Top Rated Shows ---
    tr_shows_q = await db.execute(
        select(Rating, Media, ShowModel)
        .join(Media, Rating.media_id == Media.id)
        .outerjoin(ShowModel, (Media.media_type == "series") & (Media.tmdb_id == ShowModel.tmdb_id))
        .where(
            Rating.user_id == user_id,
            Rating.season_number.is_(None),
            Media.media_type == "series",
            Rating.rating.isnot(None),
        )
        .order_by(Rating.rating.desc())
        .limit(16)
    )
    top_rated_shows = [
        {
            "tmdb_id": media.tmdb_id,
            "media_type": "series",
            "title": media.title,
            "poster_path": show.poster_path if show else media.poster_path,
            "user_rating": rating.rating,
        }
        for rating, media, show in tr_shows_q.all()
    ]

    # --- Recent Comments ---
    recent_comments_q = await db.execute(
        select(CommentModel)
        .where(CommentModel.user_id == user_id)
        .order_by(CommentModel.created_at.desc())
        .limit(5)
    )
    comments_list = recent_comments_q.scalars().all()

    # Batch resolve titles for comments
    show_tmdb_ids = list({c.tmdb_id for c in comments_list if c.media_type in ("series", "season", "episode")})
    movie_tmdb_ids = list({c.tmdb_id for c in comments_list if c.media_type == "movie"})

    show_titles: dict[int, tuple[str, str | None]] = {}
    movie_titles: dict[int, tuple[str, str | None]] = {}

    if show_tmdb_ids:
        sq = await db.execute(
            select(ShowModel.tmdb_id, ShowModel.title, ShowModel.poster_path)
            .where(ShowModel.tmdb_id.in_(show_tmdb_ids))
        )
        for tmdb_id, title, poster_path in sq.all():
            show_titles[tmdb_id] = (title, poster_path)

    if movie_tmdb_ids:
        mq = await db.execute(
            select(Media.tmdb_id, Media.title, Media.poster_path)
            .where(Media.tmdb_id.in_(movie_tmdb_ids), Media.media_type == "movie")
            .group_by(Media.tmdb_id, Media.title, Media.poster_path)
        )
        for tmdb_id, title, poster_path in mq.all():
            movie_titles[tmdb_id] = (title, poster_path)

    recent_comments = []
    for c in comments_list:
        if c.media_type in ("series", "season", "episode"):
            info = show_titles.get(c.tmdb_id)
        else:
            info = movie_titles.get(c.tmdb_id)
        recent_comments.append({
            "id": c.id,
            "content": c.content,
            "media_type": c.media_type,
            "tmdb_id": c.tmdb_id,
            "season_number": c.season_number,
            "episode_number": c.episode_number,
            "title": info[0] if info else None,
            "poster_path": info[1] if info else None,
            "created_at": c.created_at.isoformat(),
        })

    # --- Followers / Following ---
    from core.profile_social import counts_for_profile

    follower_count, following_count = await counts_for_profile(db, user_id)

    # Preview: up to 8 of each, with display_name and avatar
    followers_stmt = (
        select(User, UserProfileData)
        .join(Follow, Follow.follower_id == User.id)
        .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
        .where(Follow.following_id == user_id)
        .order_by(Follow.created_at.desc())
        .limit(8)
    )
    if not (is_owner or is_admin):
        followers_stmt = followers_stmt.where(UserProfileData.privacy_level == PrivacyLevel.public)
    followers_q = await db.execute(followers_stmt)
    followers_preview = [
        {
            "id": u.id,
            "display_name": u.username,
            "avatar_url": f"/profile/avatar/{u.id}" if (p and p.avatar_path) else None,
        }
        for u, p in followers_q.all()
    ]

    following_stmt = (
        select(User, UserProfileData)
        .join(Follow, Follow.following_id == User.id)
        .outerjoin(UserProfileData, UserProfileData.user_id == User.id)
        .where(Follow.follower_id == user_id)
        .order_by(Follow.created_at.desc())
        .limit(8)
    )
    if not (is_owner or is_admin):
        following_stmt = following_stmt.where(UserProfileData.privacy_level == PrivacyLevel.public)
    following_q = await db.execute(following_stmt)
    following_preview = [
        {
            "id": u.id,
            "display_name": u.username,
            "avatar_url": f"/profile/avatar/{u.id}" if (p and p.avatar_path) else None,
        }
        for u, p in following_q.all()
    ]

    is_following = False
    is_mutual_follow = False
    if current_user and current_user.id != user_id:
        follow_check = await db.execute(
            select(Follow).where(Follow.follower_id == current_user.id, Follow.following_id == user_id)
        )
        is_following = follow_check.scalar_one_or_none() is not None
        if is_following:
            follow_back = await db.execute(
                select(Follow).where(Follow.follower_id == user_id, Follow.following_id == current_user.id)
            )
            is_mutual_follow = follow_back.scalar_one_or_none() is not None

    # --- Lists ---
    lists_query = (
        select(
            ListModel.id,
            ListModel.name,
            ListModel.description,
            ListModel.privacy_level,
            ListModel.updated_at,
            func.count(ListModel.items).label("item_count"),
        )
        .outerjoin(ListModel.items)
        .where(ListModel.user_id == user_id)
        .group_by(ListModel.id)
        .order_by(ListModel.updated_at.desc())
    )
    if not (is_owner or is_admin):
        # Mutual follows also get this user's friends-only lists (#210).
        visible = [PrivacyLevel.public]
        if is_mutual_follow:
            visible.append(PrivacyLevel.friends_only)
        lists_query = lists_query.where(ListModel.privacy_level.in_(visible))

    lists_result = await db.execute(lists_query)
    lists_rows = lists_result.all()
    list_ids = [row.id for row in lists_rows]

    # Fetch up to 3 preview posters per list using ROW_NUMBER
    posters_by_list: dict[int, list[dict]] = {}
    if list_ids:
        ShowAlias = aliased(ShowModel)
        rn = func.row_number().over(
            partition_by=ListItem.list_id,
            order_by=ListItem.added_at,
        ).label("rn")
        poster_col = case(
            (Media.poster_path.isnot(None), Media.poster_path),
            else_=ShowAlias.poster_path,
        ).label("poster")
        inner = (
            select(ListItem.list_id, poster_col, Media.adult, rn)
            .join(Media, ListItem.media_id == Media.id)
            .outerjoin(ShowAlias, ShowAlias.tmdb_id == Media.tmdb_id)
            .where(ListItem.list_id.in_(list_ids))
        ).subquery()
        posters_q = await db.execute(
            select(inner.c.list_id, inner.c.poster, inner.c.adult)
            .where(inner.c.rn <= 3)
            .where(inner.c.poster.isnot(None))
        )
        for row in posters_q.all():
            posters_by_list.setdefault(row.list_id, []).append({"url": row.poster, "adult": row.adult})

    user_lists = [
        {
            "id": row.id,
            "name": row.name,
            "description": row.description,
            "privacy_level": row.privacy_level.value,
            "item_count": row.item_count,
            "updated_at": row.updated_at.isoformat(),
            "preview_posters": posters_by_list.get(row.id, []),
        }
        for row in lists_rows
    ]

    # Keep the response label compatible with clients; account name is the sole name.
    display_name = user.username

    return {
        "id": user.id,
        "username": user.username,
        "display_name": display_name,
        "avatar_url": f"/profile/avatar/{user.id}" if (profile and profile.avatar_path) else None,
        "background_crop": profile.background_crop if profile else None,
        "background_url": await profile_background_url(db,profile),
        "bio": profile.bio if profile else None,
        "profile_color": profile.profile_color if profile else "#3db4f2",
        "country": profile.country if profile else None,
        "created_at": user.created_at,
        "total_watched": total_watched,
        "total_collected": total_collected,
        "movies_watched": movies_watched,
        "shows_watched": shows_watched,
        "total_rated": total_rated,
        "recently_watched_movies": recently_watched_movies,
        "recently_watched_shows": recently_watched_shows,
        "top_rated_movies": top_rated_movies,
        "top_rated_shows": top_rated_shows,
        "recent_comments": recent_comments,
        "lists": user_lists,
        "follower_count": follower_count,
        "following_count": following_count,
        "followers": followers_preview,
        "following": following_preview,
        "is_following": is_following,
    }


_TOP_RATED_PAGE_SIZE = 24


@router.get("/{user_id}/top-rated-movies")
@reader
async def get_top_rated_movies(
    user_id: int,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    await _check_profile_access(user_id, current_user, db)

    base_q = (
        select(Rating, Media)
        .join(Media, Rating.media_id == Media.id)
        .where(
            Rating.user_id == user_id,
            Rating.season_number.is_(None),
            Media.media_type == "movie",
            Rating.rating.isnot(None),
        )
    )
    total = (await db.execute(select(func.count()).select_from(base_q.subquery()))).scalar_one()

    rows = (await db.execute(
        base_q.order_by(Rating.rating.desc(), Rating.rated_at.desc(), Rating.id.desc())
        .offset((page - 1) * _TOP_RATED_PAGE_SIZE)
        .limit(_TOP_RATED_PAGE_SIZE)
    )).all()

    results = [
        {
            "tmdb_id": media.tmdb_id,
            "media_type": "movie",
            "title": media.title,
            "poster_path": media.poster_path,
            "user_rating": rating.rating,
        }
        for rating, media in rows
    ]
    return {
        "page": page,
        "total_pages": max(1, (total + _TOP_RATED_PAGE_SIZE - 1) // _TOP_RATED_PAGE_SIZE),
        "total_results": total,
        "results": results,
    }


@router.get("/{user_id}/top-rated-shows")
@reader
async def get_top_rated_shows(
    user_id: int,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    await _check_profile_access(user_id, current_user, db)

    base_q = (
        select(Rating, Media, ShowModel)
        .join(Media, Rating.media_id == Media.id)
        .outerjoin(ShowModel, (Media.media_type == "series") & (Media.tmdb_id == ShowModel.tmdb_id))
        .where(
            Rating.user_id == user_id,
            Rating.season_number.is_(None),
            Media.media_type == "series",
            Rating.rating.isnot(None),
        )
    )
    total = (await db.execute(select(func.count()).select_from(base_q.subquery()))).scalar_one()

    rows = (await db.execute(
        base_q.order_by(Rating.rating.desc(), Rating.rated_at.desc(), Rating.id.desc())
        .offset((page - 1) * _TOP_RATED_PAGE_SIZE)
        .limit(_TOP_RATED_PAGE_SIZE)
    )).all()

    results = [
        {
            "tmdb_id": media.tmdb_id,
            "media_type": "series",
            "title": media.title,
            "poster_path": show.poster_path if show else media.poster_path,
            "user_rating": rating.rating,
        }
        for rating, media, show in rows
    ]
    return {
        "page": page,
        "total_pages": max(1, (total + _TOP_RATED_PAGE_SIZE - 1) // _TOP_RATED_PAGE_SIZE),
        "total_results": total,
        "results": results,
    }


_RECENTLY_WATCHED_PAGE_SIZE = 24


@router.get("/{user_id}/recently-watched-movies")
@reader
async def get_recently_watched_movies(
    user_id: int,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    await _check_profile_access(user_id, current_user, db)

    base_q = (
        select(WatchEvent, Media)
        .join(Media, WatchEvent.media_id == Media.id)
        .where(
            WatchEvent.user_id == user_id,
            WatchEvent.completed == True,
            Media.media_type == "movie",
            WatchEvent.watched_at.isnot(None),
        )
    )
    total = (await db.execute(select(func.count()).select_from(base_q.subquery()))).scalar_one()

    rows = (await db.execute(
        base_q.order_by(WatchEvent.watched_at.desc(), WatchEvent.id.desc())
        .offset((page - 1) * _RECENTLY_WATCHED_PAGE_SIZE)
        .limit(_RECENTLY_WATCHED_PAGE_SIZE)
    )).all()

    results = [
        {
            "tmdb_id": media.tmdb_id,
            "media_type": "movie",
            "title": media.title,
            "poster_path": media.poster_path,
            "watched_at": we.watched_at.isoformat(),
        }
        for we, media in rows
    ]
    return {
        "page": page,
        "total_pages": max(1, (total + _RECENTLY_WATCHED_PAGE_SIZE - 1) // _RECENTLY_WATCHED_PAGE_SIZE),
        "total_results": total,
        "results": results,
    }


@router.get("/{user_id}/recently-watched-shows")
@reader
async def get_recently_watched_shows(
    user_id: int,
    page: int = Query(1, ge=1),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    await _check_profile_access(user_id, current_user, db)

    latest_episode_per_show = _latest_episode_per_show_subquery(user_id)
    base_q = (
        select(WatchEvent, Media, ShowModel)
        .join(latest_episode_per_show, WatchEvent.id == latest_episode_per_show.c.we_id)
        .join(Media, WatchEvent.media_id == Media.id)
        .outerjoin(ShowModel, Media.show_id == ShowModel.id)
    )
    total = (await db.execute(select(func.count()).select_from(base_q.subquery()))).scalar_one()

    rows = (await db.execute(
        base_q.order_by(WatchEvent.watched_at.desc(), WatchEvent.id.desc())
        .offset((page - 1) * _RECENTLY_WATCHED_PAGE_SIZE)
        .limit(_RECENTLY_WATCHED_PAGE_SIZE)
    )).all()

    results = [
        {
            "tmdb_id": media.tmdb_id,
            "media_type": "episode",
            "title": media.title,
            "poster_path": show.poster_path if show else media.poster_path,
            "watched_at": we.watched_at.isoformat(),
            "show_title": show.title if show else None,
            "show_tmdb_id": show.tmdb_id if show else None,
            "show_tvdb_id": show.tvdb_id if show else None,
            "season_number": media.season_number,
            "episode_number": media.episode_number,
        }
        for we, media, show in rows
    ]
    return {
        "page": page,
        "total_pages": max(1, (total + _RECENTLY_WATCHED_PAGE_SIZE - 1) // _RECENTLY_WATCHED_PAGE_SIZE),
        "total_results": total,
        "results": results,
    }


@router.get("/{user_id}/stats")
@reader
async def get_user_stats(
    user_id: int,
    since: Optional[DateType] = None,
    until: Optional[DateType] = None,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user_or_api_key),
):
    await _check_profile_access(user_id, current_user, db)

    # Date range filters applied to all WatchEvent queries
    date_filters = [WatchEvent.completed == True]
    if since:
        date_filters.append(WatchEvent.watched_at >= since)
    if until:
        date_filters.append(WatchEvent.watched_at < until + TimeDelta(days=1))
    # Additional filter for anything bucketed/grouped by watched_at (activity charts,
    # weekday distribution, weeks-active count) — an unknown-dated event can't be
    # placed on a timeline, so it's excluded there while still counting in plain totals.
    dated_event_filters = [*date_filters, WatchEvent.watched_at.isnot(None)]

    # Activity granularity: daily for ranges ≤ 62 days, monthly otherwise
    if since and until:
        use_daily = (until - since).days <= 62
    else:
        use_daily = False
    activity_fmt = "YYYY-MM-DD" if use_daily else "YYYY-MM"

    # ── Watching ────────────────────────────────────────────────────────────
    movies_q = await db.execute(
        select(func.count(func.distinct(WatchEvent.media_id)))
        .join(Media, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, Media.media_type == "movie", *date_filters)
    )
    movies_watched = movies_q.scalar_one()

    episodes_q = await db.execute(
        select(func.count(func.distinct(WatchEvent.media_id)))
        .join(Media, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, Media.media_type == "episode", *date_filters)
    )
    episodes_watched = episodes_q.scalar_one()

    shows_q = await db.execute(
        select(func.count(func.distinct(ShowModel.id)))
        .join(Media, Media.show_id == ShowModel.id)
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, *date_filters)
    )
    shows_watched = shows_q.scalar_one()

    from sqlalchemy import Integer as SAInteger
    from sqlalchemy.types import Text as SAText
    # Episodes store runtime in tmdb_data['runtime']; movies use Media.runtime.
    # JSON (non-JSONB) has no .astext; cast to Text first, guard against JSON "null".
    json_runtime = func.cast(
        func.nullif(func.cast(Media.tmdb_data["runtime"], SAText), "null"),
        SAInteger,
    )
    effective_runtime = func.coalesce(Media.runtime, json_runtime)
    watch_time_q = await db.execute(
        select(func.coalesce(func.sum(effective_runtime), 0))
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, Media.media_type.in_(["movie", "episode"]), *date_filters)
    )
    total_watch_minutes = watch_time_q.scalar_one() or 0

    movie_watch_time_q = await db.execute(
        select(func.coalesce(func.sum(effective_runtime), 0))
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, Media.media_type == "movie", *date_filters)
    )
    movie_watch_minutes = movie_watch_time_q.scalar_one() or 0

    show_watch_time_q = await db.execute(
        select(func.coalesce(func.sum(effective_runtime), 0))
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, Media.media_type == "episode", *date_filters)
    )
    show_watch_minutes = show_watch_time_q.scalar_one() or 0

    # Activity — GROUP BY must use the expression, not the label alias (PostgreSQL requirement)
    activity_expr = func.to_char(WatchEvent.watched_at, activity_fmt)
    activity_q = await db.execute(
        select(
            activity_expr.label("period"),
            Media.media_type,
            func.count(func.distinct(WatchEvent.media_id)).label("cnt"),
        )
        .join(Media, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, Media.media_type.in_(["movie", "episode"]), *dated_event_filters)
        .group_by(activity_expr, Media.media_type)
        .order_by(activity_expr)
    )
    activity_rows = activity_q.all()
    activity_map: dict[str, dict] = {}
    for period_key, mtype, cnt in activity_rows:
        if period_key not in activity_map:
            activity_map[period_key] = {"month": period_key, "movies": 0, "episodes": 0}
        if mtype == "movie":
            activity_map[period_key]["movies"] = cnt
        else:
            activity_map[period_key]["episodes"] = cnt
    watch_activity = sorted(activity_map.values(), key=lambda x: x["month"])

    # Watch time per period (same granularity as activity)
    watch_time_activity_q = await db.execute(
        select(
            activity_expr.label("period"),
            Media.media_type,
            func.coalesce(func.sum(effective_runtime), 0).label("minutes"),
        )
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, Media.media_type.in_(["movie", "episode"]), *dated_event_filters)
        .group_by(activity_expr, Media.media_type)
        .order_by(activity_expr)
    )
    watch_time_map: dict[str, dict] = {}
    for period_key, mtype, minutes in watch_time_activity_q.all():
        if period_key not in watch_time_map:
            watch_time_map[period_key] = {"month": period_key, "movie_minutes": 0, "show_minutes": 0}
        if mtype == "movie":
            watch_time_map[period_key]["movie_minutes"] = int(minutes)
        else:
            watch_time_map[period_key]["show_minutes"] = int(minutes)
    watch_time_activity = sorted(watch_time_map.values(), key=lambda x: x["month"])

    # Average watches per weekday (0=Sun … 6=Sat)
    dow_expr = func.extract("dow", WatchEvent.watched_at)
    dow_q = await db.execute(
        select(
            dow_expr.label("dow"),
            func.count(func.distinct(WatchEvent.media_id)).label("cnt"),
        )
        .join(Media, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, Media.media_type.in_(["movie", "episode"]), *dated_event_filters)
        .group_by(dow_expr)
        .order_by(dow_expr)
    )
    dow_raw = {int(row.dow): row.cnt for row in dow_q.all()}

    # Count distinct weeks to normalise
    weeks_q = await db.execute(
        select(func.count(func.distinct(func.to_char(WatchEvent.watched_at, "IYYY-IW"))))
        .join(Media, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, Media.media_type.in_(["movie", "episode"]), *dated_event_filters)
    )
    total_weeks = max(weeks_q.scalar_one() or 1, 1)
    day_names = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    weekday_activity = [
        {"day": day_names[i], "avg": round(dow_raw.get(i, 0) / total_weeks, 2)}
        for i in range(7)
    ]

    # ── Genre Activity ───────────────────────────────────────────────────────
    # Movies Genres
    movie_genres_q = await db.execute(
        select(Media.tmdb_data["genres"])
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(
            WatchEvent.user_id == user_id,
            Media.media_type == "movie",
            Media.tmdb_data["genres"].isnot(None),
            *date_filters
        )
    )
    movie_genre_counts = {}
    for (genres_list,) in movie_genres_q.all():
        if genres_list:
            for g in genres_list:
                name = g["name"] if isinstance(g, dict) else g
                movie_genre_counts[name] = movie_genre_counts.get(name, 0) + 1

    # Shows Genres
    show_genres_q = await db.execute(
        select(ShowModel.tmdb_data["genres"])
        .join(Media, Media.show_id == ShowModel.id)
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(
            WatchEvent.user_id == user_id,
            Media.media_type == "episode",
            ShowModel.tmdb_data["genres"].isnot(None),
            *date_filters
        )
    )
    show_genre_counts = {}
    for (genres_list,) in show_genres_q.all():
        if genres_list:
            for g in genres_list:
                name = g["name"] if isinstance(g, dict) else g
                show_genre_counts[name] = show_genre_counts.get(name, 0) + 1

    top_movie_genres = sorted(
        [{"name": k, "count": v} for k, v in movie_genre_counts.items()],
        key=lambda x: x["count"],
        reverse=True,
    )[:10]

    top_show_genres = sorted(
        [{"name": k, "count": v} for k, v in show_genre_counts.items()],
        key=lambda x: x["count"],
        reverse=True,
    )[:10]

    # ── Rating date filters mirror the watch event date filters but on rated_at
    rating_date_filters = []
    if since:
        rating_date_filters.append(Rating.rated_at >= since)
    if until:
        rating_date_filters.append(Rating.rated_at < until + TimeDelta(days=1))

    rating_dist_q = await db.execute(
        select(Rating.rating, func.count(Rating.id).label("cnt"))
        .where(Rating.user_id == user_id, Rating.rating.isnot(None), *rating_date_filters)
        .group_by(Rating.rating)
        .order_by(Rating.rating)
    )
    rating_distribution = [
        {"rating": float(r), "count": c} for r, c in rating_dist_q.all()
    ]

    avg_movie_rating_q = await db.execute(
        select(func.avg(Rating.rating))
        .join(Media, Rating.media_id == Media.id)
        .where(Rating.user_id == user_id, Rating.rating.isnot(None), Media.media_type == "movie", *rating_date_filters)
    )
    avg_movie_rating = avg_movie_rating_q.scalar_one()
    avg_movie_rating = round(float(avg_movie_rating), 2) if avg_movie_rating else None

    avg_show_rating_q = await db.execute(
        select(func.avg(Rating.rating))
        .join(Media, Rating.media_id == Media.id)
        .where(Rating.user_id == user_id, Rating.rating.isnot(None), Media.media_type == "series", *rating_date_filters)
    )
    avg_show_rating = avg_show_rating_q.scalar_one()
    avg_show_rating = round(float(avg_show_rating), 2) if avg_show_rating else None

    # ── Collection ───────────────────────────────────────────────────────────
    movies_collected_q = await db.execute(
        select(func.count(func.distinct(Collection.media_id)))
        .join(Media, Collection.media_id == Media.id)
        .where(Collection.user_id == user_id, Media.media_type == "movie")
    )
    movies_collected = movies_collected_q.scalar_one()

    episodes_collected_q = await db.execute(
        select(func.count(func.distinct(Collection.media_id)))
        .join(Media, Collection.media_id == Media.id)
        .where(Collection.user_id == user_id, Media.media_type == "episode")
    )
    episodes_collected = episodes_collected_q.scalar_one()

    shows_collected_q = await db.execute(
        select(func.count(func.distinct(ShowModel.id)))
        .join(Media, Media.show_id == ShowModel.id)
        .join(Collection, Collection.media_id == Media.id)
        .where(Collection.user_id == user_id)
    )
    shows_collected = shows_collected_q.scalar_one()

    # Unwatched movies in collection
    watched_movie_ids_sub = (
        select(WatchEvent.media_id)
        .join(Media, WatchEvent.media_id == Media.id)
        .where(WatchEvent.user_id == user_id, WatchEvent.completed == True, Media.media_type == "movie")
        .scalar_subquery()
    )
    unwatched_movies_q = await db.execute(
        select(func.count(func.distinct(Collection.media_id)))
        .join(Media, Collection.media_id == Media.id)
        .where(
            Collection.user_id == user_id,
            Media.media_type == "movie",
            Collection.media_id.notin_(watched_movie_ids_sub),
        )
    )
    unwatched_movies = unwatched_movies_q.scalar_one()

    # Shows watched from collection (has at least one watched episode in collection)
    watched_shows_collected_q = await db.execute(
        select(func.count(func.distinct(ShowModel.id)))
        .join(Media, Media.show_id == ShowModel.id)
        .join(Collection, Collection.media_id == Media.id)
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(Collection.user_id == user_id, WatchEvent.user_id == user_id, WatchEvent.completed == True)
    )
    shows_watched_collected = watched_shows_collected_q.scalar_one()

    # ── Top titles, networks and people (#124) ──────────────────────────────
    # Own-profile views kick the TMDB credits backfill (background, throttled
    # by a TTL in core/credits.py); the people/studio groups on the page stay
    # hidden until credits data exists.
    if current_user and current_user.id == user_id:
        await maybe_backfill_credits(db, user_id)

    top_rows = (await db.execute(
        select(
            Media.media_type, Media.id, Media.title, Media.poster_path,
            Media.tmdb_id, Media.show_id, effective_runtime.label("runtime"),
        )
        .join(WatchEvent, WatchEvent.media_id == Media.id)
        .where(
            WatchEvent.user_id == user_id,
            Media.media_type.in_(["movie", "episode"]),
            *date_filters,
        )
    )).all()

    per_show: dict[int, dict] = defaultdict(lambda: {"plays": 0, "minutes": 0, "episodes": set()})
    per_movie: dict[int, dict] = {}
    for media_type, mid, m_title, m_poster, m_tmdb_id, show_id, runtime in top_rows:
        minutes = runtime or 0
        if media_type == "episode" and show_id:
            s = per_show[show_id]
            s["plays"] += 1
            s["minutes"] += minutes
            s["episodes"].add(mid)
        elif media_type == "movie":
            m = per_movie.setdefault(mid, {
                "title": m_title, "poster_path": m_poster, "tmdb_id": m_tmdb_id,
                "plays": 0, "minutes": 0,
            })
            m["plays"] += 1
            m["minutes"] += minutes

    show_meta: dict[int, dict] = {}
    if per_show:
        top_show_rows = (await db.execute(
            select(ShowModel).where(ShowModel.id.in_(per_show.keys()))
        )).scalars().all()
        for sh in top_show_rows:
            show_meta[sh.id] = {
                "title": sh.title, "poster_path": sh.poster_path,
                "tmdb_id": sh.tmdb_id, "tvdb_id": sh.tvdb_id,
            }

    top_shows = sorted(
        ({**show_meta.get(sid, {"title": None, "poster_path": None, "tmdb_id": None, "tvdb_id": None}),
          "plays": s["plays"], "minutes": s["minutes"], "episodes": len(s["episodes"])}
         for sid, s in per_show.items()),
        key=lambda x: (x["plays"], x["minutes"]), reverse=True,
    )[:12]
    top_movies = sorted(per_movie.values(), key=lambda x: (x["plays"], x["minutes"]), reverse=True)[:12]
    # Networks come from the same instance-wide TMDB credits cache as the people
    # stats below (core/credits.py) - it already fetches a full show response per
    # watched title, so this reuses that instead of relying on Show.tmdb_data
    # (which detail pages fetch live and never persist networks into anyway).
    top_people = await credits_stats(db, user_id, date_filters)
    top_networks = top_people.pop("networks")

    return {
        # Watching
        "granularity": "day" if use_daily else "month",
        "weekday_activity": weekday_activity,
        "movies_watched": movies_watched,
        "shows_watched": shows_watched,
        "episodes_watched": episodes_watched,
        "total_watch_minutes": total_watch_minutes,
        "movie_watch_minutes": movie_watch_minutes,
        "show_watch_minutes": show_watch_minutes,
        "watch_activity": watch_activity,
        "watch_time_activity": watch_time_activity,
        "rating_distribution": rating_distribution,
        "avg_movie_rating": avg_movie_rating,
        "avg_show_rating": avg_show_rating,
        "top_movie_genres": top_movie_genres,
        "top_show_genres": top_show_genres,
        # Collection
        "movies_collected": movies_collected,
        "shows_collected": shows_collected,
        "episodes_collected": episodes_collected,
        "movies_watched_collected": movies_collected - unwatched_movies,
        "movies_unwatched_collected": unwatched_movies,
        "shows_watched_collected": shows_watched_collected,
        "shows_unwatched_collected": max(shows_collected - shows_watched_collected, 0),
        # Top titles & people (#124)
        "top_shows": top_shows,
        "top_movies": top_movies,
        "top_networks": top_networks,
        "top_people": top_people,
    }
