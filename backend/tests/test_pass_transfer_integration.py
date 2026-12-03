"""Pass transfer lifecycle with isolated PostgreSQL and synthetic Wallet credentials."""

import asyncio
import hashlib
import hmac
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import urlparse

import bcrypt
import httpx
import pyotp
import pytest
from fastapi import Depends, Request
from sqlalchemy import delete, or_, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session_factory, engine, get_db
from app.core.encryption import pgp_encrypt
from app.core.redis import redis
from app.core.security import get_current_member, hash_email, require_admin
from app.models import (
    AdminEvent,
    HourWarning,
    Member,
    MemberRole,
    OfflineEventReceipt,
    Scanner,
    Season,
    Session,
)
from app.models.member import DevicePlatform
from app.models.notification import Notification
from app.models.session import CheckInMethod, SessionStatus
from app.services.apple_pass import generate_nfc_payload

pytestmark = pytest.mark.skipif(
    os.getenv("MERIDIAN_TEST_INTEGRATION") != "1",
    reason="requires disposable PostgreSQL and Redis",
)


@pytest.mark.asyncio
async def test_pass_transfer_revokes_credentials_and_waiting_requests(monkeypatch):
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"} and url.database == "meridian_test"
    assert urlparse(settings.REDIS_URL).hostname in {"localhost", "127.0.0.1"}
    from app.api.routers import passes
    from app.main import app

    member_id, admin_id, serial, season_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    scanner_id, scanner_key = f"test-{uuid.uuid4()}", str(uuid.uuid4())
    password = "synthetic-test-password"
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
    secret = pyotp.random_base32()
    apple_token = hmac.new(settings.NFC_HMAC_SECRET.encode(), secret.encode(), hashlib.sha256).hexdigest()
    now = datetime.now(UTC)
    old_event = {
        "event_id": str(uuid.uuid4()), "serial": str(serial), "method": "nfc", "action": "checkin",
        "nfc_payload": generate_nfc_payload(str(serial), secret),
        "timestamp": (now - timedelta(minutes=5)).isoformat(),
    }
    pending_event = dict(old_event, event_id=str(uuid.uuid4()), action="checkout", timestamp=now.isoformat())
    monkeypatch.setattr(settings, "DEBUG_SKIP_SCAN_VALIDATION", False)
    monkeypatch.setattr(settings, "APPLE_PASS_TYPE_ID", "pass.test")
    async with async_session_factory() as db:
        assert (await db.execute(select(Season).where(Season.is_active.is_(True)))).first() is None
        db.add_all([
            Season(id=season_id, name="Transfer test season", is_active=True,
                   start_date=now.date() - timedelta(days=1), end_date=now.date() + timedelta(days=1)),
            Member(id=admin_id, member_number=admin_id.hex[:12], role=MemberRole.admin,
                   email_hash=hash_email(f"{admin_id}@example.test"), password_hashed=hashed),
            Member(id=member_id, member_number=member_id.hex[:12], role=MemberRole.student,
                   email_hash=hash_email(f"{member_id}@example.test"), password_hashed=hashed,
                   pass_serial=serial, totp_secret_encrypted=await pgp_encrypt(db, secret),
                   pass_auth_token_hashed=bcrypt.hashpw(apple_token.encode(), bcrypt.gensalt(4)).decode(),
                   device_platform=DevicePlatform.ios, device_push_token="old-push-token",
                   device_fingerprint="old-device"),
            Scanner(id=scanner_id, name="Synthetic scanner", offline_cache_version=7,
                    api_key_hashed=bcrypt.hashpw(scanner_key.encode(), bcrypt.gensalt(4)).decode()),
        ])
        await db.commit()

    # Test routing and credential generation without contacting Wallet providers.
    issued = []
    def generate(**kwargs):
        issued.append(kwargs)
        if kwargs["member_name"] == "Updated synthetic name":
            return b"updated-synthetic-pkpass"
        return b"synthetic-pkpass"
    monkeypatch.setattr(passes, "generate_pkpass", generate)
    provider_started = asyncio.Event()
    provider_release = asyncio.Event()

    async def create_google_pass(**kwargs):
        if kwargs["pass_serial"] == str(serial):
            provider_started.set()
            await provider_release.wait()
        return {}

    monkeypatch.setattr(passes, "create_or_update_pass", create_google_pass)
    monkeypatch.setattr(passes, "generate_add_to_wallet_url", lambda **kwargs: "https://wallet.example.test/" + kwargs["pass_serial"])
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("192.0.2.50", 12345))
    path = f"/members/{member_id}"
    qr_path = f"{path}/qr-code"
    download_path = f"/passes/download/{member_id}"
    android_path = "/passes/android/register"
    scanner_headers = {"X-Scanner-Key": scanner_key}
    used_qr_keys = []
    apple_headers = {"Authorization": f"ApplePass {apple_token}"}
    old_apple_path = f"/passes/register/old-device/pass.test/{serial}"
    paused = asyncio.Queue()
    release = asyncio.Event()

    async def pause_after_auth(request: Request, db: Annotated[AsyncSession, Depends(get_db)]):
        member = await get_current_member(request, db)
        if request.url.path in {qr_path, download_path, android_path}:
            await paused.put(request.url.path)
            await release.wait()
        return member

    def credentials(identity, fingerprint=None):
        return {"email": f"{identity}@example.test", "password": password, "device_fingerprint": fingerprint}

    def bearer(response):
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    async def fail_commit(_session):
        raise RuntimeError("Synthetic commit failure")

    try:
        async with (
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as admin,
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as client,
        ):
            admin_headers = bearer(await admin.post("/auth/login?client=admin", json=credentials(admin_id)))
            old_headers = bearer(await client.post("/auth/login?client=member", json=credentials(member_id, "old-device")))
            assert (await client.post("/auth/login?client=member", json=credentials(member_id))).status_code == 403
            assert (await client.get(qr_path, headers=old_headers)).json()["totp_secret"] == secret
            old_list_path = "/passes/devices/old-device/registrations/pass.test"
            other_list_path = "/passes/devices/other-device/registrations/pass.test"
            # Existing registrations have no device ID. A valid pass and its
            # original push token are required to restore their scope.
            assert (await client.get(old_list_path)).status_code == 204
            assert (await client.get(other_list_path)).status_code == 204
            assert (await client.post(old_apple_path, headers=apple_headers, json={"pushToken": "wrong"})).status_code == 409
            assert (await client.post(old_apple_path, headers=apple_headers, json={"pushToken": "old-push-token"})).status_code == 201
            assert (await client.post(old_apple_path, headers=apple_headers, json={"pushToken": "old-push-token"})).status_code == 200
            assert (await client.get(old_list_path)).json()["serialNumbers"] == [str(serial)]
            assert (await client.get(other_list_path)).status_code == 204
            assert (await client.get("/passes/devices/old-device/registrations/pass.other")).status_code == 404
            assert (await client.delete(old_apple_path.replace("old-device", "other-device"), headers=apple_headers)).status_code == 404
            assert (await client.post(old_apple_path.replace("old-device", "other-device"), headers=apple_headers, json={"pushToken": "old-push-token"})).status_code == 409
            assert (await client.post(android_path, headers=old_headers, json={"member_id": str(member_id), "push_token": "old-push-token"})).status_code == 409
            assert (await admin.get("/scanner/cache", headers=scanner_headers)).json()["cache_version"] == 7
            assert (await client.post(f"{path}/transfer-pass", headers=old_headers)).status_code == 403
            receipt = await client.post("/scanner/flush-queue/v2", headers=scanner_headers, json={"events": [old_event]})
            assert receipt.status_code == 200 and receipt.json()["acknowledged_event_ids"] == [old_event["event_id"]]
            async with async_session_factory() as db:
                original_session = await db.scalar(select(Session.id).where(Session.member_id == member_id))
                assert original_session is not None

            with monkeypatch.context() as patch:
                patch.setattr(AsyncSession, "commit", fail_commit)
                assert (await admin.post(f"{path}/transfer-pass", headers=admin_headers)).status_code == 500
            assert (await client.get(qr_path, headers=old_headers)).json()["serial"] == str(serial)
            async with async_session_factory() as db:
                member = await db.get(Member, member_id)
                assert member.device_fingerprint == "old-device"
                assert member.device_push_token == "old-push-token"
                assert member.apple_device_id_hash == hashlib.sha256(b"old-device").hexdigest()
                assert (await db.get(Scanner, scanner_id)).offline_cache_version == 7
                assert await db.scalar(select(AdminEvent).where(AdminEvent.target_id == member_id, AdminEvent.event_type == "pass_transfer_authorized")) is None

            # Model a migrated registration without device scope whose push
            # token has since changed. Recovery must require admin transfer.
            async with async_session_factory() as db:
                member = await db.get(Member, member_id)
                member.apple_device_id_hash = None
                await db.commit()
            assert (await client.get(old_list_path)).status_code == 204
            assert (await client.delete(old_apple_path, headers=apple_headers)).status_code == 404
            assert (await client.post(old_apple_path, headers=apple_headers, json={"pushToken": "changed-token"})).status_code == 409

            google_download = asyncio.create_task(client.get(download_path, headers={**old_headers, "User-Agent": "Android"}))
            tasks = []
            try:
                await asyncio.wait_for(provider_started.wait(), timeout=10)
                app.dependency_overrides[get_current_member] = pause_after_auth
                tasks = [asyncio.create_task(client.get(qr_path, headers=old_headers)),
                         asyncio.create_task(client.get(download_path, headers=old_headers)),
                         asyncio.create_task(client.post(android_path, headers=old_headers, json={"member_id": str(member_id), "push_token": "stale"}))]
                for _ in tasks:
                    await asyncio.wait_for(paused.get(), timeout=10)
                response = await asyncio.wait_for(admin.post(f"{path}/transfer-pass", headers=admin_headers), timeout=10)
                assert response.status_code == 204, response.text
            finally:
                release.set()
                provider_release.set()
                stale = await asyncio.gather(*tasks, google_download)
                app.dependency_overrides.pop(get_current_member, None)
            assert [response.status_code for response in stale] == [401, 401, 401, 401]
            assert not issued
            assert (await client.post("/auth/refresh?client=member", headers=old_headers)).status_code == 401
            assert (await client.post("/auth/login?client=member", json=credentials(member_id))).status_code == 403
            assert (await client.post(old_apple_path, headers=apple_headers, json={"pushToken": "old-push-token"})).status_code == 404
            assert (await client.delete(old_apple_path, headers=apple_headers)).status_code == 404
            assert (await client.get(f"/passes/latest/pass.test/{serial}", headers=apple_headers)).status_code == 404
            assert (await client.get(old_list_path)).status_code == 204
            for scan in ({"method": "qr", "totp_code": pyotp.TOTP(secret).now()},
                         {"method": "nfc", "nfc_payload": generate_nfc_payload(str(serial), secret)}):
                assert (await client.post("/scanner/checkin", headers=scanner_headers,
                                          json={"serial": str(serial), **scan})).status_code == 404

            assert (await client.post("/scanner/heartbeat", headers=scanner_headers,
                                      json={"scanner_id": scanner_id, "cache_version": 7})).json()["cache_stale"]
            repeated = await client.post("/scanner/flush-queue/v2", headers=scanner_headers,
                                         json={"events": [old_event, pending_event]})
            assert repeated.status_code == 200
            assert repeated.json()["acknowledged_event_ids"] == [old_event["event_id"]]
            assert repeated.json()["processed"] == 0 and repeated.json()["errors"]
            new_headers = bearer(await client.post("/auth/login?client=member", json=credentials(member_id, "new-device")))
            assert (await client.post("/auth/login?client=member", json=credentials(member_id, "old-device"))).status_code == 403
            assert (await client.post("/auth/login?client=member", json=credentials(member_id, " "))).status_code == 403
            qr = await client.get(qr_path, headers=new_headers)
            assert qr.status_code == 200 and qr.headers["Cache-Control"] == "no-store"
            new_pass = qr.json()
            assert new_pass["serial"] != str(serial) and new_pass["totp_secret"] != secret
            cache = (await client.get("/scanner/cache", headers=scanner_headers)).json()
            assert cache["cache_version"] == 8
            cached_member = next(m for m in cache["members"] if m["id"] == str(member_id))
            assert cached_member["pass_serial"] == new_pass["serial"] and cached_member["has_open_session"]
            new_nfc = {"serial": new_pass["serial"], "method": "nfc",
                       "nfc_payload": generate_nfc_payload(new_pass["serial"], new_pass["totp_secret"])}
            checkout = await client.post("/scanner/checkout", headers=scanner_headers, json=new_nfc)
            assert checkout.status_code == 200 and checkout.json()["duration_minutes"] >= 5
            code = pyotp.TOTP(new_pass["totp_secret"]).now()
            used_qr_keys.append(f"totp_used:{new_pass['serial']}:{code}")
            checkin = await client.post("/scanner/checkin", headers=scanner_headers,
                                        json={"serial": new_pass["serial"], "method": "qr", "totp_code": code})
            assert checkin.status_code == 200, checkin.text
            google = await client.get(download_path, headers={**new_headers, "User-Agent": "Android"})
            assert google.status_code == 200 and google.headers["Cache-Control"] == "no-store"
            assert google.json()["add_to_wallet_url"].endswith(new_pass["serial"])
            downloaded = await client.get(download_path, headers=new_headers)
            assert downloaded.status_code == 200 and downloaded.content == b"synthetic-pkpass"
            assert issued[0]["auth_token"] != apple_token
            new_apple_path = f"/passes/register/new-device/pass.test/{new_pass['serial']}"
            assert (await client.post(new_apple_path, headers=apple_headers, json={"pushToken": "wrong"})).status_code == 401
            new_apple_headers = {"Authorization": f"ApplePass {issued[0]['auth_token']}"}
            assert (await client.post(new_apple_path, headers=new_apple_headers, json={"pushToken": "changed-token"})).status_code == 201
            assert (await client.get("/passes/devices/new-device/registrations/pass.test")).json()["serialNumbers"] == [new_pass["serial"]]
            assert (await client.get(old_list_path)).status_code == 204
            latest_path = f"/passes/latest/pass.test/{new_pass['serial']}"
            # Exercise two distinct updates within a single HTTP-date second.
            async with async_session_factory() as db:
                member = await db.get(Member, member_id)
                member.updated_at = member.updated_at.replace(microsecond=100000)
                await db.commit()
            latest = await client.get(latest_path, headers=new_apple_headers)
            assert latest.status_code == 200 and latest.content == b"synthetic-pkpass"
            assert latest.headers["Cache-Control"] == "no-store"
            async with async_session_factory() as db:
                updated_at = (await db.get(Member, member_id)).updated_at
            assert latest.headers["Last-Modified"] == updated_at.astimezone(UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")
            same_second = await client.get(latest_path, headers={**new_apple_headers,
                "If-Modified-Since": latest.headers["Last-Modified"]})
            assert same_second.status_code == 200 and same_second.content == b"synthetic-pkpass"
            newer = (updated_at + timedelta(seconds=1)).astimezone(UTC).strftime("%a, %d %b %Y %H:%M:%S GMT")
            unchanged = await client.get(latest_path, headers={**new_apple_headers, "If-Modified-Since": newer})
            assert unchanged.status_code == 200 and unchanged.content == b"synthetic-pkpass"
            assert unchanged.headers["Cache-Control"] == "no-store"
            unchanged = await client.get(latest_path, headers={**new_apple_headers,
                "If-None-Match": latest.headers["ETag"], "If-Modified-Since": latest.headers["Last-Modified"]})
            assert unchanged.status_code == 304 and not unchanged.content
            assert unchanged.headers["ETag"] == latest.headers["ETag"]
            async with async_session_factory() as db:
                member = await db.get(Member, member_id)
                member.name_encrypted = await pgp_encrypt(db, "Updated synthetic name")
                member.updated_at = updated_at.replace(microsecond=200000)
                await db.commit()
            updated = await client.get(latest_path, headers={**new_apple_headers,
                "If-None-Match": latest.headers["ETag"], "If-Modified-Since": newer})
            assert updated.status_code == 200
            assert updated.content == b"updated-synthetic-pkpass"
            assert updated.headers["ETag"] != latest.headers["ETag"]
            assert updated.headers["Last-Modified"] == latest.headers["Last-Modified"]
            date_only = await client.get(latest_path, headers={**new_apple_headers,
                "If-Modified-Since": latest.headers["Last-Modified"]})
            assert date_only.status_code == 200
            # A revision that commits with a timestamp before the client's
            # cursor must remain discoverable, and other devices stay excluded.
            async with async_session_factory() as db:
                member = await db.get(Member, member_id)
                member.updated_at = updated_at - timedelta(seconds=1)
                await db.commit()
            listing = await client.get("/passes/devices/new-device/registrations/pass.test",
                params={"passesUpdatedSince": updated_at.isoformat()})
            assert listing.status_code == 200
            assert listing.json()["serialNumbers"] == [new_pass["serial"]]
            assert (await client.get(old_list_path, params={"passesUpdatedSince": updated_at.isoformat()})).status_code == 204
            assert (await client.post(new_apple_path, headers=new_apple_headers, json={"pushToken": "rotated-apple"})).status_code == 200
            assert (await client.delete(new_apple_path, headers=new_apple_headers)).status_code == 200
            assert (await client.get("/passes/devices/new-device/registrations/pass.test")).status_code == 204
            registrations = await asyncio.gather(
                client.post(new_apple_path, headers=new_apple_headers, json={"pushToken": "apple"}),
                client.post(android_path, headers=new_headers, json={"member_id": str(member_id), "push_token": "android"}),
            )
            assert sorted(response.status_code for response in registrations) == [201, 409]
            async with async_session_factory() as db:
                member = await db.get(Member, member_id)
                assert member.device_fingerprint == "new-device"
                assert member.device_push_token in {"apple", "android"}
                assert member.apple_device_id_hash == (hashlib.sha256(b"new-device").hexdigest() if member.device_platform == DevicePlatform.ios else None)
                attendance = await db.get(Session, original_session)
                assert attendance.status.value == "closed" and attendance.duration_minutes >= 5
                assert await db.get(OfflineEventReceipt, (scanner_id, uuid.UUID(old_event["event_id"]))) is not None
                assert await db.get(OfflineEventReceipt, (scanner_id, uuid.UUID(pending_event["event_id"]))) is None
                events = (await db.execute(select(AdminEvent).where(AdminEvent.target_id == member_id))).scalars().all()
                assert sum(event.event_type == "pass_transfer_authorized" for event in events) == 1
    finally:
        app.dependency_overrides.pop(get_current_member, None)
        async with async_session_factory() as db:
            await db.execute(delete(AdminEvent).where(or_(AdminEvent.actor_id.in_([admin_id, member_id]), AdminEvent.target_id == member_id)))
            await db.execute(delete(AdminEvent).where(AdminEvent.detail["scanner_id"].astext == scanner_id))
            await db.execute(delete(HourWarning).where(HourWarning.member_id == member_id))
            await db.execute(delete(Session).where(Session.member_id == member_id))
            await db.execute(delete(OfflineEventReceipt).where(OfflineEventReceipt.scanner_id == scanner_id))
            await db.execute(delete(Member).where(Member.id.in_([admin_id, member_id])))
            await db.execute(delete(Scanner).where(Scanner.id == scanner_id))
            await db.execute(delete(Season).where(Season.id == season_id))
            await db.commit()
        await redis.delete(f"scanner_auth:{hashlib.sha256(scanner_key.encode()).hexdigest()}", *used_qr_keys)
        await redis.aclose()
        await engine.dispose()


@pytest.mark.asyncio
async def test_timeout_skips_session_locked_by_multi_member_offline_batch(monkeypatch):
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"} and url.database == "meridian_test"
    assert urlparse(settings.REDIS_URL).hostname in {"localhost", "127.0.0.1"}
    from app.api.routers import scanner as scanner_router
    from app.main import app
    from app.services.timeout import run_auto_timeout

    member_ids = sorted([uuid.uuid4(), uuid.uuid4()], reverse=True)
    serials = [uuid.uuid4(), uuid.uuid4()]
    session_ids = [uuid.uuid4(), uuid.uuid4()]
    season_id = uuid.uuid4()
    scanner_id, scanner_key = f"test-{uuid.uuid4()}", str(uuid.uuid4())
    secret = pyotp.random_base32()
    now = datetime.now(UTC)
    monkeypatch.setattr(settings, "DEBUG_SKIP_SCAN_VALIDATION", False)
    async with async_session_factory() as db:
        db.add_all([
            Season(id=season_id, name="Timeout batch test", is_active=True,
                   start_date=now.date() - timedelta(days=2), end_date=now.date() + timedelta(days=1)),
            Scanner(id=scanner_id, name="Synthetic scanner",
                    api_key_hashed=bcrypt.hashpw(scanner_key.encode(), bcrypt.gensalt(4)).decode()),
        ])
        for member_id, serial in zip(member_ids, serials, strict=True):
            db.add(Member(id=member_id, member_number=member_id.hex[:12], role=MemberRole.student,
                          password_hashed=bcrypt.hashpw(b"synthetic-test-password", bcrypt.gensalt(4)).decode(),
                          pass_serial=serial, totp_secret_encrypted=await pgp_encrypt(db, secret)))
        await db.flush()
        for member_id, session_id in zip(member_ids, session_ids, strict=True):
            db.add(Session(id=session_id, member_id=member_id, season_id=season_id, scanner_id=scanner_id,
                           check_in_at=now - timedelta(hours=13), check_in_method=CheckInMethod.nfc,
                           status=SessionStatus.open))
        await db.commit()

    first_locked = asyncio.Event()
    release_batch = asyncio.Event()
    apply_event = scanner_router._apply_offline_event

    async def pause_after_first(db, scanner, serial, event):
        await apply_event(db, scanner, serial, event)
        if serial == str(serials[0]):
            await db.flush()
            first_locked.set()
            await release_batch.wait()

    monkeypatch.setattr(scanner_router, "_apply_offline_event", pause_after_first)
    events = [{"event_id": str(uuid.uuid4()), "serial": str(serial), "method": "nfc",
               "action": "checkout", "nfc_payload": generate_nfc_payload(str(serial), secret),
               "timestamp": (now - timedelta(minutes=1)).isoformat()} for serial in serials]
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("192.0.2.54", 12345))
    batch = None
    try:
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
            batch = asyncio.create_task(client.post("/scanner/flush-queue/v2",
                headers={"X-Scanner-Key": scanner_key}, json={"events": events}))
            await asyncio.wait_for(first_locked.wait(), 5)
            async with async_session_factory() as db:
                # The batch holds the first session and both member locks.
                # Timeout must skip the held session and commit the other one
                # without waiting for the batch to release its locks.
                closed = await asyncio.wait_for(run_auto_timeout(db), 5)
                assert closed == [str(session_ids[1])]
                await asyncio.wait_for(db.commit(), 5)
            release_batch.set()
            response = await asyncio.wait_for(batch, 5)
            assert response.status_code == 200, response.text
            assert response.json()["acknowledged_event_ids"] == [events[0]["event_id"]]
            assert len(response.json()["errors"]) == 1
        async with async_session_factory() as db:
            first = await db.get(Session, session_ids[0])
            second = await db.get(Session, session_ids[1])
            assert first.status == SessionStatus.closed
            assert second.status == SessionStatus.flagged
            assert second.flag_reason == "auto_timeout"
            assert first.check_out_method.value == "nfc"
            assert second.check_out_method.value == "auto_timeout"
            assert await db.get(OfflineEventReceipt, (scanner_id, uuid.UUID(events[0]["event_id"]))) is not None
            assert await db.get(OfflineEventReceipt, (scanner_id, uuid.UUID(events[1]["event_id"]))) is None
    finally:
        release_batch.set()
        if batch is not None:
            await asyncio.gather(batch, return_exceptions=True)
        async with async_session_factory() as db:
            await db.execute(delete(Notification).where(Notification.recipient_id.in_(member_ids)))
            await db.execute(delete(AdminEvent).where(or_(AdminEvent.actor_id.in_(member_ids),
                AdminEvent.target_id.in_(member_ids), AdminEvent.detail["scanner_id"].astext == scanner_id)))
            await db.execute(delete(Session).where(Session.id.in_(session_ids)))
            await db.execute(delete(OfflineEventReceipt).where(OfflineEventReceipt.scanner_id == scanner_id))
            await db.execute(delete(Member).where(Member.id.in_(member_ids)))
            await db.execute(delete(Scanner).where(Scanner.id == scanner_id))
            await db.execute(delete(Season).where(Season.id == season_id))
            await db.commit()
        await redis.delete(f"scanner_auth:{hashlib.sha256(scanner_key.encode()).hexdigest()}")
        await redis.aclose()
        await engine.dispose()


