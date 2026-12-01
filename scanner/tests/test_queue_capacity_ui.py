import pytest
from datetime import datetime, timezone
from PyQt6.QtWidgets import QApplication

from scanner.src import offline
from scanner.src.app import _load_bundled_fonts
from scanner.src.config import ScannerConfig
from scanner.src.main_window import MainWindow


@pytest.fixture(scope="module")
def app():
    application = QApplication.instance() or QApplication([])
    _load_bundled_fonts()
    return application


@pytest.mark.parametrize("action, initially_open", [("checkin", False), ("checkout", True)])
def test_full_queue_keeps_cached_attendance_state(app, tmp_path, monkeypatch, action, initially_open):
    monkeypatch.setattr(offline, "MAX_QUEUE_SIZE", 1)
    monkeypatch.setattr(MainWindow, "_start_threads", lambda self: None)
    monkeypatch.setattr(MainWindow, "_start_timers", lambda self: None)
    config = ScannerConfig(
        scanner_id="SYNTHETIC",
        api_base_url="http://127.0.0.1:18999",
        api_key="synthetic-test-key",
        offline_cache_path=str(tmp_path / "members.cache"),
    )
    window = MainWindow(config)
    try:
        window._cache_loaded = True
        window._offline_members.add("synthetic-member")
        if initially_open:
            window._offline_open_serials.add("synthetic-member")
        window.offline.queue_event({"event": "previous"})

        window._handle_scan_error(
            RuntimeError("synthetic connectivity failure"),
            "synthetic-member", "nfc", None, None, None, action, datetime.now(timezone.utc),
        )

        assert ("synthetic-member" in window._offline_open_serials) is initially_open
        assert window.offline.get_pending_events()[0]["payload"] == {"event": "previous"}
        assert window.offline.queue_count == 1
        assert window._stack.currentIndex() == 2
        assert "Scan not saved" in window._error_msg.text()
        window.resize(1024, 768)
        window.show()
        app.processEvents()
        assert not window.grab().isNull()
    finally:
        window.hide()
        window._scan_pool.shutdown()
        window.api.close()
        window.offline.close()
        window.deleteLater()


@pytest.mark.parametrize("response_kind", ["partial", "missing", "unknown", "all"])
def test_flush_clears_only_explicitly_acknowledged_events(app, tmp_path, monkeypatch, response_kind):
    monkeypatch.setattr(MainWindow, "_start_threads", lambda self: None)
    monkeypatch.setattr(MainWindow, "_start_timers", lambda self: None)
    config = ScannerConfig(
        scanner_id="SYNTHETIC", api_base_url="http://127.0.0.1:18999",
        api_key="synthetic-test-key", offline_cache_path=str(tmp_path / "members.cache"),
    )
    window = MainWindow(config)
    try:
        window._online = True
        window.offline.queue_event({"event": "first"})
        window.offline.queue_event({"event": "second"})
        pending = window.offline.get_pending_events()
        sent_ids = [entry["event_id"] for entry in pending]

        def flush(events):
            assert [event["event_id"] for event in events] == sent_ids
            return {
                "partial": {"acknowledged_event_ids": sent_ids[:1]},
                "missing": {"processed": 1, "skipped": 1},
                "unknown": {"acknowledged_event_ids": [sent_ids[0], "unknown"]},
                "all": {"acknowledged_event_ids": sent_ids},
            }[response_kind]

        monkeypatch.setattr(window.api, "flush_queue", flush)
        monkeypatch.setattr(window, "_refresh_cache", lambda: None)
        window._flush_offline_queue()
        remaining = window.offline.get_pending_events()
        expected = {"partial": pending[1:], "missing": pending, "unknown": pending, "all": []}
        assert remaining == expected[response_kind]
    finally:
        window.hide()
        window._scan_pool.shutdown()
        window.api.close()
        window.offline.close()
        window.deleteLater()
