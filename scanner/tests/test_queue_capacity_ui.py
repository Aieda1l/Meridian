from datetime import UTC, datetime
from threading import Event
from time import monotonic

import pytest
from PyQt6.QtTest import QTest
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
            "synthetic-member", "nfc", None, None, None, action, datetime.now(UTC),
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


def test_offline_scans_apply_in_capture_order(app, tmp_path, monkeypatch):
    monkeypatch.setattr(MainWindow, "_start_threads", lambda self: None)
    monkeypatch.setattr(MainWindow, "_start_timers", lambda self: None)
    window = MainWindow(ScannerConfig(
        scanner_id="SYNTHETIC", api_base_url="http://127.0.0.1:18999",
        api_key="synthetic-test-key", offline_cache_path=str(tmp_path / "members.cache"),
    ))
    first_started = Event()
    release_first = Event()
    second_started = Event()
    serial = "synthetic-member"

    def scan_worker(_serial, _method, nfc_payload, _totp_code, _selfie):
        if nfc_payload == "first":
            first_started.set()
            assert release_first.wait(5)
        else:
            second_started.set()
        return "error", RuntimeError("synthetic connection failure"), "auto"

    monkeypatch.setattr(window, "_scan_worker", scan_worker)
    try:
        window._cache_loaded = True
        window._offline_members.add(serial)
        window._do_scan(serial, "nfc", "first", None, None)
        assert first_started.wait(2)
        window._do_scan(serial, "nfc", "second", None, None)
        QTest.qWait(100)
        assert not second_started.is_set()
        monkeypatch.setattr(window, "_open_settings_dialog", lambda: pytest.fail("Settings opened during active scan"))
        window._open_settings()
        assert not window.close()
        release_first.set()
        deadline = monotonic() + 5
        while window._scan_active and monotonic() < deadline:
            QTest.qWait(20)
        assert not window._scan_active and second_started.is_set()
        payloads = [entry["payload"] for entry in window.offline.get_pending_events()]
        assert [entry["nfc_payload"] for entry in payloads] == ["first", "second"]
        assert [entry["action"] for entry in payloads] == ["checkin", "checkout"]
        assert payloads[0]["timestamp"] <= payloads[1]["timestamp"]
        assert serial not in window._offline_open_serials
    finally:
        release_first.set()
        window._scan_idle_timer.stop()
        window.hide()
        window._scan_pool.shutdown()
        window.api.close()
        window.offline.close()
        window.deleteLater()
