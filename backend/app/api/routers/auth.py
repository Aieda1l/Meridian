"""Auth router — login, refresh, logout, register.

- POST /auth/login      — email + password → access + refresh tokens
- POST /auth/refresh    — refresh cookie   → new access token
- POST /auth/logout     — clears refresh cookie
- POST /auth/register   — admin only; creates member, generates TOTP secret, issues pass serial
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

import pyotp
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.encryption import pgp_decrypt, pgp_encrypt
from app.core.rate_limit import limiter
from app.core.security import (
    hash_email,
    _refresh_cookie_name,
    create_access_token,
    create_refresh_token,
    decode_token,
    get_current_member,
    get_refresh_token_payload,
    hash_password,
    require_admin,
    require_auth_version,
    require_matching_access_session,
    token_uuid,
    verify_password,
)
from app.models.member import DevicePlatform, Member, MemberRole
from app.models.auth_session import AuthSession
from app.schemas.auth import (
    LoginRequest,
    RegisterRequest,
    RegisterResponse,
    TokenResponse,
)
from app.services.audit import log_event
from app.services.season import get_active_season

router = APIRouter(prefix="/auth", tags=["auth"])


# ---------------------------------------------------------------------------
# POST /auth/login
# ---------------------------------------------------------------------------

@router.post("/login", response_model=TokenResponse, dependencies=[Depends(require_auth_version)])
@limiter.limit("10/minute")
async def login(
    request: Request,
    body: LoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    client: Literal["admin", "member"] | None = None,
):
    """Authenticate with email + password. Returns access token in body,
    refresh token as an httpOnly cookie."""

    hashed_email = hash_email(body.email)

    result = await db.execute(
        select(Member).where(Member.email_hash == hashed_email, Member.is_active.is_(True)).with_for_update(key_share=True)
    )
    member = result.scalar_one_or_none()

    authenticated_member: Member | None = None
    if member is not None and verify_password(body.password, member.password_hashed):
        authenticated_member = member

    if authenticated_member is None:
        # Log failed attempt
        await log_event(
            db,
            event_type="auth_login_failed",
            detail={"email_hash_prefix": hashed_email[:8]},
            ip_address=request.client.host if request.client else None,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    # Device binding — anti-cheat for student accounts
    if authenticated_member.role == MemberRole.student:
        if not body.device_fingerprint or not body.device_fingerprint.strip():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="A device fingerprint is required for student login.",
            )
        if authenticated_member.device_fingerprint is None:
            # First login: bind this device
            authenticated_member.device_fingerprint = body.device_fingerprint
            await db.flush()
        elif authenticated_member.device_fingerprint != body.device_fingerprint:
            await log_event(
                db,
                event_type="auth_device_mismatch",
                actor_id=authenticated_member.id,
                detail={"expected_prefix": authenticated_member.device_fingerprint[:8]},
                ip_address=request.client.host if request.client else None,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This account is bound to a different device. Contact an admin to transfer your pass.",
            )

    role = authenticated_member.role.value
    client = client or ("admin" if role == "admin" else "member")
    if client == "admin" and role not in ("admin", "mentor"):
        raise HTTPException(status_code=403, detail="Admin or mentor access required")

    now = datetime.now(timezone.utc)
    await db.execute(delete(AuthSession).where(
        AuthSession.member_id == authenticated_member.id, AuthSession.expires_at <= now,
    ))
    # A successful login replaces the session represented by this client's cookie.
    # Other browsers and the other Meridian client retain their own sessions.
    previous_refresh = request.cookies.get(_refresh_cookie_name(client))
    if previous_refresh:
        try:
            previous = decode_token(previous_refresh)
            if previous.get("type") == "refresh":
                previous_session_id = token_uuid(previous, "sid")
                previous_member_id = token_uuid(previous, "sub")
                previous_jti = token_uuid(previous, "jti")
                await db.execute(delete(AuthSession).where(
                    AuthSession.id == previous_session_id,
                    AuthSession.member_id == previous_member_id,
                    AuthSession.client == client,
                    AuthSession.refresh_jti == previous_jti,
                ))
        except HTTPException:
            pass  # An expired or legacy cookie cannot identify a live session.
    session = AuthSession(
        id=uuid.uuid4(), member_id=authenticated_member.id, client=client,
        refresh_jti=uuid.uuid4(), expires_at=now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
    )
    db.add(session)
    access_token = create_access_token(
        subject=str(authenticated_member.id),
        role=role,
        extra={"sid": str(session.id)},
    )
    refresh_token = create_refresh_token(subject=str(authenticated_member.id), role=role, session=session)
    await db.commit()

    # Set refresh token as httpOnly cookie (role-specific name to avoid
    # collisions when admin and student sessions run on the same domain)
    response.set_cookie(
        key=_refresh_cookie_name(client),
        value=refresh_token,
        httponly=True,
        secure=True,
        samesite="strict",
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        path="/auth",
    )

    return TokenResponse(access_token=access_token)


# ---------------------------------------------------------------------------
# POST /auth/refresh
# ---------------------------------------------------------------------------

@router.post("/refresh", response_model=TokenResponse, dependencies=[Depends(require_auth_version)])
@limiter.limit("10/minute")
async def refresh(
    request: Request,
    response: Response,
    payload: dict = Depends(get_refresh_token_payload),
    db: AsyncSession = Depends(get_db),
    client: Literal["admin", "member"] = "member",
):
    """Exchange a valid refresh token for a new access token."""
    member_id = token_uuid(payload, "sub")
    session_id = token_uuid(payload, "sid")
    refresh_jti = token_uuid(payload, "jti")
    now = datetime.now(timezone.utc)
    result = await db.execute(
        select(AuthSession, Member).join(Member, Member.id == AuthSession.member_id).where(
            AuthSession.id == session_id, AuthSession.member_id == member_id,
            AuthSession.client == client, AuthSession.refresh_jti == refresh_jti,
            AuthSession.expires_at > now, Member.is_active.is_(True),
        ).with_for_update(of=AuthSession)
    )
    row = result.one_or_none()
    if row is None:
        raise HTTPException(status_code=401, detail="Session invalid or expired")

    session, member = row
    role = member.role.value
    if role != payload.get("role") or (client == "admin" and role not in ("admin", "mentor")):
        raise HTTPException(status_code=401, detail="Session invalid or expired")
    session.refresh_jti = uuid.uuid4()
    session.expires_at = now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    access_token = create_access_token(
        subject=str(member.id),
        role=role,
        extra={"sid": str(session.id)},
    )

    # Rotate refresh token (use the same role-specific cookie name)
    new_refresh = create_refresh_token(subject=str(member.id), role=role, session=session)
    await db.commit()
    response.set_cookie(
        key=_refresh_cookie_name(client),
        value=new_refresh,
        httponly=True,
        secure=True,
        samesite="strict",
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        path="/auth",
    )

    return TokenResponse(access_token=access_token)


# ---------------------------------------------------------------------------
# POST /auth/logout
# ---------------------------------------------------------------------------

@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_auth_version)])
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    client: Literal["admin", "member"] | None = None,
):
    """Revoke the selected client session, or both cookie sessions for legacy callers."""
    clients = (client,) if client else ("admin", "member")
    credentials = [
        (request.cookies.get(_refresh_cookie_name(name)), "refresh", (name,))
        for name in clients
    ]
    auth = request.headers.get("Authorization", "")
    corroborated_clients = []
    if auth.startswith("Bearer "):
        for cookie, _, (name,) in credentials:
            if not cookie:
                continue
            try:
                cookie_payload = decode_token(cookie)
            except HTTPException:
                continue
            if cookie_payload.get("type") != "refresh" or not cookie_payload.get("sid"):
                continue
            try:
                require_matching_access_session(auth, cookie_payload)
            except HTTPException:
                # A targeted logout must never clear a replacement session's cookie.
                if client:
                    raise
            else:
                corroborated_clients.append(name)
        credentials.append((auth[7:], "access", clients))
    for token, token_type, allowed_clients in credentials:
        if not token:
            continue
        try:
            try:
                payload = decode_token(token)
            except HTTPException:
                # A refresh can rotate before logout gets its row lock. A signed
                # matching access token can still identify that session for
                # revocation, even after its access lifetime has elapsed.
                if token_type != "access" or not corroborated_clients:
                    raise
                payload = decode_token(token, verify_exp=False)
                allowed_clients = tuple(corroborated_clients)
            if payload.get("type") != token_type:
                continue
            session_id = token_uuid(payload, "sid")
            member_id = token_uuid(payload, "sub")
            refresh_jti = token_uuid(payload, "jti") if token_type == "refresh" else None
        except HTTPException:
            continue
        statement = delete(AuthSession).where(
            AuthSession.id == session_id, AuthSession.member_id == member_id,
            AuthSession.client.in_(allowed_clients),
        )
        if refresh_jti is not None:
            statement = statement.where(AuthSession.refresh_jti == refresh_jti)
        await db.execute(statement)
    await db.commit()
    for name in clients:
        response.delete_cookie(key=_refresh_cookie_name(name), path="/auth", secure=True, httponly=True, samesite="strict")


# ---------------------------------------------------------------------------
# POST /auth/register  (admin only)
# ---------------------------------------------------------------------------

@router.post("/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED)
async def register(
    request: Request,
    body: RegisterRequest,
    db: AsyncSession = Depends(get_db),
    admin: Member = Depends(require_admin),
):
    """Create a new member. Admin only.

    Generates a TOTP secret and a unique pass serial number.
    """
    # Check for duplicate member_number
    existing = await db.execute(
        select(Member).where(Member.member_number == body.member_number)
    )
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Member number {body.member_number} already exists",
        )

    # Encrypt PII
    name_enc = await pgp_encrypt(db, body.name)
    email_enc = await pgp_encrypt(db, body.email)
    email_hash_val = hash_email(body.email)
    phone_enc = await pgp_encrypt(db, body.phone) if body.phone else None

    # Generate TOTP secret and encrypt it
    totp_secret = pyotp.random_base32()
    totp_enc = await pgp_encrypt(db, totp_secret)

    # Generate pass serial
    pass_serial = uuid.uuid4()

    # Parse role
    role = MemberRole(body.role)

    # Parse season_id — auto-assign active season if none specified
    if body.season_id:
        season_id = uuid.UUID(body.season_id)
    else:
        try:
            active_season = await get_active_season(db)
            season_id = active_season.id
        except HTTPException:
            season_id = None

    member = Member(
        member_number=body.member_number,
        name_encrypted=name_enc,
        email_encrypted=email_enc,
        email_hash=email_hash_val,
        phone_encrypted=phone_enc,
        role=role,
        password_hashed=hash_password(body.password),
        totp_secret_encrypted=totp_enc,
        pass_serial=pass_serial,
        device_platform=DevicePlatform.none,
        season_id=season_id,
    )
    db.add(member)
    await db.flush()

    # Audit log
    await log_event(
        db,
        event_type="member_created",
        actor_id=admin.id,
        target_id=member.id,
        detail={"member_number": body.member_number, "role": body.role},
        ip_address=request.client.host if request.client else None,
    )

    return RegisterResponse(
        id=str(member.id),
        member_number=member.member_number,
        role=member.role.value,
        pass_serial=str(pass_serial),
    )
