"""Members router — CRUD, hours, sessions, pass transfer.

All endpoints require JWT auth. Most require admin role.

- GET    /members            — admin; paginated list with decrypted PII
- GET    /members/{id}       — admin or self
- PATCH  /members/{id}       — admin only; update member details
- DELETE /members/{id}       — admin only; soft delete (is_active=false), revokes pass
- POST   /members/{id}/transfer-pass — admin only; rotates pass credentials
- GET    /members/{id}/hours — admin or self; returns hour totals for active season
- GET    /members/{id}/sessions — admin or self; paginated session history
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pyotp

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import String, and_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.encryption import pgp_decrypt, pgp_encrypt
from app.core.security import get_current_member, require_admin
from app.models.auth_session import AuthSession
from app.models.member import DevicePlatform, Member, MemberRole
from app.models.scanner import Scanner
from app.models.season import Season
from app.models.session import Session, SessionStatus
from app.schemas.member import (
    MemberHoursOut,
    MemberListOut,
    MemberOut,
    MemberUpdate,
    SessionListOut,
    SessionOut,
)
from app.core.encryption import pgp_decrypt
from app.services.audit import log_event
from app.services.hours import compute_member_hours
from app.services.season import get_active_season

router = APIRouter(prefix="/members", tags=["members"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _decrypt_member(db: AsyncSession, member: Member) -> MemberOut:
    """Decrypt PII fields and return a MemberOut schema."""
    name = await pgp_decrypt(db, member.name_encrypted) if member.name_encrypted else ""
    email = await pgp_decrypt(db, member.email_encrypted) if member.email_encrypted else ""
    phone = await pgp_decrypt(db, member.phone_encrypted) if member.phone_encrypted else None

    return MemberOut(
        id=str(member.id),
        member_number=member.member_number,
        name=name,
        email=email,
        phone=phone,
        role=member.role.value,
        is_active=member.is_active,
        device_platform=member.device_platform.value,
        pass_serial=str(member.pass_serial) if member.pass_serial else None,
        photo_url=member.photo_url,
        season_id=str(member.season_id) if member.season_id else None,
        created_at=member.created_at,
    )


def _require_admin_or_self(current: Member, target_id: uuid.UUID) -> None:
    """Raise 403 unless the current member is admin or is accessing their own record."""
    if current.role != MemberRole.admin and current.id != target_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only access your own record",
        )


async def _get_member_or_404(db: AsyncSession, member_id: uuid.UUID, *, lock: bool = False) -> Member:
    """Fetch a member by UUID or raise 404."""
    query = select(Member).where(Member.id == member_id)
    if lock:
        query = query.with_for_update(key_share=True).execution_options(populate_existing=True)
    result = await db.execute(query)
    member = result.scalar_one_or_none()
    if member is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Member not found",
        )
    return member


async def _lock_admin_member_mutation(
    db: AsyncSession, request: Request, admin_id: uuid.UUID, member_id: uuid.UUID,
) -> Member:
    """Lock actor and target in a consistent order before mutating a member."""
    result = await db.execute(
        select(Member).where(Member.id.in_({admin_id, member_id})).order_by(Member.id)
        .with_for_update(key_share=True).execution_options(populate_existing=True)
    )
    members = {member.id: member for member in result.scalars()}
    if (await get_current_member(request, db)).role != MemberRole.admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    if member_id not in members:
        raise HTTPException(status_code=404, detail="Member not found")
    return members[member_id]





# ---------------------------------------------------------------------------
# GET /members/leaderboard — any authenticated member
# ---------------------------------------------------------------------------

@router.get("/leaderboard")
async def get_leaderboard(
    db: AsyncSession = Depends(get_db),
    current: Member = Depends(get_current_member),
):
    """Return top members by total hours for the active season."""
    season = await get_active_season(db)

    # Sum closed session durations grouped by member
    result = await db.execute(
        select(
            Session.member_id,
            Member.member_number,
            func.pgp_sym_decrypt(Member.name_encrypted, settings.PGP_SYM_KEY).label("name"),
            func.coalesce(func.sum(Session.duration_minutes), 0).label("total_minutes"),
        )
        .join(Member, Session.member_id == Member.id)
        .where(
            and_(
                Session.season_id == season.id,
                Session.status == SessionStatus.closed,
                Member.is_active == True,  # noqa: E712
            )
        )
        .group_by(Session.member_id, Member.member_number, Member.name_encrypted)
        .order_by(func.sum(Session.duration_minutes).desc())
        .limit(50)
    )
    rows = result.all()

    return {
        "season_name": season.name,
        "entries": [
            {
                "rank": i + 1,
                "member_id": str(row.member_id),
                "member_number": row.member_number,
                "name": row.name or "",
                "total_hours": round((row.total_minutes or 0) / 60, 1),
            }
            for i, row in enumerate(rows)
        ],
    }


# ---------------------------------------------------------------------------
# GET /members — admin only, paginated list
# ---------------------------------------------------------------------------

@router.get("", response_model=MemberListOut)
async def list_members(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    admin: Member = Depends(require_admin),
):
    """Return a paginated list of all members with decrypted PII."""
    # Total count
    count_result = await db.execute(select(func.count(Member.id)))
    total = count_result.scalar_one()

    # Paginated query
    offset = (page - 1) * page_size
    result = await db.execute(
        select(
            Member,
            func.pgp_sym_decrypt(Member.name_encrypted, settings.PGP_SYM_KEY).cast(String).label("name_dec"),
            func.pgp_sym_decrypt(Member.email_encrypted, settings.PGP_SYM_KEY).cast(String).label("email_dec"),
            func.pgp_sym_decrypt(Member.phone_encrypted, settings.PGP_SYM_KEY).cast(String).label("phone_dec"),
        )
        .order_by(Member.member_number)
        .offset(offset)
        .limit(page_size)
    )
    rows = result.all()

    items = []
    for m, name_dec, email_dec, phone_dec in rows:
        items.append(MemberOut(
            id=str(m.id),
            member_number=m.member_number,
            name=name_dec or "",
            email=email_dec or "",
            phone=phone_dec,
            role=m.role.value,
            is_active=m.is_active,
            device_platform=m.device_platform.value,
            pass_serial=str(m.pass_serial) if m.pass_serial else None,
            photo_url=m.photo_url,
            season_id=str(m.season_id) if m.season_id else None,
            created_at=m.created_at,
        ))

    return MemberListOut(items=items, total=total, page=page, page_size=page_size)


# ---------------------------------------------------------------------------
# GET /members/{id} — admin or self
# ---------------------------------------------------------------------------

@router.get("/{member_id}", response_model=MemberOut)
async def get_member(
    member_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current: Member = Depends(get_current_member),
):
    """Return a single member with decrypted PII."""
    _require_admin_or_self(current, member_id)
    member = await _get_member_or_404(db, member_id)
    return await _decrypt_member(db, member)


# ---------------------------------------------------------------------------
# PATCH /members/{id} — admin only
# ---------------------------------------------------------------------------

@router.patch("/{member_id}", response_model=MemberOut)
async def update_member(
    member_id: uuid.UUID,
    body: MemberUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Member = Depends(require_admin),
):
    """Update member details. Re-encrypts any changed PII fields."""
    member = await _lock_admin_member_mutation(db, request, admin.id, member_id)

    changes: dict[str, str] = {}
    revoke_sessions = False

    # PII fields — re-encrypt if provided
    if body.name is not None:
        member.name_encrypted = await pgp_encrypt(db, body.name)
        changes["name"] = "updated"

    if body.email is not None:
        from app.core.security import hash_email
        member.email_encrypted = await pgp_encrypt(db, body.email)
        member.email_hash = hash_email(body.email)
        changes["email"] = "updated"

    if body.phone is not None:
        member.phone_encrypted = await pgp_encrypt(db, body.phone)
        changes["phone"] = "updated"

    # Plain fields
    if body.role is not None:
        revoke_sessions = MemberRole(body.role) != member.role
        member.role = MemberRole(body.role)
        changes["role"] = body.role

    if body.is_active is not None:
        revoke_sessions = revoke_sessions or not body.is_active
        member.is_active = body.is_active
        changes["is_active"] = str(body.is_active)

    if body.photo_url is not None:
        member.photo_url = body.photo_url
        changes["photo_url"] = "updated"

    if body.season_id is not None:
        member.season_id = uuid.UUID(body.season_id)
        changes["season_id"] = body.season_id

    await db.flush()
    if revoke_sessions:
        await db.execute(delete(AuthSession).where(AuthSession.member_id == member.id))

    # Audit log
    await log_event(
        db,
        event_type="member_updated",
        actor_id=admin.id,
        target_id=member.id,
        detail={"fields_changed": changes},
        ip_address=request.client.host if request.client else None,
    )

    result = await _decrypt_member(db, member)
    await db.commit()
    return result


# ---------------------------------------------------------------------------
# DELETE /members/{id} — admin only, soft delete
# ---------------------------------------------------------------------------

@router.delete("/{member_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_member(
    member_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Member = Depends(require_admin),
):
    """Soft-delete a member: deactivate and revoke pass credentials."""
    member = await _lock_admin_member_mutation(db, request, admin.id, member_id)

    member.is_active = False
    member.device_push_token = None
    member.apple_device_id_hash = None
    member.pass_auth_token_hashed = None

    await db.flush()
    await db.execute(delete(AuthSession).where(AuthSession.member_id == member.id))

    await log_event(
        db,
        event_type="member_soft_deleted",
        actor_id=admin.id,
        target_id=member.id,
        detail={"member_number": member.member_number},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()


# ---------------------------------------------------------------------------
# POST /members/{id}/transfer-pass — admin only
# ---------------------------------------------------------------------------

@router.post("/{member_id}/transfer-pass", status_code=status.HTTP_204_NO_CONTENT)
async def transfer_pass(
    member_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: Member = Depends(require_admin),
):
    """Revoke existing credentials and allow enrollment on a new device."""
    member = await _lock_admin_member_mutation(db, request, admin.id, member_id)
    member.device_push_token = None
    member.device_platform = DevicePlatform.none
    member.apple_device_id_hash = None
    member.device_fingerprint = None
    member.pass_auth_token_hashed = None

    # Preserve unprovisioned members and repair incomplete credential pairs.
    if member.pass_serial is not None or member.totp_secret_encrypted is not None:
        member.pass_serial = uuid.uuid4()
        member.totp_secret_encrypted = await pgp_encrypt(db, pyotp.random_base32())
        await db.execute(update(Scanner).values(
            offline_cache_version=Scanner.offline_cache_version + 1,
        ))

    await db.flush()
    await db.execute(delete(AuthSession).where(AuthSession.member_id == member.id))

    await log_event(
        db,
        event_type="pass_transfer_authorized",
        actor_id=admin.id,
        target_id=member.id,
        detail={"member_number": member.member_number},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()


# ---------------------------------------------------------------------------
# GET /members/{id}/qr-code — self only; returns TOTP secret for QR display
# ---------------------------------------------------------------------------

@router.get("/{member_id}/qr-code")
async def get_qr_code_data(
    member_id: uuid.UUID,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current: Member = Depends(get_current_member),
):
    """Return the member's TOTP secret and pass serial for client-side QR generation."""
    _require_admin_or_self(current, member_id)
    member = await _get_member_or_404(db, member_id, lock=True)
    # Authentication may have preceded a transfer while this request waited.
    _require_admin_or_self(await get_current_member(request, db), member_id)
    if not member.is_active or not member.totp_secret_encrypted or not member.pass_serial:
        raise HTTPException(status_code=404, detail="No pass provisioned for this member")

    totp_secret = await pgp_decrypt(db, member.totp_secret_encrypted)
    response.headers["Cache-Control"] = "no-store"

    return {
        "serial": str(member.pass_serial),
        "totp_secret": totp_secret,
    }