@pytest.mark.asyncio
async def test_reciprocal_admin_pass_transfers_serialize():
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"} and url.database == "meridian_test"
    from app.main import app

    admin_ids = [uuid.uuid4(), uuid.uuid4()]
    serials = [uuid.uuid4(), uuid.uuid4()]
    password = "synthetic-transfer-password"
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
    async with async_session_factory() as db:
        for admin_id, serial in zip(admin_ids, serials):
            db.add(Member(
                id=admin_id, member_number=admin_id.hex[:12], role=MemberRole.admin,
                email_hash=hash_email(f"{admin_id}@example.test"), password_hashed=hashed,
                pass_serial=serial, totp_secret_encrypted=await pgp_encrypt(db, pyotp.random_base32()),
            ))
        await db.commit()

    authenticated = asyncio.Queue()
    release = asyncio.Event()

    async def pause_admin(member: Annotated[Member, Depends(get_current_member)]):
        assert member.role == MemberRole.admin
        await authenticated.put(member.id)
        await release.wait()
        return member

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("192.0.2.51", 12345))
    try:
        async with (
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as first,
            httpx.AsyncClient(transport=transport, base_url="https://testserver", headers={"X-Meridian-Auth-Version": "2"}) as second,
        ):
            clients = [first, second]
            headers = []
            for client, admin_id in zip(clients, admin_ids):
                login = await client.post("/auth/login?client=admin", json={
                    "email": f"{admin_id}@example.test", "password": password,
                })
                assert login.status_code == 200, login.text
                headers.append({"Authorization": f"Bearer {login.json()['access_token']}"})

            app.dependency_overrides[require_admin] = pause_admin
            transfers = [asyncio.create_task(client.post(
                f"/members/{admin_ids[1 - index]}/transfer-pass", headers=headers[index],
            )) for index, client in enumerate(clients)]
            try:
                assert {await asyncio.wait_for(authenticated.get(), 10) for _ in transfers} == set(admin_ids)
            finally:
                release.set()
                responses = await asyncio.wait_for(asyncio.gather(*transfers), 10)
                app.dependency_overrides.pop(require_admin, None)
            assert sorted(response.status_code for response in responses) == [204, 401]
            winner = next(index for index, response in enumerate(responses) if response.status_code == 204)
            async with async_session_factory() as db:
                assert (await db.get(Member, admin_ids[winner])).pass_serial == serials[winner]
                assert (await db.get(Member, admin_ids[1 - winner])).pass_serial != serials[1 - winner]
                events = (await db.execute(select(AdminEvent).where(
                    AdminEvent.actor_id.in_(admin_ids), AdminEvent.event_type == "pass_transfer_authorized",
                ))).scalars().all()
                assert len(events) == 1 and events[0].actor_id == admin_ids[winner]
    finally:
        app.dependency_overrides.pop(require_admin, None)
        async with async_session_factory() as db:
            await db.execute(delete(AdminEvent).where(or_(AdminEvent.actor_id.in_(admin_ids), AdminEvent.target_id.in_(admin_ids))))
            await db.execute(delete(Member).where(Member.id.in_(admin_ids)))
            await db.commit()
        await redis.aclose()
        await engine.dispose()


