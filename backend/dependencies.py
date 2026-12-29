from typing import Optional
from fastapi import Depends, Header, HTTPException, Query, status
from fastapi.security import OAuth2PasswordBearer
import jwt
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import joinedload

from db import get_db
from models.users import User
from models.oauth_device import OAuthDeviceGrant
from core.config import settings
from core.security import ALGORITHM, session_is_current


async def _session_user(db: AsyncSession, user_id: int, *, session_version: int | None = None) -> User | None:
    """Resolve a JWT user through the push-invalidated detached auth snapshot."""
    from core import read_model_ram

    cached = read_model_ram.get_auth_user(db, user_id, session_version)
    if cached is not None:
        return cached
    query = select(User).where(User.id == user_id).options(joinedload(User.profile))
    if session_version is not None:
        query = query.where(User.session_version == session_version)
    result = await db.execute(query)
    user = result.scalar_one_or_none()
    if user is not None:
        read_model_ram.put_auth_user(db, user)
    return user

# Scopes carried by device-authorization-grant access tokens (#331). These
# tokens are deliberately weaker than a full session: they authorize data
# operations (history, lists, ratings) but are rejected outright by
# get_current_user, which guards account/security endpoints (password, email,
# 2FA, API key, connections, account deletion, admin).
DEVICE_TOKEN_TYPE = "device"


def _work_user(user):
    """Different sessions/API credentials still share one user's provider turns."""
    if user is not None and getattr(user,'id',None) is not None:
        from dataclasses import replace
        from core.game_work import current
        current.set(replace(current.get(),owner=f'user:{user.id}'))
    return user


async def _user_from_device_grant(db: AsyncSession, payload: dict) -> Optional[User]:
    """Resolve a device-scoped access token to its user, re-checking the
    backing grant on every request so a revoked grant (Connected Apps ->
    Revoke) stops working immediately rather than at token expiry."""
    grant_id = payload.get("jti")
    user_id_val = payload.get("sub")
    if grant_id is None or user_id_val is None:
        return None
    try:
        grant_id = int(grant_id)
        user_id = int(user_id_val)
    except (TypeError, ValueError):
        return None

    result = await db.execute(select(OAuthDeviceGrant).where(OAuthDeviceGrant.id == grant_id))
    grant = result.scalar_one_or_none()
    if (
        grant is None
        or grant.status != "approved"
        or grant.revoked_at is not None
        or grant.user_id != user_id
        or grant.scope != payload.get("scope")
    ):
        return None

    # Device grants and API keys load the account for data endpoints.
    user_result = await db.execute(select(User).where(User.id == user_id))
    return _work_user(user_result.scalar_one_or_none())

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="auth/login")
oauth2_scheme_optional = OAuth2PasswordBearer(tokenUrl="auth/login", auto_error=False)

# Never assigned to a real row (Postgres identity columns start at 1) - read
# endpoints that accept an anonymous caller (logged-out navigation) pass this
# in place of a real user id to every existing user-scoped helper/query
# (enrich_with_state, get_user_tmdb_key, get_where_to_watch, ...) instead of
# threading `if current_user is not None` through each one individually.
# Every such query is a `WHERE user_id = :id` filter or an outer join keyed
# on it, so this id simply never matches anything and all personal state
# (watched, ratings, lists, collection) comes back empty/false, which is
# exactly the anonymous-safe result.
ANON_USER_ID = -1

def invalid_session() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def strict_session_claims(token: str) -> tuple[int, int]:
    credentials_exception = invalid_session()
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
        if payload.get("type") not in (None, DEVICE_TOKEN_TYPE):
            raise credentials_exception
        if payload.get("type") == DEVICE_TOKEN_TYPE:
            # A device-grant token is scope-limited and must never satisfy the
            # strict dependency that guards account and security operations.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This access token has limited scope and cannot be used for account operations",
            )
        user_id = int(payload.get("sub"))
        version = payload.get("session_version", 0)
        if type(version) is not int or not -(2**31) <= version < 2**31:
            raise credentials_exception
        return user_id, version
    except (jwt.InvalidTokenError, TypeError, ValueError):
        raise credentials_exception


