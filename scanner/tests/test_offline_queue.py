from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import uuid

import pytest

from scanner.src import offline
from scanner.src.exceptions import OfflineQueueFullError


def test_full_queue_preserves_pending_events_across_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(offline, "MAX_QUEUE_SIZE", 2)
    cache_path = str(tmp_path / "members.cache")
    manager = offline.OfflineManager(cache_path, "synthetic-test-key")
    try:
        manager.queue_event({"event": "first"})
        manager.queue_event({"event": "second"})
        with pytest.raises(OfflineQueueFullError, match="Offline queue is full"):
            manager.queue_event({"event": "third"})
        assert manager.queue_count == 2
    finally:
        manager.close()

    manager = offline.OfflineManager(cache_path, "synthetic-test-key")
    try:
        pending = manager.get_pending_events()
        assert [entry["payload"]["event"] for entry in pending] == ["first", "second"]
        manager.mark_synced([pending[0]["id"]])
        manager.queue_event({"event": "third"})
        assert [entry["payload"]["event"] for entry in manager.get_pending_events()] == ["second", "third"]
    finally:
        manager.close()


def test_concurrent_connections_cannot_overfill_queue(tmp_path, monkeypatch):
    monkeypatch.setattr(offline, "MAX_QUEUE_SIZE", 1)
    cache_path = str(tmp_path / "members.cache")
    first = offline.OfflineManager(cache_path, "synthetic-test-key")
    second = offline.OfflineManager(cache_path, "synthetic-test-key")

    def enqueue(manager, event):
        try:
            manager.queue_event({"event": event})
            return True
        except OfflineQueueFullError:
            return False

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(enqueue, first, "first"), executor.submit(enqueue, second, "second")]
            assert sum(future.result() for future in futures) == 1
        assert first.queue_count == 1
    finally:
        first.close()
        second.close()


def test_legacy_queue_migrates_pending_events_to_stable_ids(tmp_path):
    cache_path = tmp_path / "members.cache"
    with sqlite3.connect(tmp_path / "members_queue.db") as db:
        db.execute("CREATE TABLE offline_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                   "payload TEXT NOT NULL, timestamp TEXT NOT NULL, synced INTEGER DEFAULT 0)")
        db.execute("INSERT INTO offline_queue (payload, timestamp) VALUES (?, ?)",
                   (json.dumps({"event": "legacy"}), "2026-01-01T00:00:00+00:00"))
    manager = offline.OfflineManager(str(cache_path), "synthetic-test-key")
    try:
        manager.queue_event({"event": "new"})
        events = manager.get_pending_events()
        assert len({uuid.UUID(event["event_id"]) for event in events}) == 2
        assert [event["payload"]["event"] for event in events] == ["legacy", "new"]
    finally:
        manager.close()
    manager = offline.OfflineManager(str(cache_path), "synthetic-test-key")
    try:
        assert manager.get_pending_events() == events
    finally:
        manager.close()
