# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

@router.post("/2fa/setup", response_model=schemas.TotpSetupResponse)
async def totp_setup(current_user: User = Depends(get_current_user)):
    """Generate a fresh TOTP secret and provisioning URI. Does not persist anything."""
    if current_user.totp_enabled:
        raise HTTPException(status_code=400, detail="2FA is already enabled")
    secret = pyotp.random_base32()
    uri = pyotp.TOTP(secret).provisioning_uri(
        name=current_user.email,
        issuer_name="AnyList",
    )
    return {"provisioning_uri": uri, "secret": secret}

@router.post("/2fa/enable", response_model=schemas.TotpBackupCodesResponse)
@limiter.limit("10/minute")
async def totp_enable(
    request: Request,
    req: schemas.TotpEnableRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    if current_user.totp_enabled:
        raise HTTPException(status_code=400, detail="2FA is already enabled")
    if not pyotp.TOTP(req.secret).verify(req.code, valid_window=1):
        raise HTTPException(status_code=400, detail="Invalid verification code")

    current_user.totp_secret = req.secret
    current_user.totp_enabled = True

    await db.execute(delete(TotpBackupCode).where(TotpBackupCode.user_id == current_user.id))

    new_codes: list[TotpBackupCode] = []
    for _ in range(10):
        bc = TotpBackupCode(user_id=current_user.id, code=_generate_backup_code())
        db.add(bc)
        new_codes.append(bc)

    revoke_sessions(current_user)
    await db.commit()
    for bc in new_codes:
        await db.refresh(bc)

    return {"codes": new_codes}

@router.post("/2fa/disable")
async def totp_disable(
    req: schemas.TotpDisableRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    if not current_user.totp_enabled:
        raise HTTPException(status_code=400, detail="2FA is not enabled")

    valid = pyotp.TOTP(current_user.totp_secret).verify(req.code, valid_window=1)

    if not valid:
        # Try backup code
        result = await db.execute(
            select(TotpBackupCode).where(
                TotpBackupCode.user_id == current_user.id,
                TotpBackupCode.code == req.code,
                TotpBackupCode.used.is_(False),
            )
        )
        valid = result.scalar_one_or_none() is not None

    if not valid:
        raise HTTPException(status_code=400, detail="Invalid code")

    current_user.totp_enabled = False
    current_user.totp_secret = None
    await db.execute(delete(TotpBackupCode).where(TotpBackupCode.user_id == current_user.id))
    revoke_sessions(current_user)
    await db.commit()
    return {"status": "2FA disabled"}

@router.get("/2fa/backup-codes", response_model=schemas.TotpBackupCodesResponse)
async def get_backup_codes(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    if not current_user.totp_enabled:
        raise HTTPException(status_code=400, detail="2FA is not enabled")
    result = await db.execute(
        select(TotpBackupCode)
        .where(TotpBackupCode.user_id == current_user.id)
        .order_by(TotpBackupCode.id)
    )
    return {"codes": result.scalars().all()}

@router.post("/2fa/verify-login", response_model=schemas.Token)
@limiter.limit("10/minute")
async def verify_2fa_login(
    request: Request,
    req: schemas.TotpVerifyLoginRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
    )
    try:
        payload = jwt.decode(req.temp_token, app_settings.secret_key, algorithms=[ALGORITHM])
        if payload.get("type") != "2fa_pending":
            raise credentials_exception
        user_id = int(payload["sub"])
    except (jwt.InvalidTokenError, ValueError, KeyError):
        raise credentials_exception

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.totp_enabled or not session_is_current(user, payload):
        raise credentials_exception

    # Try TOTP code
    if pyotp.TOTP(user.totp_secret).verify(req.code, valid_window=1):
        return {"access_token": create_session_token(user), "token_type": "bearer"}

    # Try backup code
    bc_result = await db.execute(
        select(TotpBackupCode).where(
            TotpBackupCode.user_id == user.id,
            TotpBackupCode.code == req.code,
            TotpBackupCode.used.is_(False),
        )
    )
    bc = bc_result.scalar_one_or_none()
    if bc:
        bc.used = True
        await db.commit()
        return {"access_token": create_session_token(user), "token_type": "bearer"}

    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid verification code")

def _generate_user_code() -> str:
    raw = "".join(secrets.choice(_USER_CODE_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"

def _normalize_user_code(value: str) -> str:
    """Accept the code however the user typed it (lower-case, spaces, missing
    dash) and return the canonical ``XXXX-XXXX`` form, or "" if it can't be
    one."""
    cleaned = "".join(c for c in (value or "").upper() if c in _USER_CODE_ALPHABET)
    if len(cleaned) != 8:
        return ""
    return f"{cleaned[:4]}-{cleaned[4:]}"

def _oauth_error(code: str, http_status: int = 400) -> JSONResponse:
    return JSONResponse(status_code=http_status, content={"error": code})

async def _read_token_params(request: Request) -> dict:
    """RFC 8628 mandates application/x-www-form-urlencoded, but accept JSON too
    since that's what the Trakt/Simkl device clients this mirrors tend to
    send."""
    if "application/json" in request.headers.get("content-type", ""):
        try:
            data = await request.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}
    try:
        return {k: str(v) for k, v in (await request.form()).items()}
    except Exception:
        return {}

def _issue_device_access_token(grant: OAuthDeviceGrant) -> dict:
    access = create_access_token(
        subject=grant.user_id,
        expires_delta=DEVICE_ACCESS_TOKEN_TTL,
        extra_claims={"type": DEVICE_TOKEN_TYPE, "scope": grant.scope, "jti": str(grant.id)},
    )
    return {
        "access_token": access,
        "token_type": "bearer",
        "expires_in": int(DEVICE_ACCESS_TOKEN_TTL.total_seconds()),
        "scope": grant.scope,
    }

@router.post("/device/code", response_model=schemas.DeviceCodeResponse)
@limiter.limit("10/minute")
async def device_code(
    request: Request,
    body: schemas.DeviceCodeRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    scope = (body.scope or "write").strip().lower()
    if scope not in SUPPORTED_DEVICE_SCOPES:
        raise HTTPException(status_code=400, detail="Unsupported scope")
    client_name = (body.client_name or "").strip()[:120] or "Unknown app"

    now = datetime.utcnow()
    # Opportunistic housekeeping so the table doesn't accumulate dead rows.
    await db.execute(
        delete(OAuthDeviceGrant).where(
            or_(
                and_(OAuthDeviceGrant.status.in_(("pending", "expired")), OAuthDeviceGrant.expires_at < now),
                and_(OAuthDeviceGrant.status == "denied", OAuthDeviceGrant.created_at < now - timedelta(days=7)),
                and_(OAuthDeviceGrant.revoked_at.isnot(None), OAuthDeviceGrant.revoked_at < now - timedelta(days=30)),
            )
        )
    )

    user_code = ""
    for _ in range(6):
        candidate = _generate_user_code()
        clash = await db.execute(select(OAuthDeviceGrant.id).where(OAuthDeviceGrant.user_code == candidate))
        if clash.scalar_one_or_none() is None:
            user_code = candidate
            break
    if not user_code:
        raise HTTPException(status_code=503, detail="Could not allocate a code, please retry")

    device_code_raw = generate_opaque_token()
    db.add(
        OAuthDeviceGrant(
            device_code_hash=hash_opaque_token(device_code_raw),
            user_code=user_code,
            client_name=client_name,
            scope=scope,
            status="pending",
            interval=DEVICE_POLL_INTERVAL,
            expires_at=now + DEVICE_CODE_TTL,
        )
    )
    await db.commit()

    base = app_settings.server_url.rstrip("/")
    verification_uri = f"{base}/link"
    return schemas.DeviceCodeResponse(
        device_code=device_code_raw,
        user_code=user_code,
        verification_uri=verification_uri,
        verification_uri_complete=f"{verification_uri}?code={user_code}",
        expires_in=int(DEVICE_CODE_TTL.total_seconds()),
        interval=DEVICE_POLL_INTERVAL,
    )

@router.post("/device/token")
@limiter.limit("120/minute")
async def device_token(request: Request, db: AsyncSession = Depends(get_db, scope="function")):
    params = await _read_token_params(request)
    grant_type = (params.get("grant_type") or "").strip()

    if grant_type in (DEVICE_GRANT_TYPE, "device_code"):
        return await _device_token_exchange(db, params.get("device_code") or "")
    if grant_type == "refresh_token":
        return await _device_token_refresh(db, params.get("refresh_token") or "")
    return _oauth_error("unsupported_grant_type")

async def _device_token_exchange(db: AsyncSession, device_code_raw: str) -> JSONResponse | dict:
    if not device_code_raw:
        return _oauth_error("invalid_request")

    result = await db.execute(
        select(OAuthDeviceGrant).where(
            OAuthDeviceGrant.device_code_hash == hash_opaque_token(device_code_raw)
        )
    )
    grant = result.scalar_one_or_none()
    if grant is None:
        return _oauth_error("invalid_grant")

    now = datetime.utcnow()

    # The device_code is single-use: once tokens have been minted the client
    # must use its refresh token.
    if grant.token_issued_at is not None:
        return _oauth_error("invalid_grant")

    # Enforce the polling interval (RFC 8628 sec. 3.5).
    if grant.last_polled_at is not None and (now - grant.last_polled_at).total_seconds() < grant.interval:
        grant.interval += 5
        grant.last_polled_at = now
        await db.commit()
        return _oauth_error("slow_down")
    grant.last_polled_at = now

    if grant.status in ("pending", "expired") and now >= grant.expires_at:
        grant.status = "expired"
        await db.commit()
        return _oauth_error("expired_token")
    if grant.status == "expired":
        await db.commit()
        return _oauth_error("expired_token")
    if grant.status == "denied":
        await db.commit()
        return _oauth_error("access_denied")
    if grant.status == "pending":
        await db.commit()
        return _oauth_error("authorization_pending")

    # status == "approved"
    refresh_raw = generate_opaque_token()
    grant.refresh_token_hash = hash_opaque_token(refresh_raw)
    grant.prev_refresh_token_hash = None
    grant.token_issued_at = now
    grant.last_seen_at = now
    await db.commit()

    payload = _issue_device_access_token(grant)
    payload["refresh_token"] = refresh_raw
    return payload

async def _device_token_refresh(db: AsyncSession, refresh_raw: str) -> JSONResponse | dict:
    if not refresh_raw:
        return _oauth_error("invalid_request")

    token_hash = hash_opaque_token(refresh_raw)
    result = await db.execute(
        select(OAuthDeviceGrant).where(OAuthDeviceGrant.refresh_token_hash == token_hash)
    )
    grant = result.scalar_one_or_none()

    if grant is None:
        # A refresh token we rotated away is being presented again - the only
        # way that happens is a stolen copy racing the legitimate client.
        # Kill the whole grant so neither party can use it.
        replay = await db.execute(
            select(OAuthDeviceGrant).where(OAuthDeviceGrant.prev_refresh_token_hash == token_hash)
        )
        stolen = replay.scalar_one_or_none()
        if stolen is not None and stolen.revoked_at is None:
            stolen.revoked_at = datetime.utcnow()
            await db.commit()
        return _oauth_error("invalid_grant")

    if grant.revoked_at is not None or grant.status != "approved":
        return _oauth_error("invalid_grant")

    now = datetime.utcnow()
    new_refresh = generate_opaque_token()
    grant.prev_refresh_token_hash = grant.refresh_token_hash
    grant.refresh_token_hash = hash_opaque_token(new_refresh)
    grant.last_seen_at = now
    await db.commit()

    payload = _issue_device_access_token(grant)
    payload["refresh_token"] = new_refresh
    return payload

async def _load_pending_grant(db: AsyncSession, user_code: str) -> OAuthDeviceGrant:
    code = _normalize_user_code(user_code)
    if not code:
        raise HTTPException(status_code=404, detail="Unknown or expired code")
    result = await db.execute(select(OAuthDeviceGrant).where(OAuthDeviceGrant.user_code == code))
    grant = result.scalar_one_or_none()
    if grant is None or grant.status != "pending" or datetime.utcnow() >= grant.expires_at:
        raise HTTPException(status_code=404, detail="Unknown or expired code")
    return grant

@router.get("/device/pending", response_model=schemas.DevicePendingResponse)
@limiter.limit("30/minute")
async def device_pending(
    request: Request,
    user_code: str = Query(...),
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    """Describe a still-pending grant so the verification page can show the
    user what they're about to authorize. Requires a normal logged-in session
    (which is what makes 2FA a non-issue for the requesting device)."""
    grant = await _load_pending_grant(db, user_code)
    return schemas.DevicePendingResponse(
        client_name=grant.client_name,
        scope=grant.scope,
        requested_at=grant.created_at,
    )

@router.post("/device/approve")
@limiter.limit("20/minute")
async def device_approve(
    request: Request,
    body: schemas.DeviceApproveRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    action = (body.action or "").strip().lower()
    if action not in ("approve", "deny"):
        raise HTTPException(status_code=400, detail="Invalid action")

    grant = await _load_pending_grant(db, body.user_code)
    grant.user_id = current_user.id
    if action == "approve":
        grant.status = "approved"
        grant.approved_at = datetime.utcnow()
        chosen_name = (body.name or "").strip()[:120]
        if chosen_name:
            grant.client_name = chosen_name
    else:
        grant.status = "denied"
    await db.commit()
    return {"status": grant.status}

@router.get("/device/grants", response_model=list[schemas.DeviceGrantItem])
async def list_device_grants(
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(OAuthDeviceGrant)
        .where(
            OAuthDeviceGrant.user_id == current_user.id,
            OAuthDeviceGrant.status == "approved",
            OAuthDeviceGrant.revoked_at.is_(None),
        )
        .order_by(OAuthDeviceGrant.approved_at.desc())
    )
    return result.scalars().all()

@router.delete("/device/grants/{grant_id}")
async def revoke_device_grant(
    grant_id: int,
    db: AsyncSession = Depends(get_db, scope="function"),
    current_user: User = Depends(get_current_user),
):
    result = await db.execute(
        select(OAuthDeviceGrant).where(
            OAuthDeviceGrant.id == grant_id,
            OAuthDeviceGrant.user_id == current_user.id,
        )
    )
    grant = result.scalar_one_or_none()
    if grant is None:
        raise HTTPException(status_code=404, detail="Not found")
    if grant.revoked_at is None:
        grant.revoked_at = datetime.utcnow()
        await db.commit()
    return {"status": "revoked"}

