"""Scanner router — check-in, check-out, cache sync, heartbeat, offline flush.

All endpoints authenticate via the ``X-Scanner-Key`` header using the
``get_current_scanner`` dependency.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import uuid
from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.encryption import pgp_decrypt
from app.core.rate_limit import limiter
from app.core.redis import get_redis
from app.core.security import get_current_scanner
from app.models.member import Member
from app.models.offline_event import OfflineEventReceipt
from app.models.scanner import Scanner
from app.models.season import Season
from app.models.session import CheckInMethod, CheckOutMethod, Session, SessionStatus
from app.schemas.scanner import (
    CheckInResponse,
    CheckOutResponse,
    FlushQueueRequest,
    FlushQueueResponse,
    HeartbeatRequest,
    HeartbeatResponse,
    OfflineEvent,
    ScanRequest,
)
from app.services.audit import log_event
from app.services.checkout import close_session, record_geofence_checkout
from app.services.hour_caps import evaluate_hour_caps
from app.services.hours import compute_member_hours
from app.services.scan_validation import validate_durable_totp, validate_nfc_payload
from app.services.season import get_active_season

logger = logging.getLogger("meridian.scanner")

router = APIRouter(prefix="/scanner", tags=["scanner"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _get_member_by_serial(db: AsyncSession, serial: str) -> Member:
    """Lock an active member for a scanner attendance transition."""
    # PostgreSQL FOR NO KEY UPDATE serializes scanner transitions without
    # blocking foreign-key checks from session timeout notifications.
    try:
        serial_uuid = uuid.UUID(serial)
    except ValueError:
        raise HTTPException(404, "Member not found for the given pass serial") from None
    result = await db.execute(
        select(Member).where(
            Member.pass_serial == serial_uuid,
            Member.is_active == True,  # noqa: E712
        ).with_for_update(key_share=True).execution_options(populate_existing=True)
    )
    member = result.scalar_one_or_none()
    if member is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Member not found for the given pass serial",
        )
    return member



async def _validate_scan(
    body: ScanRequest,
    member: Member,
    db: AsyncSession,
    redis_client: Redis,
    *,
    consume: bool = True,
) -> None:
    """Run NFC or QR validation. Raises 401 on failure.

    When ``settings.DEBUG_SKIP_SCAN_VALIDATION`` is True the cryptographic
    checks are bypassed — this allows the scanner simulator (and curl) to
    test the full check-in/check-out flow without real NFC hardware or a
    valid TOTP authenticator.
    """
    if settings.DEBUG_SKIP_SCAN_VALIDATION:
        return  # dev mode — accept any scan payload

    if member.totp_secret_encrypted is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Member has no TOTP secret configured",
        )

    if body.method == "nfc":
        if body.nfc_payload is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="nfc_payload is required for NFC method",
            )
        valid = await validate_nfc_payload(
            pass_serial=str(member.pass_serial),
            nfc_payload=body.nfc_payload,
            member_totp_secret_encrypted=member.totp_secret_encrypted,
            db=db,
        )
    elif body.method == "qr":
        if body.totp_code is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="totp_code is required for QR method",
            )
        at = datetime.now(UTC)
        valid = await validate_durable_totp(
            body.totp_code, member.totp_secret_encrypted, db, member.id, member.pass_serial, at,
            historical=False, consume=consume, redis_client=redis_client,
        )
    else:
        valid = False

    if not valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Scan validation failed",
        )


# ---------------------------------------------------------------------------
# POST /scanner/checkin
# ---------------------------------------------------------------------------

@router.post("/checkin", response_model=CheckInResponse)
@limiter.limit("60/minute")
async def scanner_checkin(
    body: ScanRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
    scanner: Scanner = Depends(get_current_scanner),
):
    """Process a scanner check-in event."""
    member = await _get_member_by_serial(db, body.serial)

    # Reject duplicate check-in (member already has an open session)
    open_result = await db.execute(
        select(Session).where(
            and_(
                Session.member_id == member.id,
                Session.status == SessionStatus.open,
            )
        ).with_for_update()
    )
    open_session = open_result.scalar_one_or_none()
    # The kiosk retries as checkout after a 409. Validate the credential before
    # revealing the conflict, reserving it only when a transition can occur.
    await _validate_scan(body, member, db, redis_client, consume=open_session is None)
    if open_session is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Member already has an open session",
        )

    season = await get_active_season(db)
    now = datetime.now(UTC)

    new_session = Session(
        member_id=member.id,
        season_id=season.id,
        scanner_id=scanner.id,
        check_in_at=now,
        check_in_method=CheckInMethod(body.method),
        status=SessionStatus.open,
    )

    # Store selfie reference if provided
    if body.selfie_base64:
        new_session.selfie_url = f"selfie://{member.id}/{now.isoformat()}"

    db.add(new_session)

    # Update scanner last_seen_at
    scanner.last_seen_at = now

    await db.flush()

    # Decrypt member name for the response
    member_name = (
        await pgp_decrypt(db, member.name_encrypted)
        if member.name_encrypted
        else ""
    )

    await log_event(
        db,
        event_type="scanner_checkin",
        target_id=member.id,
        detail={
            "scanner_id": scanner.id,
            "method": body.method,
            "session_id": str(new_session.id),
        },
        ip_address=request.client.host if request.client else None,
    )

    await db.commit()
    return CheckInResponse(
        success=True,
        member_name=member_name,
        check_in_at=now,
        session_id=str(new_session.id),
    )


# ---------------------------------------------------------------------------
# POST /scanner/checkout
# ---------------------------------------------------------------------------

@router.post("/checkout", response_model=CheckOutResponse)
@limiter.limit("60/minute")
async def scanner_checkout(
    body: ScanRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
    scanner: Scanner = Depends(get_current_scanner),
):
    """Process a scanner check-out event."""
    member = await _get_member_by_serial(db, body.serial)

    # Find the open session for this member
    open_result = await db.execute(
        select(Session).where(
            and_(
                Session.member_id == member.id,
                Session.status == SessionStatus.open,
            )
        ).with_for_update()
    )
    open_session = open_result.scalar_one_or_none()
    await _validate_scan(body, member, db, redis_client, consume=open_session is not None)
    if open_session is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No open session found for this member",
        )

    now = datetime.now(UTC)

    close_session(open_session, CheckOutMethod(body.method), now)
    await record_geofence_checkout(db, open_session, source="scanner_checkout")

    # Store selfie reference if provided
    if body.selfie_base64:
        open_session.selfie_url = f"selfie://{member.id}/{now.isoformat()}"

    # Update scanner last_seen_at
    scanner.last_seen_at = now

    await db.flush()

    # Decrypt member name
    member_name = (
        await pgp_decrypt(db, member.name_encrypted)
        if member.name_encrypted
        else ""
    )

    # Compute hour totals
    season = await get_active_season(db)
    hours_today, hours_week, hours_season = await compute_member_hours(
        db, member.id, season, now
    )

    # Evaluate hour caps and create warnings if thresholds reached
    # TODO(Phase 11): send push notifications based on hour_warnings
    hour_warnings = await evaluate_hour_caps(db, member.id, season)

    await log_event(
        db,
        event_type="scanner_checkout",
        target_id=member.id,
        detail={
            "scanner_id": scanner.id,
            "method": body.method,
            "session_id": str(open_session.id),
            "duration_minutes": open_session.duration_minutes,
        },
        ip_address=request.client.host if request.client else None,
    )

    await db.commit()
    return CheckOutResponse(
        success=True,
        member_name=member_name,
        duration_minutes=open_session.duration_minutes,
        total_hours_today=hours_today,
        total_hours_week=hours_week,
        total_hours_season=hours_season,
    )


# ---------------------------------------------------------------------------
# GET /scanner/cache
# ---------------------------------------------------------------------------

@router.get("/cache", response_model=None)
async def scanner_cache(
    db: AsyncSession = Depends(get_db),
    scanner: Scanner = Depends(get_current_scanner),
):
    """Return a signed JSON snapshot of all active members for offline cache."""
    result = await db.execute(
        select(Member).where(Member.is_active == True)  # noqa: E712
    )
    members = result.scalars().all()

    open_result = await db.execute(
        select(Session.member_id).where(Session.status == SessionStatus.open)
    )
    open_member_ids = set(open_result.scalars().all())

    members_data = []
    for m in members:
        entry = {
            "id": str(m.id),
            "pass_serial": str(m.pass_serial) if m.pass_serial else None,
            "member_number": m.member_number,
            "has_open_session": m.id in open_member_ids,
        }
        members_data.append(entry)

    payload = {
        "cache_version": scanner.offline_cache_version,
        "members": members_data,
    }

    payload_bytes = json.dumps(payload, sort_keys=True).encode()
    signature = hmac.new(
        settings.NFC_HMAC_SECRET.encode(),
        payload_bytes,
        hashlib.sha256,
    ).hexdigest()

    return JSONResponse(
        content=payload,
        headers={"X-Cache-Signature": signature},
    )


# ---------------------------------------------------------------------------
# POST /scanner/heartbeat
# ---------------------------------------------------------------------------

@router.post("/heartbeat", response_model=HeartbeatResponse)
async def scanner_heartbeat(
    body: HeartbeatRequest,
    db: AsyncSession = Depends(get_db),
    scanner: Scanner = Depends(get_current_scanner),
):
    """Accept a scanner heartbeat and report whether the cache is stale."""
    now = datetime.now(UTC)
    scanner.last_seen_at = now
    await db.flush()

    cache_stale = body.cache_version != scanner.offline_cache_version

    return HeartbeatResponse(cache_stale=cache_stale)


# ---------------------------------------------------------------------------
# POST /scanner/flush-queue
# ---------------------------------------------------------------------------

@router.post("/flush-queue", response_model=FlushQueueResponse)
@router.post("/flush-queue/v2", response_model=FlushQueueResponse)
async def scanner_flush_queue(
    body: FlushQueueRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    scanner: Scanner = Depends(get_current_scanner),
):
    """Apply ordered offline events and acknowledge only committed receipts."""
    processed = 0
    skipped = 0
    errors: list[str] = []
    acknowledged: list[uuid.UUID] = []
    blocked_serials: set[str] = set()
    scanner_id = scanner.id
    legacy = any(event.event_id is None for event in body.events)
    if legacy and any(event.event_id is not None for event in body.events):
        raise HTTPException(422, "Offline event IDs must be supplied for the entire batch")
    if legacy and request.url.path.endswith("/v2"):
        raise HTTPException(422, "Offline event IDs are required for v2")
    event_ids = [event.event_id for event in body.events if event.event_id is not None]
    if len(set(event_ids)) != len(event_ids):
        raise HTTPException(422, "Offline event IDs must be unique within a batch")

    # Serialize batches for this scanner without taking a scanner row write
    # lock. Cache invalidation must be able to update that row while a batch
    # waits for an attendance session held by another transaction.
    await db.execute(select(func.pg_advisory_xact_lock(
        func.hashtextextended(f"meridian:offline-receipts:{scanner_id}", 0),
    )))

    # Acquire member locks in the same order as administrative mutations,
    # independent of the chronological order in which events must be applied.
    serials = set()
    for event in body.events:
        try:
            serials.add(uuid.UUID(event.serial))
        except ValueError:
            continue
    locked_serials = {
        str(serial) for serial in (await db.execute(
            select(Member.pass_serial).where(
                Member.pass_serial.in_(serials), Member.is_active.is_(True),
            ).order_by(Member.id).with_for_update(key_share=True)
        )).scalars()
    }
    for idx, event in enumerate(body.events):
        serial = event.serial
        try:
            serial = str(uuid.UUID(serial))
            already_applied = False
            async with db.begin_nested():
                if event.event_id is not None:
                    digest = hashlib.sha256(event.model_dump_json().encode()).hexdigest()
                    receipt = await db.execute(
                        insert(OfflineEventReceipt).values(
                            scanner_id=scanner_id, event_id=event.event_id, payload_digest=digest,
                        ).on_conflict_do_nothing().returning(OfflineEventReceipt.event_id)
                    )
                    if receipt.scalar_one_or_none() is None:
                        existing = await db.get(OfflineEventReceipt, (scanner_id, event.event_id))
                        if existing is None or not hmac.compare_digest(existing.payload_digest, digest):
                            raise HTTPException(409, "Event ID already used with different contents")
                        already_applied = True

                if not already_applied:
                    if serial in blocked_serials:
                        raise HTTPException(409, "Earlier event for member remains pending")
                    if serial not in locked_serials:
                        raise HTTPException(404, "Member not found for the given pass serial")
                    await _apply_offline_event(db, scanner_id, serial, event)
                    await db.flush()
            if already_applied:
                skipped += 1
            else:
                processed += 1
            if event.event_id is not None:
                acknowledged.append(event.event_id)
        except (HTTPException, SQLAlchemyError, ValueError) as exc:
            # Preserve unresolved events and avoid exposing database error text
            # or member identifiers in responses and logs.
            blocked_serials.add(serial)
            errors.append(f"Event {idx}: could not reconcile")
            skipped += 1
            if isinstance(exc, SQLAlchemyError):
                logger.warning("Offline event %d database failure (%s)", idx, type(exc).__name__)
            if legacy:
                # Older kiosks discard the entire batch on any 2xx response.
                # Roll back all events when the batch cannot be fully applied.
                raise HTTPException(409, "Offline batch requires reconciliation") from None

    await log_event(
        db,
        event_type="scanner_flush_queue",
        detail={
            "scanner_id": scanner_id,
            "total_events": len(body.events),
            "processed": processed,
            "skipped": skipped,
            "error_count": len(errors),
        },
        ip_address=request.client.host if request.client else None,
    )
    # Do not acknowledge events until the transaction (including receipts)
    # commits. A lost response can then be retried without reapplying scans.
    await db.commit()
    return FlushQueueResponse(
        processed=processed,
        skipped=skipped,
        errors=errors,
        acknowledged_event_ids=acknowledged,
    )


async def _apply_offline_event(
    db: AsyncSession, scanner_id: str, serial: str, event: OfflineEvent,
) -> None:
    if event.timestamp.utcoffset() is None or event.timestamp > datetime.now(UTC):
        raise HTTPException(409, "Invalid offline event time")

    member = await _get_member_by_serial(db, serial)
    if not settings.DEBUG_SKIP_SCAN_VALIDATION:
        secret = member.totp_secret_encrypted
        if secret is None:
            raise HTTPException(401, "Offline scan validation failed")
        if event.method == "nfc":
            valid = event.nfc_payload is not None and await validate_nfc_payload(
                serial, event.nfc_payload, secret, db,
            )
        else:
            valid = event.totp_code is not None and await validate_durable_totp(
                event.totp_code, secret, db, member.id, member.pass_serial, event.timestamp,
                historical=True, consume=True,
            )
        if not valid:
            raise HTTPException(401, "Offline scan validation failed")
    if event.action == "checkin":
        # An offline open session cannot overlap any later or still-open
        # session. Historical conflicts require reconciliation by an admin.
        conflict = await db.execute(
            select(Session.id).where(
                Session.member_id == member.id,
                (Session.status == SessionStatus.open)
                | (Session.check_in_at >= event.timestamp)
                | (Session.check_out_at > event.timestamp),
            ).limit(1)
        )
        if conflict.scalar_one_or_none() is not None:
            raise HTTPException(409, "Conflicting attendance session")
        scan_date = event.timestamp.astimezone(UTC).date()
        seasons = (await db.execute(select(Season.id).where(
            Season.start_date <= scan_date, Season.end_date >= scan_date,
        ).limit(2))).scalars().all()
        if len(seasons) != 1:
            raise HTTPException(409, "Offline event requires season reconciliation")
        session = Session(
            member_id=member.id, season_id=seasons[0], scanner_id=scanner_id,
            check_in_at=event.timestamp, check_in_method=CheckInMethod(event.method),
            status=SessionStatus.open,
        )
        db.add(session)
    else:
        result = await db.execute(
            select(Session).where(
                Session.member_id == member.id, Session.status == SessionStatus.open,
            ).with_for_update()
        )
        session = result.scalar_one_or_none()
        if session is None or event.timestamp < session.check_in_at:
            raise HTTPException(409, "No matching open attendance session")
        close_session(session, CheckOutMethod(event.method), event.timestamp)
        await record_geofence_checkout(db, session, source="offline_checkout")

    if event.selfie_base64:
        session.selfie_url = f"selfie://{member.id}/{event.timestamp.isoformat()}"
