# ruff: noqa: F401,F403,F405,F722,F811
from ._shared import *

class JellyfinQuickConnectStart(BaseModel):
    url: str

class JellyfinQuickConnectPoll(BaseModel):
    url: str
    secret: str

def _generate_backup_code() -> str:
    """Generate an 8-character alphanumeric backup code formatted as XXXX-XXXX."""
    chars = secrets.token_hex(4).upper()
    return f"{chars[:4]}-{chars[4:]}"

def _prevent_sensitive_response_caching(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"

def _parse_nuvio_profile_id(value: str | None) -> int:
    try:
        return parse_profile_id(value)
    except NuvioAPIError:
        raise HTTPException(status_code=400, detail="Nuvio profile must be an integer from 1 to 6")

def _nuvio_profile_name(profiles: list[dict], profile_id: int) -> str:
    for profile in profiles:
        try:
            matches = int(profile.get("profile_index") or 0) == profile_id
        except (TypeError, ValueError):
            continue
        if matches:
            name = str(profile.get("name") or "").strip()
            return name or f"Profile {profile_id}"
    return f"Profile {profile_id}"

async def _commit_stream_connection(db: AsyncSession) -> None:
    """Translate identity conflicts and concurrent changes into retryable errors."""
    try:
        await db.commit()
    except StaleDataError as error:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Connection changed during this request; retry") from error
    except IntegrityError as error:
        await db.rollback()
        if any(name in str(error.orig) for name in (
            "uq_msc_user_stremio_account", "uq_msc_user_nuvio_identity",
        )):
            raise HTTPException(status_code=409, detail="This account/profile is already connected") from error
        raise

async def _check_nuvio_session_is_independent(db, url, token, exclude_connection_id=None):
    """Never redeem a rotating token currently owned by a different connection."""
    from core.connection_identity import canonical_nuvio_url
    duplicate = (await db.execute(select(MediaServerConnection.id).where(
        MediaServerConnection.type == "nuvio",
        MediaServerConnection.url == canonical_nuvio_url(url),
        MediaServerConnection.token == token,
        MediaServerConnection.id != (exclude_connection_id or -1),
    ).limit(1))).scalar_one_or_none()
    if duplicate is not None:
        raise HTTPException(status_code=409, detail="Use a separate Nuvio sign-in for each connection")

async def _registration_allowed(db: AsyncSession) -> bool:
    """Returns True if registration is currently open."""
    count_result = await db.execute(select(func.count()).select_from(User))
    count = count_result.scalar_one()

    # Always allow the very first user regardless of settings
    if count == 0:
        return True

    if not app_settings.enable_registrations:
        return False

    # 0 means unlimited; otherwise enforce the cap
    if app_settings.registration_max_allowed_users > 0:
        return count < app_settings.registration_max_allowed_users

    return True

@router.get("/registration-status")
async def registration_status(db: AsyncSession = Depends(get_db, scope="function")):
    allowed = await _registration_allowed(db)
    return {
        "enabled": allowed,
        "smtp_configured": bool(app_settings.smtp_address),
    }

@router.post("/forgot-password")
@limiter.limit("5/minute")
async def forgot_password(request: Request, body: schemas.ForgotPasswordRequest, db: AsyncSession = Depends(get_db, scope="function")):
    """Always returns 200 to avoid leaking whether an email exists."""
    if not app_settings.smtp_address:
        raise HTTPException(status_code=503, detail="Password reset is not configured.")

    result = await db.execute(select(User).where(func.lower(func.trim(User.email)) == body.email.strip().lower()).with_for_update().execution_options(populate_existing=True))
    user = result.scalar_one_or_none()

    if user:
        # Remove any existing token for this user
        await db.execute(delete(PasswordResetToken).where(PasswordResetToken.user_id == user.id))
        token = secrets.token_urlsafe(32)
        db.add(PasswordResetToken(user_id=user.id, token=token))
        await db.commit()
        try:
            await send_password_reset_email(user.email, token)
        except Exception as exc:
            logger.error("Failed to send password reset email to %s: %s", user.email, exc)

    return {"message": "If that email is registered, a reset link has been sent."}

@router.post("/reset-password/{token}")
@limiter.limit("10/minute")
async def reset_password(
    request: Request,
    token: str,
    body: schemas.ResetPasswordRequest,
    db: AsyncSession = Depends(get_db, scope="function"),
):
    result = await db.execute(select(PasswordResetToken).where(PasswordResetToken.token == token))
    record = result.scalar_one_or_none()

    if not record:
        raise HTTPException(status_code=400, detail="invalid")

    age = datetime.now(timezone.utc) - record.created_at.replace(tzinfo=timezone.utc)
    if age > timedelta(hours=1):
        await db.execute(delete(PasswordResetToken).where(PasswordResetToken.token == token))
        await db.commit()
        raise HTTPException(status_code=400, detail="expired")

    user_result = await db.execute(select(User).where(User.id == record.user_id).with_for_update())
    user = user_result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=400, detail="invalid")

    # Recheck after locking the account: another recovery may have consumed this link.
    record = (await db.execute(select(PasswordResetToken).where(PasswordResetToken.token == token))).scalar_one_or_none()
    if record is None:
        raise HTTPException(status_code=400, detail="invalid")
    user.password_hash = get_password_hash(body.new_password)
    revoke_sessions(user)
    await invalidate_account_links(db, user.id)
    await db.commit()
    return {"message": "Password updated successfully."}