# ---------------------------------------------------------------------------
# GET /members/{id}/hours — admin or self
# ---------------------------------------------------------------------------

@router.get("/{member_id}/hours", response_model=MemberHoursOut)
async def get_member_hours(
    member_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current: Member = Depends(get_current_member),
):
    """Return hour totals for the active season (today, this week, season)."""
    _require_admin_or_self(current, member_id)
    member = await _get_member_or_404(db, member_id)
    season = await get_active_season(db)

    now = datetime.now(timezone.utc)
    hours_today, hours_week, hours_season = await compute_member_hours(
        db, member_id, season, now
    )

    return MemberHoursOut(
        member_id=str(member_id),
        hours_today=round(hours_today, 2),
        hours_this_week=round(hours_week, 2),
        hours_this_season=round(hours_season, 2),
        daily_cap=float(season.daily_hour_cap),
        weekly_cap=float(season.weekly_hour_cap),
        season_cap=float(season.season_hour_cap),
    )


# ---------------------------------------------------------------------------
# GET /members/{id}/sessions — admin or self, paginated
# ---------------------------------------------------------------------------

@router.get("/{member_id}/sessions", response_model=SessionListOut)
async def list_member_sessions(
    member_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    session_status: str | None = Query(None, alias="status"),
    db: AsyncSession = Depends(get_db),
    current: Member = Depends(get_current_member),
):
    """Return paginated session history for a member."""
    _require_admin_or_self(current, member_id)
    await _get_member_or_404(db, member_id)

    # Base filters
    filters = [Session.member_id == member_id]
    if session_status is not None:
        filters.append(Session.status == SessionStatus(session_status))

    # Total count
    count_result = await db.execute(
        select(func.count(Session.id)).where(and_(*filters))
    )
    total = count_result.scalar_one()

    # Paginated query
    offset = (page - 1) * page_size
    result = await db.execute(
        select(Session)
        .where(and_(*filters))
        .order_by(Session.check_in_at.desc())
        .offset(offset)
        .limit(page_size)
    )
    sessions = result.scalars().all()

    items = [
        SessionOut(
            id=str(s.id),
            member_id=str(s.member_id),
            season_id=str(s.season_id),
            scanner_id=s.scanner_id,
            check_in_at=s.check_in_at,
            check_out_at=s.check_out_at,
            duration_minutes=s.duration_minutes,
            check_in_method=s.check_in_method.value,
            check_out_method=s.check_out_method.value if s.check_out_method else None,
            status=s.status.value,
            flag_reason=s.flag_reason,
            created_at=s.created_at,
        )
        for s in sessions
    ]

    return SessionListOut(items=items, total=total, page=page, page_size=page_size)
