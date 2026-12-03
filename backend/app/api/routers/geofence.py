"""Geofence router -- exit, return, config.

- POST /geofence/exit   -- PWA reports member left the shop; starts grace period
- POST /geofence/return -- PWA reports member returned during grace period; cancels checkout
- GET  /geofence/config -- returns zone polygons and grace period for PWA
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from shapely.geometry import Point, Polygon

from app.core.config import settings
from app.core.database import get_db
from app.core.security import get_current_member
from app.models.geofence_zone import GeofenceZone
from app.models.member import Member
from app.models.session import CheckOutMethod, Session, SessionStatus
from app.schemas.geofence import (
    GeofenceExitRequest,
    GeofenceReturnRequest,
    LocationDeniedRequest,
)
from app.services.audit import log_event
from app.services.checkout import close_session, record_geofence_checkout
from app.services.notifications import notify_all_admins

router = APIRouter(prefix="/geofence", tags=["geofence"])

async def _open_session(
    db: AsyncSession, member_id: UUID, session_id: UUID | None, *, lock: bool = True,
) -> Session:
    query = select(Session).where(
        Session.member_id == member_id,
        Session.status == SessionStatus.open,
    )
    if session_id is not None:
        query = query.where(Session.id == session_id)
    if lock:
        query = query.with_for_update()
    session = (await db.execute(query)).scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail="No matching active session found")
    return session


def _grace_state(session: Session, now: datetime) -> dict:
    deadline = session.geofence_grace_deadline_at
    return {
        "session_id": str(session.id),
        "server_time": now,
        "last_observed_at": session.geofence_last_observed_at,
        "grace_deadline_at": deadline,
        "grace_period_remaining_seconds": max(0, math.ceil((deadline - now).total_seconds())) if deadline else 0,
    }


def _observation_time(observed_at: datetime | None, now: datetime) -> datetime:
    """Bound client-supplied observation ordering to a recent time window."""
    if observed_at is None:
        return now  # Legacy clients are ordered by server receipt.
    if observed_at.utcoffset() is None or not now - timedelta(seconds=30) <= observed_at <= now + timedelta(seconds=5):
        raise HTTPException(status_code=422, detail="Location observation is stale or has an invalid clock")
    return observed_at


def _ordered_observation(
    body: GeofenceExitRequest | GeofenceReturnRequest, session: Session, now: datetime,
) -> datetime | str:
    watermark = session.geofence_last_observed_at
    coordinated = "expected_last_observed_at" in body.model_fields_set
    if coordinated:
        if body.session_id is None or body.observed_at is None:
            raise HTTPException(status_code=422, detail="Coordinated reports require session_id and observed_at")
        if body.expected_last_observed_at != watermark:
            return "observation_conflict"
    try:
        observed_at = _observation_time(body.observed_at, now)
    except HTTPException:
        if coordinated:
            return "invalid_observation_clock"
        raise
    if observed_at < session.check_in_at:
        return "invalid_observation_clock" if coordinated else "stale_observation"
    if coordinated:
        # The client compares the exact previous watermark under the session
        # row lock. Advance it on every accepted report, including no-ops.
        # Acquisition clocks on different devices cannot establish exact order.
        return max(now, watermark + timedelta(microseconds=1)) if watermark else now
    if watermark is not None and observed_at <= watermark:
        return "stale_observation"
    return observed_at


def _classification_conflict(body: GeofenceExitRequest | GeofenceReturnRequest, session: Session, detail: str) -> dict:
    if "expected_last_observed_at" not in body.model_fields_set:
        raise HTTPException(status_code=422, detail=detail)
    now = datetime.now(timezone.utc)
    result = _ordered_observation(body, session, now)
    return {
        "status": result if isinstance(result, str) else "location_classification_conflict",
        **_grace_state(session, now),
    }


async def _get_zones_for_scanner(db: AsyncSession, scanner_id: str | None) -> list[dict]:
    """Fetch zone polygons linked to a specific scanner.

    If scanner_id is None or no zones are linked, returns ALL zones.
    Falls back to GEOFENCE_POLYGON env var if no DB zones exist at all.
    """
    all_zones_result = await db.execute(
        select(GeofenceZone).options(selectinload(GeofenceZone.scanners))
    )
    all_zones = all_zones_result.scalars().all()

    if not all_zones:
        # Fallback to env var
        env_polygon = settings.geofence_polygon_list
        if env_polygon:
            return [{"id": "env", "name": "Default", "polygon": env_polygon, "color": "#3388ff"}]
        return []

    def _zone_dict(z: GeofenceZone) -> dict:
        return {
            "id": str(z.id),
            "name": z.name,
            "polygon": json.loads(z.polygon_json),
            "color": z.color,
            "scanner_ids": [s.id for s in z.scanners],
        }

    # If a scanner_id is given, filter to zones linked to that scanner
    if scanner_id:
        linked = [z for z in all_zones if any(s.id == scanner_id for s in z.scanners)]
        if linked:
            return [_zone_dict(z) for z in linked]

    # No scanner filter, or no zones linked to this scanner — return all
    return [_zone_dict(z) for z in all_zones]


def _is_inside_any_polygon(
    zone_polygons: list[dict], latitude: float, longitude: float,
) -> bool:
    """Return True if the point falls inside any zone polygon + buffer."""
    lat_rad = math.radians(latitude)
    buffer_degrees = settings.GEOFENCE_BUFFER_METERS / (111320 * math.cos(lat_rad))
    point = Point(longitude, latitude)
    for zp in zone_polygons:
        coords = [(pt["lng"], pt["lat"]) for pt in zp["polygon"]]
        if len(coords) < 3:
            continue
        poly = Polygon(coords).buffer(buffer_degrees)
        if poly.contains(point):
            return True
    return False


@router.post("/exit")
async def geofence_exit(
    body: GeofenceExitRequest,
    member: Member = Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Report that a member has left the shop boundary."""

    if str(member.id) != body.member_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="member_id does not match authenticated user",
        )

    session = await _open_session(db, member.id, body.session_id)

    # Validate against zones linked to the session's scanner
    zone_polygons = await _get_zones_for_scanner(db, session.scanner_id)
    if not zone_polygons:
        return _classification_conflict(body, session, "No geofence zones configured")

    if _is_inside_any_polygon(zone_polygons, body.latitude, body.longitude):
        return _classification_conflict(body, session, "Location is within shop boundary")

    now = datetime.now(timezone.utc)
    observed_at = _ordered_observation(body, session, now)
    if isinstance(observed_at, str):
        return {"status": observed_at, **_grace_state(session, now)}
    session.geofence_last_observed_at = observed_at
    if session.geofence_grace_deadline_at is not None:
        response = {"status": "grace_period_active", **_grace_state(session, now)}
        await db.commit()
        return response

    session.geofence_exit_at = now
    session.geofence_grace_deadline_at = now + timedelta(seconds=settings.GEOFENCE_GRACE_PERIOD_SECONDS)
    await db.flush()

    await log_event(
        db,
        event_type="geofence_exit",
        actor_id=member.id,
        detail={
            "session_id": str(session.id),
            "latitude": round(body.latitude, 2),
            "longitude": round(body.longitude, 2),
            "accuracy_meters": round(body.accuracy_meters),
        },
    )

    # Notify admins that a student left the geofence
    from app.core.encryption import pgp_decrypt
    member_name = "Unknown"
    if member.name_encrypted:
        member_name = await pgp_decrypt(db, member.name_encrypted)
    await notify_all_admins(
        db,
        notification_type="geofence_exit",
        title="Student Left Shop Area",
        body=f"{member_name} ({member.member_number}) left the shop area. Grace period started ({settings.GEOFENCE_GRACE_PERIOD_SECONDS}s).",
        detail={"member_id": str(member.id), "session_id": str(session.id)},
    )

    response = {
        "status": "grace_period_started",
        "grace_period_seconds": settings.GEOFENCE_GRACE_PERIOD_SECONDS,
        **_grace_state(session, datetime.now(timezone.utc)),
    }
    await db.commit()
    return response