@pytest.mark.asyncio
async def test_pass_transfer_and_reverse_order_offline_batch_serialize(monkeypatch):
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"} and url.database == "meridian_test"
    assert urlparse(settings.REDIS_URL).hostname in {"localhost", "127.0.0.1"}
    from app.api.routers import members as member_router
    from app.api.routers import scanner as scanner_router
    from app.main import app

    admin_id, target_id = sorted([uuid.uuid4(), uuid.uuid4()])
    ids = [admin_id, target_id]
    serials = [uuid.uuid4(), uuid.uuid4()]
    secret = pyotp.random_base32()
    password = "synthetic-transfer-batch-password"
    scanner_id, scanner_key = f"test-{uuid.uuid4()}", str(uuid.uuid4())
    season_id = uuid.uuid4()
    now = datetime.now(UTC)
    monkeypatch.setattr(settings, "DEBUG_SKIP_SCAN_VALIDATION", False)
    async with async_session_factory() as db:
        assert (await db.execute(select(Season.id).where(Season.is_active.is_(True)))).first() is None
        db.add_all([
            Season(id=season_id, name="Transfer batch test", is_active=True,
                   start_date=now.date() - timedelta(days=1), end_date=now.date() + timedelta(days=1)),
            Scanner(id=scanner_id, name="Synthetic scanner",
                    api_key_hashed=bcrypt.hashpw(scanner_key.encode(), bcrypt.gensalt(4)).decode()),
        ])
        for member_id, serial in zip(ids, serials, strict=True):
            db.add(Member(id=member_id, member_number=member_id.hex[:12], role=MemberRole.admin,
                          email_hash=hash_email(f"{member_id}@example.test"),
                          password_hashed=bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode(),
                          pass_serial=serial, totp_secret_encrypted=await pgp_encrypt(db, secret)))
        await db.commit()

    events = [
        {"event_id": str(uuid.uuid4()), "serial": str(serial), "method": "nfc", "action": "checkin",
         "nfc_payload": generate_nfc_payload(str(serial), secret),
         "timestamp": (now - timedelta(minutes=1)).isoformat()}
        for serial in reversed(serials)
    ]
    first_applied = asyncio.Event()
    release = asyncio.Event()
    transfer_pid = asyncio.Queue()
    apply_event = scanner_router._apply_offline_event
    lock_members = member_router._lock_admin_member_mutation

    async def pause_batch(db, scanner, serial, event):
        await apply_event(db, scanner, serial, event)
        if serial == str(serials[1]):
            first_applied.set()
            await release.wait()

    async def observe_transfer(db, request, actor_id, member_id):
        await transfer_pid.put(await db.scalar(text("SELECT pg_backend_pid()")))
        return await lock_members(db, request, actor_id, member_id)

    monkeypatch.setattr(scanner_router, "_apply_offline_event", pause_batch)
    monkeypatch.setattr(member_router, "_lock_admin_member_mutation", observe_transfer)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("192.0.2.52", 12345))
    try:
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver",
                                     headers={"X-Meridian-Auth-Version": "2"}) as client:
            login = await client.post("/auth/login?client=admin", json={
                "email": f"{admin_id}@example.test", "password": password,
            })
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            scanner_headers = {"X-Scanner-Key": scanner_key}
            batch = asyncio.create_task(client.post("/scanner/flush-queue/v2", headers=scanner_headers,
                                                    json={"events": events}))
            transfer = None
            try:
                await asyncio.wait_for(first_applied.wait(), 10)
                transfer = asyncio.create_task(client.post(f"/members/{target_id}/transfer-pass", headers=headers))
                pid = await asyncio.wait_for(transfer_pid.get(), 10)
                # Observe an actual PostgreSQL lock wait before releasing the batch.
                async with async_session_factory() as db:
                    async with asyncio.timeout(5):
                        while not await db.scalar(text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):
                            await asyncio.sleep(0.025)
            finally:
                release.set()
                tasks = [batch] if transfer is None else [batch, transfer]
                results = await asyncio.wait_for(asyncio.gather(*tasks), 10)
            batch_response, transfer_response = results
            assert batch_response.status_code == 200, batch_response.text
            assert batch_response.json()["acknowledged_event_ids"] == [event["event_id"] for event in events]
            assert batch_response.json()["errors"] == []
            assert transfer_response.status_code == 204, transfer_response.text
            repeated = await client.post("/scanner/flush-queue/v2", headers=scanner_headers, json={"events": events})
            assert repeated.json()["acknowledged_event_ids"] == [event["event_id"] for event in events]
            assert repeated.json()["processed"] == 0
        async with async_session_factory() as db:
            assert (await db.get(Member, target_id)).pass_serial != serials[1]
            assert (await db.get(Member, admin_id)).pass_serial == serials[0]
            assert len((await db.scalars(select(Session).where(Session.member_id.in_(ids)))).all()) == 2
    finally:
        async with async_session_factory() as db:
            await db.execute(delete(AdminEvent).where(or_(AdminEvent.actor_id.in_(ids), AdminEvent.target_id.in_(ids),
                                                          AdminEvent.detail["scanner_id"].astext == scanner_id)))
            await db.execute(delete(Session).where(Session.member_id.in_(ids)))
            await db.execute(delete(OfflineEventReceipt).where(OfflineEventReceipt.scanner_id == scanner_id))
            await db.execute(delete(Member).where(Member.id.in_(ids)))
            await db.execute(delete(Scanner).where(Scanner.id == scanner_id))
            await db.execute(delete(Season).where(Season.id == season_id))
            await db.commit()
        await redis.delete(f"scanner_auth:{hashlib.sha256(scanner_key.encode()).hexdigest()}")
        await redis.aclose()
        await engine.dispose()


