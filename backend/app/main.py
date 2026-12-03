"""Meridian — FRC Team Attendance System API."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routers.admin import router as admin_router
from app.api.routers.auth import router as auth_router
from app.api.routers.geofence import router as geofence_router
from app.api.routers.members import router as members_router
from app.api.routers.passes import router as passes_router
from app.api.routers.scanner import router as scanner_router
from app.api.routers.sessions import router as sessions_router
from app.api.routers.notifications import router as notifications_router
from app.core.config import settings
from app.core.database import async_session_factory
from app.core.rate_limit import limiter
from app.core.redis import redis as redis_client
from app.models.auth_session import AuthSession
from app.models.member import Member
from app.models.qr_replay import QRReplay, QRReplayEpoch
from app.models.session import Session
from app.services.audit import log_event

logger = logging.getLogger("meridian.autotimeout")

AUTOTIMEOUT_INTERVAL = 30  # seconds


async def _auto_timeout_loop():
    """Background loop that closes stale sessions and expired geofence grace periods.
    
    Delegates to the concurrency-safe run_auto_timeout function.
    """
    from app.services.timeout import run_auto_timeout
    
    current_interval = AUTOTIMEOUT_INTERVAL
    while True:
        await asyncio.sleep(current_interval)
        try:
            async with async_session_factory() as db:
                await run_auto_timeout(db)
                await db.commit()
            current_interval = AUTOTIMEOUT_INTERVAL  # Reset on success
        except Exception:
            logger.exception("Auto-timeout loop error, retrying in %ds", current_interval)
            current_interval = min(current_interval * 2, 300)


async def _verify_auth_session_schema(db: AsyncSession) -> None:
    """Require the authentication session schema before accepting requests."""
    try:
        await db.execute(select(AuthSession).limit(0))
    except SQLAlchemyError as exc:
        raise RuntimeError(
            "Authentication session schema unavailable; verify database connectivity "
            "and apply Alembic migrations before starting the backend."
        ) from exc


async def _verify_pass_replay_schema(db: AsyncSession) -> None:
    """Require the Wallet scope and durable QR replay migrations."""
    try:
        await db.execute(select(Member.apple_device_id_hash).limit(0))
        await db.execute(select(QRReplay).limit(0))
        epoch = await db.get(QRReplayEpoch, True)
        if epoch is None:
            raise RuntimeError("QR replay epoch missing; apply Alembic migrations before starting the backend.")
    except SQLAlchemyError as exc:
        raise RuntimeError("Pass/replay schema unavailable; apply Alembic migrations before starting the backend.") from exc


async def _verify_geofence_schema(db: AsyncSession) -> None:
    try:
        await db.execute(select(Session.geofence_grace_deadline_at, Session.geofence_last_observed_at).limit(0))
    except SQLAlchemyError as exc:
        raise RuntimeError("Geofence schema unavailable; apply Alembic migrations before starting the backend.") from exc


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup/shutdown lifecycle."""
    # Startup: verify the required database schema and Redis connectivity.
    async with async_session_factory() as db:
        await _verify_auth_session_schema(db)
        await _verify_pass_replay_schema(db)
        await _verify_geofence_schema(db)
    await redis_client.ping()
    task = asyncio.create_task(_auto_timeout_loop())
    yield
    # Shutdown: cancel background task and close Redis
    task.cancel()
    await redis_client.aclose()


app = FastAPI(
    title="Meridian",
    description="FRC Team Attendance Tracking System",
    version="1.0.0",
    lifespan=lifespan,
)

# Rate limiting
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS — allow admin dashboard and PWA origins
if settings.CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Scanner-Key", "X-Cron-Secret", "X-Meridian-Auth-Version"],
    )


# Routers
app.include_router(auth_router)
app.include_router(members_router)
app.include_router(passes_router)
app.include_router(scanner_router)
app.include_router(geofence_router)
app.include_router(sessions_router)
app.include_router(admin_router)
app.include_router(notifications_router)


@app.get("/health")
async def health_check():
    return {"status": "ok", "service": "meridian"}