@router.post("/return")
async def geofence_return(
    body: GeofenceReturnRequest,
    member: Member = Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Report that a member has returned during the grace period."""

    if str(member.id) != body.member_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="member_id does not match authenticated user",
        )

    session = await _open_session(db, member.id, body.session_id)
    zone_polygons = await _get_zones_for_scanner(db, session.scanner_id)
    if not _is_inside_any_polygon(zone_polygons, body.latitude, body.longitude):
        return _classification_conflict(body, session, "Location is outside shop boundary; return not confirmed")
    deadline = session.geofence_grace_deadline_at
    now = datetime.now(timezone.utc)
    observed_at = _ordered_observation(body, session, now)
    if isinstance(observed_at, str):
        return {"status": observed_at, **_grace_state(session, now)}
    if deadline is not None and deadline <= now:
        raise HTTPException(status_code=410, detail="Grace period has expired")

    session.geofence_last_observed_at = observed_at
    session.geofence_exit_at = None
    session.geofence_grace_deadline_at = None
    response = {"status": "return_confirmed", **_grace_state(session, datetime.now(timezone.utc))}
    await db.commit()
    return response


@router.post("/checkout")
async def geofence_checkout(
    member: Member = Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
    session_id: UUID | None = Query(None),
):
    """Close the member's open session after the grace period expired."""

    session = await _open_session(db, member.id, session_id)
    deadline = session.geofence_grace_deadline_at
    if deadline is None:
        raise HTTPException(status_code=409, detail="No geofence exit recorded for this session")
    if deadline > datetime.now(timezone.utc):
        raise HTTPException(status_code=409, detail="Grace period has not expired yet")

    close_session(session, CheckOutMethod.geofence, deadline)
    await db.flush()
    await record_geofence_checkout(db, session, source="member_checkout")

    response = {"status": "checked_out", "session_id": str(session.id)}
    await db.commit()
    return response


@router.post("/location-denied")
async def report_location_denied(
    body: LocationDeniedRequest,
    member: Member = Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
):
    """Report that a member denied browser location permission."""
    if str(member.id) != body.member_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="member_id does not match authenticated user",
        )

    if body.session_id is not None:
        await _open_session(db, member.id, body.session_id)

    from app.core.encryption import pgp_decrypt
    member_name = "Unknown"
    if member.name_encrypted:
        member_name = await pgp_decrypt(db, member.name_encrypted)

    await log_event(
        db,
        event_type="location_permission_denied",
        actor_id=member.id,
        detail={"member_name": member_name},
    )

    await notify_all_admins(
        db,
        notification_type="location_permission_denied",
        title="Location Permission Denied",
        body=f"{member_name} ({member.member_number}) denied location tracking permission.",
        detail={"member_id": str(member.id), "member_number": member.member_number},
    )

    await db.commit()
    return {"status": "reported"}


@router.get("/config")
async def geofence_config(
    member: Member = Depends(get_current_member),
    db: AsyncSession = Depends(get_db),
    scanner_id: str | None = Query(None),
    session_id: UUID | None = Query(None),
):
    """Return zone polygons and grace period configuration for the PWA.

    If scanner_id is provided, only returns zones linked to that scanner.
    """
    session = None
    if session_id is not None:
        session = await _open_session(db, member.id, session_id, lock=False)
        scanner_id = session.scanner_id
    zone_polygons = await _get_zones_for_scanner(db, scanner_id)

    # Legacy: flatten all zone polygons into a single list for old clients
    all_points: list[dict[str, float]] = []
    for zp in zone_polygons:
        all_points.extend(zp["polygon"])

    return {
        "polygon": all_points,
        "zones": zone_polygons,
        "grace_period_seconds": settings.GEOFENCE_GRACE_PERIOD_SECONDS,
        "buffer_meters": settings.GEOFENCE_BUFFER_METERS,
        **(_grace_state(session, datetime.now(timezone.utc)) if session else {}),
    }