@router.post("/register", response_model=schemas.User)
@limiter.limit("10/minute")
async def register(request: Request, user_in: schemas.UserCreate, db: AsyncSession = Depends(get_db, scope="function")):
    # Acquire this before checking registration status or the user count so a
    # concurrent password or OIDC signup observes the committed first user.
    await lock_account_bootstrap(db)

    if not await _registration_allowed(db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Registrations are disabled.",
        )

    email = user_in.email.strip().lower()
    query = select(User).where((func.lower(func.trim(User.email)) == email) | (User.username == user_in.username)).limit(1)
    result = await db.execute(query)
    if result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User with this email or username already exists",
        )

    count_result = await db.execute(select(func.count()).select_from(User))
    is_first_user = count_result.scalar_one() == 0

    email_confirmed = not app_settings.require_email_validation
    new_user = User(
        email=email,
        username=user_in.username,
        password_hash=get_password_hash(user_in.password),
        api_key=security.generate_opaque_token(),
        # Never take the role from the request body: role == "admin" grants
        # elevated access in several routers independently of is_admin, so a
        # self-registering user could escalate by posting {"role": "admin"}.
        # The first user is the bootstrap admin, so it gets both is_admin and
        # the admin role (some routers check role, others is_admin).
        role=UserRole.admin if is_first_user else UserRole.user,
        is_admin=is_first_user,
        email_confirmed=email_confirmed,
    )
    db.add(new_user)
    try:
        await db.flush()  # get new_user.id before commit
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=400, detail="User with this email or username already exists")

    initialize_account_defaults(db, new_user)

    if app_settings.require_email_validation:
        token = secrets.token_urlsafe(32)
        activation = EmailActivation(user_id=new_user.id, email=new_user.email, token=token)
        db.add(activation)
        await db.commit()
        await db.refresh(new_user, attribute_names=["profile"])
        try:
            await send_activation_email(new_user.email, token)
        except Exception as exc:
            logger.error("Failed to send activation email to %s: %s", new_user.email, exc)
    else:
        await db.commit()
        await db.refresh(new_user, attribute_names=["profile"])

    return new_user

@router.post("/login", response_model=schemas.Token)
@limiter.limit("10/minute")
async def login(request: Request, form_data: OAuth2PasswordRequestForm = Depends(), db: AsyncSession = Depends(get_db, scope="function")):
    if app_settings.oidc_enabled and app_settings.oidc_disable_password_login:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password login is disabled. Please use SSO.",
        )

    # OAuth2 calls this field "username"; password login uses the email value.
    email = form_data.username.strip().lower()
    query = select(User).where(func.lower(func.trim(User.email)) == email)
    result = await db.execute(query)
    user = result.scalar_one_or_none()

    if not user or not user.password_hash or not verify_password(form_data.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if app_settings.require_email_validation and not user.email_confirmed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email not confirmed. Please check your inbox and click the activation link.",
        )

    if user.totp_enabled:
        temp_token = create_access_token(
            subject=user.id,
            expires_delta=timedelta(minutes=10),
            extra_claims={"type": "2fa_pending", "session_version": (getattr(user, "session_version", 0) or 0)},
        )
        return {"requires_2fa": True, "temp_token": temp_token}

    access_token = create_session_token(user)
    return {"access_token": access_token, "token_type": "bearer"}

