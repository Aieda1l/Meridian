"""Persisted geofence deadlines and session-scoped transitions."""

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import bcrypt
import httpx
import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session_factory, engine
from app.core.redis import redis
from app.core.security import hash_email
from app.models import AdminEvent, Member, MemberRole, Season, Session
from app.models.notification import Notification
from app.models.session import CheckInMethod, CheckOutMethod, SessionStatus
from app.services.timeout import run_auto_timeout
from app.services.checkout import close_session, record_geofence_checkout

pytestmark = pytest.mark.skipif(
    os.getenv("MERIDIAN_TEST_INTEGRATION") != "1", reason="requires disposable PostgreSQL and Redis",
)


@pytest.mark.asyncio
async def test_geofence_deadline_lifecycle(monkeypatch):
    url = make_url(settings.DATABASE_URL)
    assert url.host in {"localhost", "127.0.0.1"} and url.database == "meridian_test"
    assert urlparse(settings.REDIS_URL).hostname in {"localhost", "127.0.0.1"}
    from app.main import app

    member_id, admin_id, season_id, session_id = [uuid.uuid4() for _ in range(4)]
    now = datetime.now(UTC)
    password = "synthetic-test-password"
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt(4)).decode()
    legacy_key = f"geofence_grace:{member_id}"
    monkeypatch.setattr(settings, "GEOFENCE_GRACE_PERIOD_SECONDS", 90)
    monkeypatch.setattr(settings, "GEOFENCE_BUFFER_METERS", 0)
    monkeypatch.setattr(settings, "GEOFENCE_POLYGON", json.dumps([
        {"lat": 1, "lng": 1}, {"lat": 1, "lng": 2},
        {"lat": 2, "lng": 2}, {"lat": 2, "lng": 1},
    ]))

    async def read_session():
        async with async_session_factory() as db:
            return await db.get(Session, session_id)

    async def timeout():
        async with async_session_factory() as db:
            result = await run_auto_timeout(db)
            await db.commit()
            return result

    async def fail_commit(_session):
        raise RuntimeError("Synthetic commit failure")

    try:
        async with async_session_factory() as db:
            db.add_all([
                Season(id=season_id, name="Synthetic geofence season", is_active=False,
                       start_date=now.date() - timedelta(days=1), end_date=now.date() + timedelta(days=1)),
                Member(id=member_id, member_number=member_id.hex[:12], role=MemberRole.student,
                       email_hash=hash_email(f"{member_id}@example.test"), password_hashed=hashed),
                Member(id=admin_id, member_number=admin_id.hex[:12], role=MemberRole.admin,
                       email_hash=hash_email(f"{admin_id}@example.test"), password_hashed=hashed),
            ])
            await db.flush()
            db.add(Session(id=session_id, member_id=member_id, season_id=season_id,
                           check_in_at=now - timedelta(hours=1), check_in_method=CheckInMethod.qr,
                           status=SessionStatus.open))
            await db.commit()

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=("192.0.2.79", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver",
                                     headers={"X-Meridian-Auth-Version": "2"}) as client:
            async def login(identity, kind):
                response = await client.post(f"/auth/login?client={kind}", json={
                    "email": f"{identity}@example.test", "password": password,
                    "device_fingerprint": "synthetic-geofence-device",
                })
                assert response.status_code == 200, response.text
                return {"Authorization": f"Bearer {response.json()['access_token']}"}

            headers = await login(member_id, "member")
            admin_headers = await login(admin_id, "admin")
            inside = {"member_id": str(member_id), "session_id": str(session_id),
                      "latitude": 1.5, "longitude": 1.5, "accuracy_meters": 0}
            outside = dict(inside, latitude=3)
            config_path = f"/geofence/config?session_id={session_id}"
            checkout_path = f"/geofence/checkout?session_id={session_id}"

            async def post(action, body):
                return await client.post(f"/geofence/{action}", headers=headers, json=body)

            assert (await client.get(config_path, headers=headers)).json()["grace_deadline_at"] is None
            assert (await client.get(config_path, headers=admin_headers)).status_code == 404
            assert (await post("exit", dict(outside, session_id=str(uuid.uuid4())))).status_code == 404
            assert (await post("exit", dict(outside, member_id=str(admin_id)))).status_code == 403
            assert (await post("exit", inside)).status_code == 422
            assert (await post("return", {"member_id": str(member_id)})).status_code == 422

            # A stale legacy Redis key cannot suppress a new exit.
            await redis.set(legacy_key, str(uuid.uuid4()), ex=600)
            with monkeypatch.context() as patch:
                patch.setattr(AsyncSession, "commit", fail_commit)
                assert (await post("exit", outside)).status_code == 500
            assert (await read_session()).geofence_grace_deadline_at is None
            async with async_session_factory() as db:
                assert await db.scalar(select(func.count()).select_from(AdminEvent).where(
                    AdminEvent.actor_id == member_id, AdminEvent.event_type == "geofence_exit")) == 0

            first, duplicate = await asyncio.gather(post("exit", outside), post("exit", outside))
            assert first.status_code == duplicate.status_code == 200
            first_deadline = first.json()["grace_deadline_at"]
            assert duplicate.json()["grace_deadline_at"] == first_deadline
            assert {first.json()["status"], duplicate.json()["status"]} == {
                "grace_period_started", "grace_period_active",
            }
            await redis.delete(legacy_key)
            assert str(session_id) not in await timeout()
            assert (await read_session()).status == SessionStatus.open
            assert (await client.post(checkout_path, headers=headers)).status_code == 409
            monkeypatch.setattr(settings, "GEOFENCE_GRACE_PERIOD_SECONDS", 120)
            recovered = await client.get(config_path, headers=headers)
            assert recovered.json()["grace_deadline_at"] == first_deadline
            assert (await post("exit", outside)).json()["grace_deadline_at"] == first_deadline
            assert (await post("return", outside)).status_code == 422
            with monkeypatch.context() as patch:
                patch.setattr(AsyncSession, "commit", fail_commit)
                assert (await post("return", inside)).status_code == 500
            assert (await read_session()).geofence_grace_deadline_at is not None
            assert (await post("return", inside)).json()["grace_deadline_at"] is None
            assert (await post("return", inside)).status_code == 200
            assert (await read_session()).geofence_exit_at is None

            # Legacy clients retain the old request shape during a coordinated upgrade.
            second = await post("exit", {k: v for k, v in outside.items() if k != "session_id"})
            assert second.status_code == 200
            assert second.json()["grace_deadline_at"] != first_deadline
            active = await read_session()
            assert active.geofence_grace_deadline_at - active.geofence_exit_at == timedelta(seconds=120)

            # Advance the stored deadline without waiting for a wall-clock timer.
            deadline = now - timedelta(minutes=1)
            async with async_session_factory() as db:
                session = await db.get(Session, session_id)
                session.geofence_exit_at = deadline - timedelta(seconds=120)
                session.geofence_grace_deadline_at = deadline
                await db.commit()
            assert (await post("return", inside)).status_code == 410
            with monkeypatch.context() as patch:
                patch.setattr(AsyncSession, "commit", fail_commit)
                assert (await client.post(checkout_path, headers=headers)).status_code == 500
            assert (await read_session()).status == SessionStatus.open

            direct, background = await asyncio.gather(client.post(checkout_path, headers=headers), timeout())
            assert direct.status_code in {200, 404}, direct.text
            assert (direct.status_code == 200) != (str(session_id) in background)
            closed = await read_session()
            assert closed.status == SessionStatus.closed
            assert closed.check_out_method == CheckOutMethod.geofence
            assert closed.check_out_at == deadline
            async with async_session_factory() as db:
                assert await db.scalar(select(func.count()).select_from(AdminEvent).where(
                    AdminEvent.actor_id == member_id, AdminEvent.event_type == "geofence_checkout")) == 1
                assert await db.scalar(select(func.count()).select_from(Notification).where(
                    Notification.recipient_id == member_id, Notification.notification_type == "geofence_checkout")) == 1
                assert await db.scalar(select(func.count()).select_from(Notification).where(
                    Notification.recipient_id == admin_id, Notification.notification_type == "geofence_exit")) == 2

            # Reopening a session must not revive a historical grace deadline.
            reopened = await client.patch(f"/admin/sessions/{session_id}", headers=admin_headers,
                                          json={"status": "open"})
            assert reopened.status_code == 200, reopened.text
            assert (await read_session()).geofence_grace_deadline_at is None
            assert (await read_session()).geofence_exit_at is None
            assert await timeout() == []

            # Observations from separate documents use acquisition order, even
            # when an older exit reaches the server after a newer return.
            observed = datetime.now(UTC)
            def at(body, offset):
                return dict(body, observed_at=(observed + timedelta(milliseconds=offset)).isoformat())

            assert (await post("return", at(inside, 200))).status_code == 200
            delayed = await post("exit", at(outside, 100))
            assert delayed.json()["status"] == "stale_observation"
            assert delayed.json()["grace_deadline_at"] is None
            new_exit = await post("exit", at(outside, 300))
            assert new_exit.json()["status"] == "grace_period_started"
            stale_return = (await post("return", at(inside, 200))).json()
            assert stale_return["status"] == "stale_observation"
            assert stale_return["grace_deadline_at"] == new_exit.json()["grace_deadline_at"]
            assert datetime.fromisoformat(stale_return["last_observed_at"]) == observed + timedelta(milliseconds=300)
            assert datetime.fromisoformat(stale_return["server_time"]).utcoffset() == timedelta(0)
            assert (await post("return", at(inside, 400))).json()["grace_deadline_at"] is None
            assert (await post("exit", at(outside, -60_000))).status_code == 422
            assert (await post("exit", at(outside, 60_000))).status_code == 422
            assert (await post("exit", at(outside, 500))).status_code == 200

            # Coordinated clients compare the exact server revision. Different
            # configuration response latency can reverse their estimated times.
            config = (await client.get(config_path, headers=headers)).json()
            revision = config["last_observed_at"]
            invalid = await post("return", dict(at(inside, 60_000), expected_last_observed_at=revision))
            assert invalid.status_code == 200, invalid.text
            assert invalid.json()["status"] == "invalid_observation_clock"
            assert invalid.json()["last_observed_at"] == revision
            assert invalid.json()["grace_deadline_at"] == config["grace_deadline_at"]
            for action, point in [("exit", inside), ("return", outside)]:
                mismatched = await post(action, dict(at(point, 600), expected_last_observed_at=revision))
                assert mismatched.status_code == 200, mismatched.text
                assert mismatched.json()["status"] == "location_classification_conflict"
                assert mismatched.json()["last_observed_at"] == revision
                assert mismatched.json()["grace_deadline_at"] == config["grace_deadline_at"]
            accepted = await post("return", dict(at(inside, 600), expected_last_observed_at=revision))
            assert accepted.status_code == 200, accepted.text
            returned = accepted.json()
            assert returned["status"] == "return_confirmed"
            assert returned["last_observed_at"] != revision
            assert returned["grace_deadline_at"] is None
            delayed_exit = await post("exit", dict(at(outside, 3000), expected_last_observed_at=revision))
            assert delayed_exit.status_code == 200, delayed_exit.text
            assert delayed_exit.json()["status"] == "observation_conflict"
            assert delayed_exit.json()["grace_deadline_at"] is None
            assert delayed_exit.json()["last_observed_at"] == returned["last_observed_at"]
            assert (await read_session()).geofence_grace_deadline_at is None

            # Both concurrent reports start from the same revision. Exactly
            # one may advance it even when the estimated times disagree.
            expected = returned["last_observed_at"]
            concurrent = await asyncio.gather(
                post("exit", dict(at(outside, 3000), expected_last_observed_at=expected)),
                post("return", dict(at(inside, 1000), expected_last_observed_at=expected)),
            )
            assert all(response.status_code == 200 for response in concurrent)
            responses = [response.json() for response in concurrent]
            assert sum(response["status"] == "observation_conflict" for response in responses) == 1
            assert responses[0]["last_observed_at"] == responses[1]["last_observed_at"]
            assert responses[0]["grace_deadline_at"] == responses[1]["grace_deadline_at"]
            current_revision = responses[0]["last_observed_at"]
            new_exit = await post("exit", dict(outside, observed_at=datetime.now(UTC).isoformat(),
                                               expected_last_observed_at=current_revision))
            assert new_exit.status_code == 200, new_exit.text
            assert new_exit.json()["grace_deadline_at"] is not None
            duplicate = await post("exit", dict(outside, observed_at=datetime.now(UTC).isoformat(),
                                                expected_last_observed_at=current_revision))
            assert duplicate.json()["status"] == "observation_conflict"
            assert duplicate.json()["grace_deadline_at"] == new_exit.json()["grace_deadline_at"]

            # Hold the attendance row during a checkout; bulk admin operations
            # must report contention atomically and force-checkout must recheck.
            async with async_session_factory() as db:
                season = await db.get(Season, season_id)
                season.is_active = True
                await db.commit()
            async with async_session_factory() as db:
                session = (await db.execute(select(Session).where(Session.id == session_id).with_for_update())).scalar_one()
                blocker_pid = await db.scalar(text("SELECT pg_backend_pid()"))
                bulk = await asyncio.wait_for(client.post("/admin/checkout-all", headers=admin_headers), 5)
                assert bulk.status_code == 409, bulk.text
                rollover = await asyncio.wait_for(client.post("/admin/seasons", headers=admin_headers, json={
                    "name": "Synthetic blocked rollover", "start_date": now.date().isoformat(),
                    "end_date": (now.date() + timedelta(days=1)).isoformat(),
                }), 5)
                assert rollover.status_code == 409, rollover.text
                force = asyncio.create_task(client.patch(f"/admin/sessions/{session_id}/force-checkout", headers=admin_headers))
                try:
                    async with async_session_factory() as observer:
                        async with asyncio.timeout(5):
                            while not await observer.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid)))"), {"pid": blocker_pid}):
                                if force.done():
                                    response = force.result()
                                    pytest.fail(f"Force checkout completed before releasing the row lock: {response.status_code} {response.text}")
                                await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
                                await asyncio.sleep(0.025)
                    session.geofence_exit_at = deadline - timedelta(seconds=120)
                    session.geofence_grace_deadline_at = deadline
                    close_session(session, CheckOutMethod.geofence, deadline)
                    await record_geofence_checkout(db, session, source="test_concurrent_checkout")
                    await db.commit()
                    assert (await asyncio.wait_for(force, 5)).status_code == 409
                finally:
                    await db.rollback()
                    if not force.done():
                        await asyncio.gather(force, return_exceptions=True)
            assert (await read_session()).check_out_at == deadline
            async with async_session_factory() as db:
                assert (await db.get(Season, season_id)).is_active
    finally:
        async with async_session_factory() as db:
            await db.execute(delete(Notification).where(Notification.recipient_id.in_([member_id, admin_id])))
            await db.execute(delete(AdminEvent).where(AdminEvent.actor_id.in_([member_id, admin_id])))
            await db.execute(delete(Session).where(Session.id == session_id))
            await db.execute(delete(Member).where(Member.id.in_([member_id, admin_id])))
            await db.execute(delete(Season).where(Season.id == season_id))
            await db.commit()
        await redis.delete(legacy_key)
        await redis.aclose()
        await engine.dispose()
