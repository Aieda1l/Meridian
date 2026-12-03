from datetime import UTC, datetime
from threading import Event
from time import monotonic

import httpx
import pytest
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox

from scanner.src import offline
from scanner.src import main_window
from scanner.src.app import _load_bundled_fonts
from scanner.src.config import ScannerConfig
from scanner.src.exceptions import ApiError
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
            httpx.ConnectError("synthetic connectivity failure"),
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
        return "error", httpx.ConnectError("synthetic connection failure"), "auto"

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
        assert window.offline.queue_count == 1
        assert window._scan_idle_timer.isActive()
        assert "Checkin queued" in window._error_msg.text()
        QTest.qWait(100)
        assert not second_started.is_set()
        window._online = True
        while (window._scan_active or window._pending_scans) and monotonic() < deadline:
            QTest.qWait(20)
        assert not window._scan_active and not second_started.is_set()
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


@pytest.mark.parametrize("error, requires_review", [
    (ApiError(401, "unauthorized"), False),
    (ApiError(503, "unavailable"), True),
    (httpx.ReadTimeout("response lost"), True),
    (ValueError("invalid response"), True),
])
def test_failed_live_scan_is_not_replayed(app, tmp_path, monkeypatch, error, requires_review):
    monkeypatch.setattr(MainWindow, "_start_threads", lambda self: None)
    monkeypatch.setattr(MainWindow, "_start_timers", lambda self: None)
    config = ScannerConfig(
        scanner_id="SYNTHETIC", api_base_url="http://127.0.0.1:18999",
        api_key="synthetic-test-key", offline_cache_path=str(tmp_path / "members.cache"),
    )
    window = MainWindow(config)
    serial, member_id = "synthetic-pass", "synthetic-member"
    try:
        window._cache_loaded = True
        window._offline_members.add(serial)
        window._member_ids[serial] = member_id
        window._online = False
        window.offline.record_live_attempt(serial, member_id, datetime.now(UTC).isoformat(), "nfc")
        window._handle_scan_error(error, serial, "nfc", None, None, None, "auto", datetime.now(UTC))
        assert window.offline.queue_count == 0
        assert serial not in window._offline_open_serials
        assert window.offline.review_count == int(requires_review)
        assert window.offline.has_live_attempt("replacement-pass", member_id) is requires_review
        if requires_review:
            monkeypatch.setattr(window, "_scan_worker", lambda *args: pytest.fail("uncertain scan retried"))
            window._do_scan(serial, "nfc", None, None, None)
            assert not window._scan_active
            assert "Previous scan outcome unknown" in window._error_msg.text()
    finally:
        window._scan_idle_timer.stop()
        window.hide()
        window._scan_pool.shutdown()
        window.api.close()
        window.offline.close()
        window.deleteLater()


def test_capture_backlog_is_bounded(app, tmp_path, monkeypatch):
    monkeypatch.setattr(MainWindow, "_start_threads", lambda self: None)
    monkeypatch.setattr(MainWindow, "_start_timers", lambda self: None)
    monkeypatch.setattr(main_window, "MAX_PENDING_SCANS", 1)
    window = MainWindow(ScannerConfig(offline_cache_path=str(tmp_path / "members.cache")))
    try:
        messages = []
        monkeypatch.setattr(window._event_log, "add_event", lambda text, success: messages.append((text, success)))
        window._scan_active = True
        window._do_scan("first", "nfc", None, None, None)
        window._do_scan("second", "qr", None, "000000", None)
        assert len(window._pending_scans) == 1
        assert window._pending_scans[0][0] == "first"
        assert messages == [("Scanner busy; wait and scan again", False)]
    finally:
        window.hide()
        window._scan_pool.shutdown()
        window.api.close()
        window.offline.close()
        window.deleteLater()


def test_invalid_cache_snapshot_disables_offline_mode_at_startup(app, tmp_path, monkeypatch):
    monkeypatch.setattr(MainWindow, "_start_threads", lambda self: None)
    monkeypatch.setattr(MainWindow, "_start_timers", lambda self: None)
    config = ScannerConfig(api_key="synthetic-test-key", offline_cache_path=str(tmp_path / "members.cache"))
    manager = offline.OfflineManager(config.offline_cache_path, config.api_key)
    manager.save_cache({"cache_version": 2, "members": [None]})
    manager.close()
    window = MainWindow(config)
    try:
        assert not window._cache_loaded
        assert window._cache_version == 0
        assert not window._offline_members
        assert not window._member_ids
    finally:
        window.hide()
        window._scan_pool.shutdown()
        window.api.close()
        window.offline.close()
        window.deleteLater()


@pytest.mark.parametrize("outcome", ["cancel", "mentor", "cache_failure", "admin"])
def test_manual_review_requires_confirmation_current_admin_and_cache(app, tmp_path, monkeypatch, outcome):
    monkeypatch.setattr(MainWindow, "_start_threads", lambda self: None)
    monkeypatch.setattr(MainWindow, "_start_timers", lambda self: None)
    window = MainWindow(ScannerConfig(offline_cache_path=str(tmp_path / "members.cache")))
    try:
        window.offline.record_live_attempt("synthetic-pass", "synthetic-member", datetime.now(UTC).isoformat(), "nfc")
        monkeypatch.setattr(main_window.QInputDialog, "getItem", lambda *args: (args[3][0], True))
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel if outcome == "cancel" else QMessageBox.StandardButton.Yes)
        monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)

        class Login:
            authenticated = True
            identity = {"role": "mentor" if outcome == "mentor" else "admin", "id": "synthetic-admin"}

            def __init__(self, *args):
                assert outcome != "cancel"

            def exec(self):
                return True

        monkeypatch.setattr(main_window, "AdminLoginDialog", Login)

        def refresh():
            assert outcome in ("cache_failure", "admin")
            return outcome == "admin"

        monkeypatch.setattr(window, "_refresh_cache", refresh)
        window._review_live_scan()
        assert window.offline.review_count == (0 if outcome == "admin" else 1)
        reviews = window.offline._conn.execute("SELECT serial, reviewed_by FROM live_scan_reviews").fetchall()
        assert reviews == ([('synthetic-pass', 'synthetic-admin')] if outcome == "admin" else [])
    finally:
        window.hide()
        window._scan_pool.shutdown()
        window.api.close()
        window.offline.close()
        window.deleteLater()