@router.get("/activate/{token}", include_in_schema=False)
async def activate_email(token: str, db: AsyncSession = Depends(get_db, scope="function")):
    frontend = app_settings.server_url
    result = await db.execute(select(EmailActivation).where(EmailActivation.token == token))
    activation = result.scalar_one_or_none()

    if not activation:
        return RedirectResponse(f"{frontend}/auth/activate/{token}?error=invalid")

    age = datetime.now(timezone.utc) - activation.created_at.replace(tzinfo=timezone.utc)
    if age > timedelta(hours=24):
        await db.delete(activation)
        await db.commit()
        return RedirectResponse(f"{frontend}/auth/activate/{token}?error=expired")

    user_result = await db.execute(select(User).where(User.id == activation.user_id).with_for_update().execution_options(populate_existing=True))
    user = user_result.scalar_one_or_none()
    activation = (await db.execute(select(EmailActivation).where(EmailActivation.token == token))).scalar_one_or_none()
    if activation is None or user is None or activation.email.strip().lower() != user.email.strip().lower():
        raise HTTPException(status_code=400, detail="invalid")
    user.email_confirmed = True
    await db.delete(activation)
    await db.commit()

    return RedirectResponse(f"{frontend}/auth/activate/{token}?success=true")

@router.post("/activate/{token}", include_in_schema=False)
async def activate_email_api(token: str, db: AsyncSession = Depends(get_db, scope="function")):
    """JSON endpoint used by the frontend activation page."""
    result = await db.execute(select(EmailActivation).where(EmailActivation.token == token))
    activation = result.scalar_one_or_none()

    if not activation:
        raise HTTPException(status_code=400, detail="invalid")

    age = datetime.now(timezone.utc) - activation.created_at.replace(tzinfo=timezone.utc)
    if age > timedelta(hours=24):
        await db.delete(activation)
        await db.commit()
        raise HTTPException(status_code=400, detail="expired")

    user_result = await db.execute(select(User).where(User.id == activation.user_id).with_for_update().execution_options(populate_existing=True))
    user = user_result.scalar_one_or_none()
    activation = (await db.execute(select(EmailActivation).where(EmailActivation.token == token))).scalar_one_or_none()
    if activation is None or user is None or activation.email.strip().lower() != user.email.strip().lower():
        raise HTTPException(status_code=400, detail="invalid")
    user.email_confirmed = True
    await db.delete(activation)
    await db.commit()

    return {"success": True}

@router.get("/has-users")
async def has_users(db: AsyncSession = Depends(get_db, scope="function")):
    result = await db.execute(select(func.count()).select_from(User))
    return {"has_users": result.scalar_one() > 0}

@router.post("/bootstrap-restore")
async def bootstrap_restore(
    file: UploadFile = File(...),
    bootstrap_token: str | None = Header(default=None, alias="X-AnyList-Bootstrap-Token"),
    db: AsyncSession = Depends(get_db, scope="function"),
):
    configured_token = app_settings.bootstrap_restore_token
    if not configured_token:
        raise HTTPException(status_code=503, detail="Bootstrap restore is not enabled on this server.")
    if not bootstrap_token or not hmac.compare_digest(bootstrap_token, configured_token):
        raise HTTPException(status_code=403, detail="A valid bootstrap restore token is required.")

    # Serialize this check with first-account registration and OIDC bootstrap.
    # The lock is held by this session until the request exits, including while
    # the backup is restored through its dedicated connection.
    await lock_account_bootstrap(db)
    count_result = await db.execute(select(func.count()).select_from(User))
    if count_result.scalar_one() > 0:
        raise HTTPException(status_code=403, detail="Bootstrap restore is only available when no users exist.")

    if not (file.filename or "").endswith(".bak"):
        raise HTTPException(status_code=400, detail="Only .bak backup files are accepted.")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    await db.rollback()

    try:
        await restore_backup(content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return {"status": "restored"}