@pytest.mark.asyncio
async def test_pass_transfer_during_timeout_and_waiting_offline_checkout(monkeypatch):
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"} and url.database == "meridian_test"
    assert urlparse(settings.REDIS_URL).hostname in {"localhost", "127.0.0.1"}
    from app.api.routers import scanner as scanner_router
    from app.main import app
    from app.services import timeout as timeout_service
    from app.services import checkout as checkout_service

    admin_id, member_id, season_id, session_id = (uuid.uuid4() for _ in range(4))
    admin_serial, member_serial = uuid.uuid4(), uuid.uuid4()
    scanner_id, scanner_key = f"test-{uuid.uuid4()}", str(uuid.uuid4())
    secret = pyotp.random_base32()
    password = "synthetic-timeout-transfer-password"
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
    now = datetime.now(UTC)
    monkeypatch.setattr(settings, "DEBUG_SKIP_SCAN_VALIDATION", False)
    monkeypatch.setattr(settings, "GEOFENCE_GRACE_PERIOD_SECONDS", 60)
    async with async_session_factory() as db:
        assert (await db.execute(select(Season.id).where(Season.is_active.is_(True)))).first() is None
        db.add_all([
            Season(id=season_id, name="Timeout transfer test", is_active=True,
                   start_date=now.date() - timedelta(days=1), end_date=now.date() + timedelta(days=1)),
            Scanner(id=scanner_id, name="Synthetic scanner", offline_cache_version=3,
                    api_key_hashed=bcrypt.hashpw(scanner_key.encode(), bcrypt.gensalt(4)).decode()),
            Member(id=admin_id, member_number=admin_id.hex[:12], role=MemberRole.admin,
                   email_hash=hash_email(f"{admin_id}@example.test"), password_hashed=hashed,
                   pass_serial=admin_serial, totp_secret_encrypted=await pgp_encrypt(db, secret)),
            Member(id=member_id, member_number=member_id.hex[:12], role=MemberRole.student,
                   password_hashed=hashed, pass_serial=member_serial,
                   totp_secret_encrypted=await pgp_encrypt(db, secret)),
        ])
        await db.flush()
        db.add(Session(id=session_id, member_id=member_id, season_id=season_id, scanner_id=scanner_id,
                       check_in_at=now - timedelta(hours=1), check_in_method=CheckInMethod.nfc,
                       geofence_exit_at=now - timedelta(minutes=5),
                       geofence_grace_deadline_at=now - timedelta(minutes=4), status=SessionStatus.open))
        await db.commit()

    timeout_locked = asyncio.Event()
    release_timeout = asyncio.Event()
    batch_pid = asyncio.Queue()
    notify_admins = checkout_service.notify_all_admins
    apply_event = scanner_router._apply_offline_event

    async def pause_notifications(db, **kwargs):
        timeout_locked.set()
        await release_timeout.wait()
        return await notify_admins(db, **kwargs)

    async def observe_batch(db, scanner, serial, event):
        await batch_pid.put(await db.scalar(text("SELECT pg_backend_pid()")))
        await apply_event(db, scanner, serial, event)

    async def run_timeout():
        async with async_session_factory() as db:
            closed = await timeout_service.run_auto_timeout(db)
            await db.commit()
            return closed

    monkeypatch.setattr(checkout_service, "notify_all_admins", pause_notifications)
    monkeypatch.setattr(scanner_router, "_apply_offline_event", observe_batch)
    event = {"event_id": str(uuid.uuid4()), "serial": str(member_serial), "method": "nfc",
             "action": "checkout", "nfc_payload": generate_nfc_payload(str(member_serial), secret),
             "timestamp": (now - timedelta(minutes=1)).isoformat()}
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("192.0.2.53", 12345))
    tasks = []
    try:
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver",
                                     headers={"X-Meridian-Auth-Version": "2"}) as client:
            login = await client.post("/auth/login?client=admin", json={
                "email": f"{admin_id}@example.test", "password": password,
            })
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            timeout_task = asyncio.create_task(run_timeout())
            tasks.append(timeout_task)
            await asyncio.wait_for(timeout_locked.wait(), 5)
            batch = asyncio.create_task(client.post("/scanner/flush-queue/v2",
                headers={"X-Scanner-Key": scanner_key}, json={"events": [event]}))
            tasks.append(batch)
            pid = await asyncio.wait_for(batch_pid.get(), 5)
            async with async_session_factory() as db:
                async with asyncio.timeout(5):
                    while not await db.scalar(text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):
                        await asyncio.sleep(0.025)

            # A batch waiting on the session must not block cache invalidation.
            # The timeout can then finish its admin FK inserts after transfer.
            transfer = asyncio.create_task(client.post(f"/members/{admin_id}/transfer-pass", headers=headers))
            tasks.append(transfer)
            response = await asyncio.wait_for(asyncio.shield(transfer), 5)
            assert response.status_code == 204, response.text
            release_timeout.set()
            assert await asyncio.wait_for(timeout_task, 5) == [str(session_id)]
            batch_response = await asyncio.wait_for(batch, 5)
            assert batch_response.status_code == 200, batch_response.text
            assert batch_response.json()["acknowledged_event_ids"] == []
            assert len(batch_response.json()["errors"]) == 1
        async with async_session_factory() as db:
            assert (await db.get(Member, admin_id)).pass_serial != admin_serial
            assert (await db.get(Scanner, scanner_id)).offline_cache_version == 4
            assert (await db.get(Session, session_id)).status == SessionStatus.closed
            assert await db.get(OfflineEventReceipt, (scanner_id, uuid.UUID(event["event_id"]))) is None
            assert await db.scalar(select(Notification.id).where(
                Notification.recipient_id == admin_id, Notification.notification_type == "geofence_checkout",
            )) is not None
    finally:
        release_timeout.set()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        async with async_session_factory() as db:
            await db.execute(delete(Notification).where(Notification.recipient_id.in_([admin_id, member_id])))
            await db.execute(delete(AdminEvent).where(or_(AdminEvent.actor_id.in_([admin_id, member_id]),
                AdminEvent.target_id.in_([admin_id, member_id]), AdminEvent.detail["scanner_id"].astext == scanner_id)))
            await db.execute(delete(Session).where(Session.id == session_id))
            await db.execute(delete(OfflineEventReceipt).where(OfflineEventReceipt.scanner_id == scanner_id))
            await db.execute(delete(Member).where(Member.id.in_([admin_id, member_id])))
            await db.execute(delete(Scanner).where(Scanner.id == scanner_id))
            await db.execute(delete(Season).where(Season.id == season_id))
            await db.commit()
        await redis.delete(f"scanner_auth:{hashlib.sha256(scanner_key.encode()).hexdigest()}")
        await redis.aclose()
        await engine.dispose()
