from concurrent.futures import ThreadPoolExecutor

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