async def get_current_user(
    db: AsyncSession = Depends(get_db, scope="function"),
    token: str = Depends(oauth2_scheme)
) -> User:
    user_id, version = strict_session_claims(token)
    query = select(User).where(User.id == user_id, User.session_version == version).options(joinedload(User.profile))
    result = await db.execute(query)
    user = result.scalar_one_or_none()
    
    if user is None:
        raise invalid_session()
    return _work_user(user)

async def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if not current_user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return current_user


async def get_optional_user(
    db: AsyncSession = Depends(get_db, scope="function"),
    token: Optional[str] = Depends(oauth2_scheme_optional)
) -> Optional[User]:
    if not token:
        return None
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
        if payload.get("type") not in (None, DEVICE_TOKEN_TYPE):
            return None
        if payload.get("type") == DEVICE_TOKEN_TYPE:
            # The inherited API's data-write token is distinct from the
            # AnyList-only tracking writer. Do not let a narrow tracking
            # credential authenticate unrelated legacy endpoints.
            if payload.get("scope") != "write":
                return None
            return await _user_from_device_grant(db, payload)
        user_id_val = payload.get("sub")
        if user_id_val is None:
            return None
        user_id = int(user_id_val)
    except (jwt.InvalidTokenError, ValueError, TypeError):
        return None

    user = await _session_user(db, user_id)
    return _work_user(user) if user is not None and session_is_current(user, payload) else None


async def get_tracking_write_user(
    db: AsyncSession = Depends(get_db, scope="function"),
    token: Optional[str] = Depends(oauth2_scheme_optional),
) -> User:
    """Authenticate the AnyList tracking write API.

    Full browser session tokens are accepted. External clients must use a
    device grant explicitly approved with the narrow ``tracking:write`` scope;
    legacy ``write`` grants and API keys are not accepted here.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    if not token:
        raise credentials_exception
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[ALGORITHM])
        if payload.get("type") not in (None, DEVICE_TOKEN_TYPE):
            raise credentials_exception
        if payload.get("type") == DEVICE_TOKEN_TYPE:
            if payload.get("scope") != "tracking:write":
                raise HTTPException(status_code=403, detail="This access token does not have tracking:write scope")
            user = await _user_from_device_grant(db, payload)
            if user is None:
                raise credentials_exception
            return _work_user(user)
        user_id = int(payload.get("sub"))
    except HTTPException:
        raise
    except (jwt.InvalidTokenError, TypeError, ValueError):
        raise credentials_exception

    result = await db.execute(select(User).where(User.id == user_id).options(joinedload(User.profile)))
    user = result.scalar_one_or_none()
    if user is None or not session_is_current(user, payload):
        raise credentials_exception
    return _work_user(user)


async def get_current_user_or_api_key(
    db: AsyncSession = Depends(get_db, scope="function"),
    jwt_user: Optional[User] = Depends(get_optional_user),
    api_key: Optional[str] = Query(None, description="AnyList API key, as an alternative to a JWT Bearer token"),
    x_api_key: Optional[str] = Header(None, alias="X-Api-Key"),
) -> User:
    """Same as get_current_user, but also accepts an AnyList API key (query param or
    X-Api-Key header) — the same key already used by webhooks and the Radarr/Sonarr
    compat endpoints — for callers that can't hold a JWT (e.g. external scripts)."""
    if jwt_user:
        return _work_user(jwt_user)

    key = api_key or x_api_key
    if key:
        result = await db.execute(select(User).where(User.api_key == key))
        user = result.scalar_one_or_none()
        if user:
            return _work_user(user)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_optional_user_or_api_key(
    db: AsyncSession = Depends(get_db, scope="function"),
    jwt_user: Optional[User] = Depends(get_optional_user),
    api_key: Optional[str] = Query(None, description="AnyList API key, as an alternative to a JWT Bearer token"),
    x_api_key: Optional[str] = Header(None, alias="X-Api-Key"),
) -> Optional[User]:
    """Same as get_current_user_or_api_key, but returns None instead of raising
    when neither a JWT nor an API key is present — for endpoints that fall back
    to treating the caller as an anonymous visitor rather than rejecting them
    outright (e.g. a list/profile page that may itself be public)."""
    if jwt_user:
        return _work_user(jwt_user)

    key = api_key or x_api_key
    if key:
        result = await db.execute(select(User).where(User.api_key == key))
        user = result.scalar_one_or_none()
        if user:
            return _work_user(user)

    return None
