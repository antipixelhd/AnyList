# ruff: noqa: F401,F403,F405,F722,F811
from core import security
from core.account_bootstrap import lock_account_bootstrap
from core.account_defaults import initialize_account_defaults
from core.api_roles import reader
from core import trakt_auth
import secrets
import hmac
import pyotp
import logging
from pydantic import BaseModel

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from functools import lru_cache
from sqlalchemy import DateTime, Integer, String, and_, bindparam, case, delete, func, literal_column, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import contains_eager, load_only
from sqlalchemy.orm.exc import StaleDataError
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal
import jwt

from db import get_db
from models.base import UserRole
from models.users import User, UserSettings, TotpBackupCode
from models.global_settings import GlobalSettings
from models.profile import UserProfileData
from models.connections import MediaServerConnection
from models.tracking import TrackingPreferences
from models.scrobble_connection import ScrobbleConnection
from models.email_activation import EmailActivation
from models.password_reset import PasswordResetToken
from models.oauth_device import OAuthDeviceGrant
from core.fast_json import FastJSONRoute




from core.security import (
    verify_password,
    get_password_hash,
    create_access_token,
    create_session_token,
    session_is_current,
    hash_opaque_token,
    generate_opaque_token,
    ALGORITHM,
)
from core.config import settings as app_settings
from core.email import send_activation_email, send_password_reset_email, send_email_change_email
from core.account_security import invalidate_account_links, require_account_proof, revoke_sessions
from models.account_security import EmailChangeToken, OidcIdentity
from core.url_validator import validate_service_url
from core.limiter import limiter
from core.backup import restore_backup
from core.nuvio import NuvioAPIError, parse_profile_id
import schemas
from schemas_contributors import ContributorMediaScope, ContributorPage, ListScope, PersonCreditRole
from schemas_game_statistics import GameStatsResponse, GameStatsSection, GameStatsSort
from schemas_statistics import MediaScope, OverviewResponse, ScreenStatsSection
from dependencies import get_current_user, invalid_session, strict_session_claims, _work_user, DEVICE_TOKEN_TYPE, oauth2_scheme
from fastapi import File, UploadFile

logger = logging.getLogger('routers.auth')




router = APIRouter(route_class=FastJSONRoute)













































































# ── Media Server Connection CRUD ───────────────────────────────────────────────















# ── Scrobble-only connections ──────────────────────────────────────────────────



























# ── "Login with Plex" (PIN auth) ──────────────────────────────────────────────

# user_id -> {"pin_id": int, "client_id": str, "created_at": datetime}. Transient;
# a pending PIN only needs to survive the ~2 min the user spends on app.plex.tv.
_PLEX_PIN_CACHE: dict[int, dict] = {}
_PLEX_PIN_TTL = timedelta(minutes=15)


























# --- 2FA endpoints ---











# --- OAuth 2.0 Device Authorization Grant (RFC 8628), #331 -------------------
#
# Lets third-party clients (e.g. the Umbrella Kodi add-on) obtain a
# write-scoped access token without ever handling the user's password: the
# client shows a short code, the user approves it from any logged-in browser
# (so 2FA works untouched), and each grant is independently revocable from
# Connected Apps. The resulting token is scope-limited - dependencies.py
# rejects it on every account/security endpoint (see DEVICE_TOKEN_TYPE).
#
# All timestamps here are naive UTC (datetime.utcnow), matching the
# oauth_device_grants columns, so comparisons never mix aware/naive.

DEVICE_CODE_TTL = timedelta(minutes=15)
DEVICE_ACCESS_TOKEN_TTL = timedelta(hours=24)
DEVICE_POLL_INTERVAL = 5
DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
SUPPORTED_DEVICE_SCOPES = {"write", "tracking:write"}
# Crockford-ish alphabet: no 0/O/1/I/L to keep the code unambiguous on a TV.
_USER_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

__all__ = [name for name in globals() if name not in {"__builtins__", "__all__"}]
