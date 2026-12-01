"""Offline scanner receipt tests against the disposable integration services."""

import asyncio
import hashlib
import hmac
import os
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import bcrypt
import httpx
import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.engine import make_url

from app.core.config import settings
from app.core.database import async_session_factory, engine
from app.core.encryption import pgp_encrypt
from app.core.redis import redis
from app.models import AdminEvent, Member, MemberRole, OfflineEventReceipt, Scanner, Season, Session

pytestmark = pytest.mark.skipif(
    os.getenv("MERIDIAN_TEST_INTEGRATION") != "1",
    reason="requires disposable PostgreSQL and Redis services",
)


@pytest.mark.asyncio
async def test_offline_acknowledgement_and_retry(monkeypatch):
    database_url = make_url(settings.DATABASE_URL)
    assert database_url.host in {"localhost", "127.0.0.1"}
    assert database_url.database == "meridian_test"
    assert urlparse(settings.REDIS_URL).hostname in {"localhost", "127.0.0.1"}
    monkeypatch.setattr(settings, "DEBUG_SKIP_SCAN_VALIDATION", False)

    from app.api.routers import scanner as scanner_router
    from app.main import app

    members = [uuid.uuid4() for _ in range(3)]
    serials = [uuid.uuid4() for _ in members]
    season_id = uuid.uuid4()
    scanner_id = f"test-{uuid.uuid4()}"
    scanner_key = str(uuid.uuid4())
    secret = "SYNTHETIC-TEST-SECRET"
    now = datetime.now(UTC)

    def event(member_index, action, minutes):
        serial = str(serials[member_index])
        signature = hmac.new(
            settings.NFC_HMAC_SECRET.encode(), f"{serial}:{secret}".encode(), hashlib.sha256,
        ).hexdigest()
        return {
            "event_id": str(uuid.uuid4()), "serial": serial, "method": "nfc", "action": action,
            "nfc_payload": f"frcattend://checkin?serial={serial}&payload={signature}",
            "timestamp": (now - timedelta(minutes=minutes)).isoformat(),
        }

    async with async_session_factory() as db:
        assert (await db.execute(select(Season).where(Season.is_active.is_(True)))).first() is None
        db.add(Season(
            id=season_id, name="Test season", start_date=now.date() - timedelta(days=1),
            end_date=now.date() + timedelta(days=1), is_active=True,
        ))
        db.add(Scanner(
            id=scanner_id, name="Test scanner",
            api_key_hashed=bcrypt.hashpw(scanner_key.encode(), bcrypt.gensalt(4)).decode(),
        ))
        for member_id, serial in zip(members, serials, strict=True):
            db.add(Member(
                id=member_id, member_number=member_id.hex[:12], role=MemberRole.student,
                password_hashed="unused-test-password", is_active=True, pass_serial=serial,
                totp_secret_encrypted=await pgp_encrypt(db, secret),
            ))
        await db.commit()

    headers = {"X-Scanner-Key": scanner_key}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=headers,
        ) as client:
            async def flush(events, path="/scanner/flush-queue/v2"):
                return await client.post(path, json={"events": events})

            for invalid in (None, "frcattend://checkin?serial=other&payload=" + "0" * 64):
                unsigned = dict(event(1, "checkin", 50), nfc_payload=invalid)
                rejected = (await flush([unsigned])).json()
                assert rejected["acknowledged_event_ids"] == [] and rejected["errors"]

            checkin = event(0, "checkin", 60)
            checkout = event(0, "checkout", 30)
            invalid_order = event(1, "checkout", 45)
            blocked = event(1, "checkin", 40)
            third = event(2, "checkin", 35)
            # Force an actual SQL error within the first event's savepoint.
            original_apply = scanner_router._apply_offline_event

            async def fail_one(db, scanner, serial, offline_event):
                if str(offline_event.event_id) == invalid_order["event_id"]:
                    await db.execute(text("SELECT 1 / 0"))
                await original_apply(db, scanner, serial, offline_event)

            with monkeypatch.context() as patch:
                patch.setattr(scanner_router, "_apply_offline_event", fail_one)
                batch = [checkin, invalid_order, blocked, checkout, third]
                response = await flush(batch)
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["processed"] == 3 and data["skipped"] == 2
            assert data["acknowledged_event_ids"] == [
                checkin["event_id"], checkout["event_id"], third["event_id"],
            ]
            assert data["errors"] == ["Event 1: could not reconcile", "Event 2: could not reconcile"]

            # A lost acknowledgement is safe to retry even after checkout.
            repeated = (await flush([checkin, checkout, third])).json()
            assert repeated["processed"] == 0 and repeated["errors"] == []
            assert repeated["acknowledged_event_ids"] == data["acknowledged_event_ids"]
            changed = (await flush([dict(checkin, action="checkout")])).json()
            assert changed["acknowledged_event_ids"] == [] and changed["errors"]

            # Old clients must retain the entire batch when any event fails.
            legacy = [event(1, "checkin", 20), event(1, "checkout", 25)]
            for item in legacy:
                del item["event_id"]
            assert (await flush(legacy)).status_code == 422
            assert (await flush(legacy, "/scanner/flush-queue")).status_code == 409

            # Concurrent deliveries of one new event both acknowledge it,
            # while applying the session transition only once.
            new_event = event(1, "checkin", 20)
            assert (await flush([new_event, new_event])).status_code == 422
            responses = await asyncio.gather(flush([new_event]), flush([new_event]))
            assert [response.status_code for response in responses] == [200, 200]
            assert sum(response.json()["processed"] for response in responses) == 1
            assert all(response.json()["acknowledged_event_ids"] == [new_event["event_id"]]
                       for response in responses)

            # An earlier checkout cannot close the newly opened session.
            early = (await flush([event(1, "checkout", 21)])).json()
            assert early["acknowledged_event_ids"] == [] and early["errors"]

        async with async_session_factory() as db:
            sessions = (await db.execute(select(Session).where(Session.member_id.in_(members)))).scalars().all()
            assert len(sessions) == 3
            closed = next(session for session in sessions if session.member_id == members[0])
            assert closed.duration_minutes == 30 and closed.status.value == "closed"
            assert all(session.status.value == "open" for session in sessions if session.member_id != members[0])
            receipts = (await db.execute(select(OfflineEventReceipt).where(
                OfflineEventReceipt.scanner_id == scanner_id,
            ))).scalars().all()
            assert len(receipts) == 4
    finally:
        async with async_session_factory() as db:
            await db.execute(delete(AdminEvent).where(AdminEvent.detail["scanner_id"].astext == scanner_id))
            await db.execute(delete(OfflineEventReceipt).where(OfflineEventReceipt.scanner_id == scanner_id))
            await db.execute(delete(Session).where(Session.member_id.in_(members)))
            await db.execute(delete(Member).where(Member.id.in_(members)))
            await db.execute(delete(Scanner).where(Scanner.id == scanner_id))
            await db.execute(delete(Season).where(Season.id == season_id))
            await db.commit()
        await redis.delete(f"scanner_auth:{hashlib.sha256(scanner_key.encode()).hexdigest()}")
        await redis.aclose()
        await engine.dispose()
