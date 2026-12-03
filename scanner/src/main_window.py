"""Main scanner window — neumorphic kiosk UI with NFC + QR scanning.

Three zones:
  1. Top bar  (64 px)  — title, status pills, settings button
  2. Main card (flex)   — stacked idle / success / error states
  3. Bottom tray (240px)— webcam preview + event log
"""

from __future__ import annotations

import concurrent.futures
import sqlite3
from collections import deque
from datetime import UTC, datetime
from functools import partial
from urllib.parse import parse_qs, urlparse

import httpx
from PyQt6.QtCore import (
    QEasingCurve,
    QPropertyAnimation,
    QRectF,
    QSequentialAnimationGroup,
    QSize,
    Qt,
    QTimer,
)
from PyQt6.QtGui import (
    QColor,
    QFont,
    QImage,
    QPainter,
    QPaintEvent,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMessageBox,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from . import styles
from .api_client import ApiClient
from .config import ScannerConfig
from .exceptions import ApiError, OfflineQueueFullError
from .nfc_reader import NfcReaderThread
from .offline import OfflineManager, canonical_serial
from .qr_reader import QrReaderThread
from .settings_dialog import AdminLoginDialog, SettingsDialog
from .shadows import (
    NEO_BASE,
    NEO_DISTANCE,
    NEO_RADIUS,
    NEO_RADIUS_LG,
    NEO_RADIUS_SM,
    NEO_RADIUS_XL,
    paint_neo_inset,
    paint_neo_raised,
)
from .simulator_dialog import SimulatorDialog
from .widgets import EventLogWidget, NeoButton, NeoCard, StatusPill

# ───────────────────────────────────────────────────────────────────────
# Timing constants
# ───────────────────────────────────────────────────────────────────────

SUCCESS_DISPLAY_MS = 2500          # How long to show the success/error card
HEARTBEAT_INTERVAL_MS = 30_000     # API heartbeat interval
QUEUE_FLUSH_INTERVAL_MS = 60_000   # Offline queue flush interval
INITIAL_HEARTBEAT_DELAY_MS = 1000  # Delay before first heartbeat
THREAD_STOP_TIMEOUT_MS = 5000      # Max wait for threads to stop
MAX_PENDING_SCANS = 8              # Bound captures waiting for the scan worker


# ───────────────────────────────────────────────────────────────────────
# Painted top bar
# ───────────────────────────────────────────────────────────────────────

class _TopBar(QWidget):
    """Top bar with a subtle bottom shadow edge, painted neumorphically."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(64)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0, 0, self.width(), self.height() + 12)
        paint_neo_raised(p, rect, radius=0, distance=4, blur=8)
        p.end()


# ───────────────────────────────────────────────────────────────────────
# Painted webcam frame (inset)
# ───────────────────────────────────────────────────────────────────────

class _WebcamFrame(QWidget):
    """Inset neumorphic frame that displays the webcam feed."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pixmap: QPixmap | None = None
        self.setFixedSize(300, 200)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def set_pixmap(self, pm: QPixmap) -> None:
        self._pixmap = pm
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        margin = 6
        rect = QRectF(margin, margin, self.width() - 2 * margin, self.height() - 2 * margin)
        paint_neo_inset(p, rect, radius=NEO_RADIUS_SM, distance=4)

        if self._pixmap and not self._pixmap.isNull():
            inner = rect.adjusted(5, 5, -5, -5)
            scaled = self._pixmap.scaled(
                int(inner.width()), int(inner.height()),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
            x = inner.left() + (inner.width() - scaled.width()) / 2
            y = inner.top() + (inner.height() - scaled.height()) / 2
            p.drawPixmap(int(x), int(y), scaled)
        else:
            p.setPen(QColor(styles.TEXT_MUTED))
            font = QFont("Nunito Sans", 10)
            font.setWeight(QFont.Weight.Light)
            p.setFont(font)
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, "No webcam feed")

        p.end()


# ───────────────────────────────────────────────────────────────────────
# Bottom tray
# ───────────────────────────────────────────────────────────────────────

class _BottomTray(QWidget):
    """Bottom tray with a subtle top shadow edge."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(240)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0, -12, self.width(), self.height() + 12)
        paint_neo_raised(p, rect, radius=0, distance=4, blur=8)
        p.end()


# ───────────────────────────────────────────────────────────────────────
# Main Window
# ───────────────────────────────────────────────────────────────────────

class MainWindow(QWidget):
    """Frameless neumorphic scanner kiosk window."""

    def __init__(self, config: ScannerConfig) -> None:
        super().__init__()
        self.config = config
        self.api = ApiClient(config)
        self.offline = OfflineManager(config.offline_cache_path, config.api_key or "dev")
        self._online = False
        self._cache_version = 0
        self._cache_loaded = False
        self._offline_members: set[str] = set()
        self._member_ids: dict[str, str] = {}
        self._offline_open_serials: set[str] = set()
        cache_failed = not self._restore_offline_cache()
        self._scan_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        self._pending_scans = deque()
        self._scan_active = False
        self._settings_open = False
        self._scan_idle_timer = QTimer(self)
        self._scan_idle_timer.setSingleShot(True)
        self._scan_idle_timer.timeout.connect(self._return_to_idle)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            #| Qt.WindowType.WindowStaysOnTopHint
        )
        self.setStyleSheet(styles.GLOBAL_STYLE)

        self._build_ui()
        self._update_queue_pill()
        if cache_failed:
            self._event_log.add_event("Offline cache unavailable; waiting for server refresh", success=False)
        self._start_threads()
        self._start_timers()

    # ================================================================= UI

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        root.addWidget(self._build_top_bar())
        root.addWidget(self._build_main_area(), stretch=1)
        root.addWidget(self._build_bottom_tray())

    # -- Top bar --------------------------------------------------------

    def _build_top_bar(self) -> QWidget:
        bar = _TopBar()
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(24, 0, 24, 0)
        lay.setSpacing(12)

        # Title
        title = QLabel(f"Meridian  \u2022  {self.config.scanner_id}")
        title.setStyleSheet(styles.FONT_TITLE)
        lay.addWidget(title)

        lay.addStretch()

        # Status pills
        self.pill_api = StatusPill("API")
        self.pill_nfc = StatusPill("NFC")
        self.pill_queue = StatusPill("Queue: 0")
        self.pill_queue.setMinimumWidth(135)
        self.pill_review = StatusPill("Review: 0")
        self.pill_review.setMinimumWidth(135)
        for pill in (self.pill_api, self.pill_nfc, self.pill_queue, self.pill_review):
            lay.addWidget(pill)

        lay.addSpacing(8)

        # Simulator button (debug mode only)
        if self.config.debug:
            sim_btn = NeoButton(text="SIM")
            sim_btn.setFixedSize(64, 48)
            sim_btn.clicked.connect(self._open_simulator)
            lay.addWidget(sim_btn)

        # Settings button
        settings_btn = NeoButton(icon_text="\u2699\uFE0F")
        settings_btn.setAccessibleName("Scanner settings")
        settings_btn.setFixedSize(48, 48)
        settings_btn.clicked.connect(self._open_settings)
        lay.addWidget(settings_btn)

        return bar

    # -- Main area (stacked card) ----------------------------------------

    def _build_main_area(self) -> QWidget:
        container = QWidget()
        container.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        lay = QVBoxLayout(container)
        lay.setContentsMargins(40, 20, 40, 20)

        self._stack = QStackedWidget()
        self._stack.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        lay.addWidget(self._stack)

        # -- Page 0: idle -----------------------------------------------
        idle_card = NeoCard()
        idle_inner = QVBoxLayout(idle_card)
        idle_inner.setContentsMargins(40, 40, 40, 40)
        idle_inner.setAlignment(Qt.AlignmentFlag.AlignCenter)

        # NFC icon (large)
        nfc_icon = QLabel("\U0001F4F3")
        nfc_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        nfc_icon.setStyleSheet("font-size: 56px; background: transparent;")
        idle_inner.addWidget(nfc_icon)

        idle_inner.addSpacing(12)

        self._idle_label = QLabel("Ready to Scan")
        self._idle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._idle_label.setStyleSheet(styles.FONT_HEADING)
        idle_inner.addWidget(self._idle_label)

        self._idle_sub = QLabel("Tap your NFC pass or show a QR code")
        self._idle_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._idle_sub.setStyleSheet(styles.FONT_SUBHEAD)
        idle_inner.addWidget(self._idle_sub)

        # Breathing shadow animation — matches CSS neo-breathe:
        #   0%,100% { box-shadow: 6px 6px 12px }  (shadow_spread = 6)
        #   50%     { box-shadow: 8px 8px 16px }  (shadow_spread = 10)
        # Uses sequential group (forward + reverse) for smooth ping-pong.
        self._idle_card = idle_card

        fwd = QPropertyAnimation(idle_card, b"shadow_spread", idle_card)
        fwd.setDuration(1500)                         # half of 3s cycle
        fwd.setStartValue(6.0)
        fwd.setEndValue(10.0)
        fwd.setEasingCurve(QEasingCurve.Type.InOutSine)

        rev = QPropertyAnimation(idle_card, b"shadow_spread", idle_card)
        rev.setDuration(1500)
        rev.setStartValue(10.0)
        rev.setEndValue(6.0)
        rev.setEasingCurve(QEasingCurve.Type.InOutSine)

        self._breath_group = QSequentialAnimationGroup(idle_card)
        self._breath_group.addAnimation(fwd)
        self._breath_group.addAnimation(rev)
        self._breath_group.setLoopCount(-1)            # infinite
        self._breath_group.start()

        self._stack.addWidget(idle_card)

        # -- Page 1: success --------------------------------------------
        success_card = NeoCard()
        success_inner = QVBoxLayout(success_card)
        success_inner.setContentsMargins(40, 40, 40, 40)
        success_inner.setAlignment(Qt.AlignmentFlag.AlignCenter)

        success_icon = QLabel("\u2705")
        success_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        success_icon.setStyleSheet("font-size: 52px; background: transparent;")
        success_inner.addWidget(success_icon)

        success_inner.addSpacing(8)

        self._success_name = QLabel("")
        self._success_name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._success_name.setStyleSheet(f"{styles.FONT_LARGE} color: {styles.ACCENT_GREEN};")
        success_inner.addWidget(self._success_name)

        self._success_detail = QLabel("")
        self._success_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._success_detail.setStyleSheet(styles.FONT_SUBHEAD)
        success_inner.addWidget(self._success_detail)

        self._stack.addWidget(success_card)

        # -- Page 2: error ----------------------------------------------
        error_card = NeoCard()
        error_inner = QVBoxLayout(error_card)
        error_inner.setContentsMargins(40, 40, 40, 40)
        error_inner.setAlignment(Qt.AlignmentFlag.AlignCenter)

        error_icon = QLabel("\u274C")
        error_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        error_icon.setStyleSheet("font-size: 52px; background: transparent;")
        error_inner.addWidget(error_icon)

        error_inner.addSpacing(8)

        self._error_msg = QLabel("")
        self._error_msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._error_msg.setWordWrap(True)
        self._error_msg.setStyleSheet(f"font-size: 20px; font-weight: 600; color: {styles.ACCENT_RED}; background: transparent; font-family: 'Nunito Sans', 'Segoe UI', sans-serif;")
        error_inner.addWidget(self._error_msg)

        self._stack.addWidget(error_card)

        return container

    # -- Bottom tray ----------------------------------------------------

    def _build_bottom_tray(self) -> QWidget:
        tray = _BottomTray()
        lay = QHBoxLayout(tray)
        lay.setContentsMargins(24, 16, 24, 16)
        lay.setSpacing(16)

        # Webcam preview (inset frame)
        self._webcam_frame = _WebcamFrame()
        lay.addWidget(self._webcam_frame)

        # Event log
        self._event_log = EventLogWidget()
        lay.addWidget(self._event_log, stretch=1)

        return tray

    # ================================================================= Offline cache

    def _restore_offline_cache(self) -> bool:
        try:
            self._load_offline_cache()
        except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError, KeyError):
            self._cache_loaded = False
            self._cache_version = 0
            self._offline_members = set()
            self._member_ids = {}
            self._offline_open_serials = set()
            return False
        return self._cache_loaded

    def _load_offline_cache(self, data: dict | None = None) -> None:
        """Load cached member state used when the backend is unreachable."""
        cache_data = data if data is not None else self.offline.load_cache()
        if not cache_data:
            self._cache_loaded = False
            self._cache_version = 0
            self._offline_members = set()
            self._member_ids = {}
            self._offline_open_serials = set()
            return

        self._cache_loaded = False
        cache_version = int(cache_data["cache_version"])
        members = cache_data["members"]
        if not isinstance(members, list) or not all(isinstance(member, dict) for member in members):
            raise ValueError("Invalid member cache snapshot")
        member_ids = {
            canonical_serial(str(member["pass_serial"])): str(member["id"])
            for member in members if member.get("pass_serial") and member.get("id")
        }
        self.offline.bind_cached_members(member_ids)
        offline_members = {
            canonical_serial(str(member["pass_serial"]))
            for member in members
            if member.get("pass_serial")
        }
        offline_open_serials = {
            canonical_serial(str(member["pass_serial"]))
            for member in members
            if member.get("pass_serial") and member.get("has_open_session")
        }

        # Reapply any unsynced local events so restart-while-offline preserves
        # the scanner's latest view of each member's session state.
        for pending in self.offline.get_pending_events():
            payload = pending.get("payload", {})
            serial = canonical_serial(str(payload.get("serial", "")))
            if serial not in offline_members:
                continue
            if payload.get("action") == "checkin":
                offline_open_serials.add(serial)
            elif payload.get("action") == "checkout":
                offline_open_serials.discard(serial)
        self._member_ids = member_ids
        self._offline_members = offline_members
        self._offline_open_serials = offline_open_serials
        self._cache_version = cache_version
        self._cache_loaded = True

    # ================================================================= Threads

    def _start_threads(self) -> None:
        self._nfc_thread = NfcReaderThread()
        self._nfc_thread.card_detected.connect(self._on_nfc_scan)
        self._nfc_thread.reader_status.connect(self._on_nfc_status)
        self._nfc_thread.start()

        self._qr_thread = QrReaderThread(
            webcam_index=self.config.webcam_index,
            selfie_enabled=self.config.qr_selfie_enabled,
        )
        self._qr_thread.frame_ready.connect(self._on_frame)
        self._qr_thread.qr_detected.connect(self._on_qr_scan)
        self._qr_thread.start()

    # ================================================================= Timers

    def _start_timers(self) -> None:
        self._heartbeat_timer = QTimer(self)
        self._heartbeat_timer.timeout.connect(self._do_heartbeat)
        self._heartbeat_timer.start(HEARTBEAT_INTERVAL_MS)
        QTimer.singleShot(INITIAL_HEARTBEAT_DELAY_MS, self._do_heartbeat)

        self._flush_timer = QTimer(self)
        self._flush_timer.timeout.connect(self._flush_offline_queue)
        self._flush_timer.start(QUEUE_FLUSH_INTERVAL_MS)

    # ================================================================= Scan handling

    def _parse_uri(self, uri: str) -> dict:
        parsed = urlparse(uri)
        params = parse_qs(parsed.query)
        return {
            "action": parsed.netloc,
            "serial": params.get("serial", [""])[0],
            "payload": params.get("payload", [""])[0],
            "code": params.get("code", [""])[0],
        }

    def _on_nfc_scan(self, uri: str) -> None:
        parts = self._parse_uri(uri)
        self._do_scan(serial=parts["serial"], method="nfc",
                       nfc_payload=uri, totp_code=None, selfie_b64=None)

    def _on_qr_scan(self, uri: str, selfie_b64: str) -> None:
        parts = self._parse_uri(uri)
        self._do_scan(serial=parts["serial"], method="qr",
                       nfc_payload=None, totp_code=parts["code"],
                       selfie_b64=selfie_b64 or None)

    def _do_scan(self, serial, method, nfc_payload, totp_code, selfie_b64) -> None:
        """Submit the scan to the backend in a background thread.

        The GUI stays responsive while the HTTP request is in flight.
        A QTimer poll (every 50 ms) picks up the result and updates the UI
        on the main thread once the future completes.
        """
        if self._settings_open:
            self._event_log.add_event("Settings open; scan again after closing", success=False)
            return
        if len(self._pending_scans) >= MAX_PENDING_SCANS:
            self._event_log.add_event("Scanner busy; wait and scan again", success=False)
            return
        self._pending_scans.append((canonical_serial(serial), method, nfc_payload, totp_code, selfie_b64, datetime.now(UTC)))
        if not self._scan_active and not self._scan_idle_timer.isActive():
            self._start_next_scan()

    def _start_next_scan(self) -> None:
        """Process scans in capture order, including the cached-state update."""
        serial, method, nfc_payload, totp_code, selfie_b64, scanned_at = self._pending_scans.popleft()
        self._scan_active = True
        self._scan_idle_timer.stop()
        self._stack.setCurrentIndex(0)
        # Show a "processing" state immediately
        self._idle_label.setText("Processing…")
        self._idle_sub.setText("")

        member_id = self._member_ids.get(serial)
        try:
            unresolved = self.offline.has_live_attempt(serial, member_id)
            pending = self.offline.pending_scan_identities()
        except sqlite3.Error:
            self._show_storage_error()
            self._finish_scan()
            return
        if unresolved:
            self._show_error("Previous scan outcome unknown. Ask an admin to reconcile attendance.")
            self._event_log.add_event("Attendance review required", success=False)
            self._finish_scan()
            return
        if any(pending_serial != serial and (not pending_member or not member_id or pending_member == member_id)
               for pending_serial, pending_member in pending):
            self._show_error("Previous pass has pending scans. Ask an admin to reconcile attendance.")
            self._event_log.add_event("Previous pass pending", success=False)
            self._finish_scan()
            return
        if any(pending_serial == serial for pending_serial, _ in pending):
            try:
                self._queue_offline_scan(serial, method, nfc_payload, totp_code, selfie_b64, "auto", scanned_at)
            except sqlite3.Error:
                self._show_storage_error()
            self._finish_scan()
            return
        # Persist before dispatch so a process crash or lost response cannot
        # silently turn into a second attendance transition on restart.
        try:
            self.offline.record_live_attempt(serial, member_id, scanned_at.isoformat(), method)
        except Exception:
            self._show_error("Could not record scan safely. Contact an admin.")
            self._event_log.add_event("Scan not sent; local storage unavailable", success=False)
            self._finish_scan()
            return
        future = self._scan_pool.submit(
            self._scan_worker, serial, method, nfc_payload, totp_code, selfie_b64,
        )

        # Poll for completion via a single-shot timer chain (keeps us on the
        # main thread for all Qt widget updates).
        def _check_future():
            if not future.done():
                QTimer.singleShot(50, _check_future)
                return
            try:
                result_type, payload, action = future.result()
            except Exception as exc:  # noqa: BLE001 - contain unexpected worker failures at the GUI boundary
                result_type, payload, action = "error", exc, "auto"

            try:
                if result_type == "checkin":
                    self.offline.clear_live_attempt(serial)
                    self._offline_open_serials.add(serial)
                    name = payload["member_name"]
                    self._show_success(name, "Checked In")
                    self._event_log.add_event(f"\u2714  {name} checked in", success=True)
                elif result_type == "checkout":
                    self.offline.clear_live_attempt(serial)
                    self._offline_open_serials.discard(serial)
                    name = payload["member_name"]
                    dur = payload["duration_minutes"]
                    self._show_success(name, f"Checked Out  \u2022  {dur} min")
                    self._event_log.add_event(f"\u2714  {name} out ({dur}m)", success=True)
                else:
                    self._handle_scan_error(payload, serial, method, nfc_payload, totp_code, selfie_b64, action, scanned_at)
            except sqlite3.Error:
                self._show_storage_error()
            finally:
                self._finish_scan()

        QTimer.singleShot(50, _check_future)

    def _finish_scan(self) -> None:
        self._scan_active = False
        self._update_queue_pill()
        self._scan_idle_timer.start(SUCCESS_DISPLAY_MS)

    def _show_storage_error(self) -> None:
        self._cache_loaded = False
        self._show_error("Local scan storage unavailable. Ask an admin to check attendance before retrying.")
        self._event_log.add_event("Local scan storage unavailable", success=False)

    # Worker that runs in a background thread (NO Qt widget access here)
    def _scan_worker(self, serial, method, nfc_payload, totp_code, selfie_b64):
        """Blocking API calls — runs in ThreadPoolExecutor, returns (type, payload)."""
        try:
            result = self.api.checkin(serial, nfc_payload, totp_code, method, selfie_b64)
            return ("checkin", result, "checkin")
        except ApiError as checkin_err:
            if checkin_err.status_code == 409:
                try:
                    result = self.api.checkout(serial, nfc_payload, totp_code, method, selfie_b64)
                    return ("checkout", result, "checkout")
                except Exception as checkout_err:
                    return ("error", checkout_err, "checkout")
            return ("error", checkin_err, "checkin")
        except Exception as exc:
            # A transport failure can happen before the server tells us whether
            # this scan is a check-in or checkout. Resolve that from cached state.
            return ("error", exc, "auto")

    def _handle_scan_error(self, err, serial, method, nfc_payload, totp_code, selfie_b64, action, scanned_at) -> None:
        err_text = str(err)

        # A definite rejection must never become an offline attendance event.
        if isinstance(err, ApiError) and 400 <= err.status_code < 500 and err.status_code != 408:
            self.offline.clear_live_attempt(serial)
            self._show_error(f"Scan failed: {err_text[:80]}")
            self._event_log.add_event(f"\u2718  Error: {err_text[:50]}", success=False)
            return

        self._online = False
        self.pill_api.set_error("API")
        # Only failures before the request was sent can safely be queued.
        # Read/write failures, invalid responses and 5xx responses may follow a commit.
        if not isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
            self._show_error("Scan outcome unknown. Ask an admin to reconcile attendance before scanning again.")
            self._event_log.add_event("Attendance review required", success=False)
            return

        self._queue_offline_scan(serial, method, nfc_payload, totp_code, selfie_b64, action, scanned_at, clear_attempt=True)

    def _queue_offline_scan(self, serial, method, nfc_payload, totp_code, selfie_b64, action, scanned_at, *, clear_attempt=False) -> None:

        if not self._cache_loaded:
            if clear_attempt:
                self.offline.clear_live_attempt(serial)
            self._show_error("Offline  \u2022  No member cache available")
            self._event_log.add_event("\u26A0  Offline cache unavailable", success=False)
            return

        if serial not in self._offline_members:
            if clear_attempt:
                self.offline.clear_live_attempt(serial)
            self._show_error("Offline  \u2022  Member not in cache")
            self._event_log.add_event("\u2718  Unknown member while offline", success=False)
            return

        if action == "auto":
            action = "checkout" if serial in self._offline_open_serials else "checkin"

        try:
            self.offline.queue_event({
                "serial": serial, "nfc_payload": nfc_payload,
                "totp_code": totp_code, "method": method,
                "selfie_base64": selfie_b64, "action": action,
                "timestamp": scanned_at.isoformat(),
                "local_member_id": self._member_ids.get(serial),
            }, clear_attempt=serial if clear_attempt else None)
        except OfflineQueueFullError:
            if clear_attempt:
                self.offline.clear_live_attempt(serial)
            self._show_error("Offline queue full. Scan not saved. Contact an admin to reconnect.")
            self._event_log.add_event("Offline queue full; scan not saved", success=False)
            self._update_queue_pill()
            return

        if action == "checkout":
            self._offline_open_serials.discard(serial)
        else:
            self._offline_open_serials.add(serial)

        self._show_error(f"Offline  \u2022  {action.title()} queued")
        self._event_log.add_event(f"\u23F3  Queued offline {action}", success=False)
        self._update_queue_pill()

    # ================================================================= Display states

    def _show_success(self, name: str, detail: str) -> None:
        self._success_name.setText(name)
        self._success_detail.setText(detail)
        self._stack.setCurrentIndex(1)

    def _show_error(self, message: str) -> None:
        self._error_msg.setText(message)
        self._stack.setCurrentIndex(2)

    def _return_to_idle(self) -> None:
        if self._pending_scans:
            self._start_next_scan()
            return
        self._idle_label.setText("Ready to Scan")
        self._idle_sub.setText("Tap your NFC pass or show a QR code")
        self._stack.setCurrentIndex(0)
        if hasattr(self, "_qr_thread"):
            self._qr_thread.resume()

    # ================================================================= Webcam

    def _on_frame(self, qimg: QImage) -> None:
        self._webcam_frame.set_pixmap(QPixmap.fromImage(qimg))

    # ================================================================= Status

    def _on_nfc_status(self, connected: bool) -> None:
        if connected:
            self.pill_nfc.set_active("NFC")
        else:
            self.pill_nfc.set_error("NFC")

    def _do_heartbeat(self) -> None:
        if self._scan_active or self._settings_open:
            return
        try:
            resp = self.api.heartbeat(self.config.scanner_id, self._cache_version, self.offline.queue_count)
            self._online = True
            self.pill_api.set_active("API")
            if resp.get("cache_stale") or not self._cache_loaded:
                self._refresh_cache()
        except Exception:
            self._online = False
            self.pill_api.set_error("API")

    def _refresh_cache(self) -> bool:
        try:
            cache_data = self.api.fetch_cache()
            # Bind pending scans to the previous member identities before the
            # new snapshot can replace their retired serials on disk.
            self.offline.bind_cached_members(self._member_ids)
            self._load_offline_cache(cache_data)
            if not self._cache_loaded:
                raise ValueError("Empty cache snapshot")
            self.offline.save_cache(cache_data)
            return True
        except Exception as exc:
            self._cache_loaded = False
            self._event_log.add_event(f"\u26A0  Cache refresh failed: {exc}", success=False)
            return False

    def _flush_offline_queue(self) -> None:
        if not self._online or self._scan_active or self._settings_open:
            return
        try:
            pending = self.offline.get_pending_events()
            if not pending:
                return
            events = [dict(e["payload"], event_id=e["event_id"]) for e in pending]
            for event in events:
                event.pop("local_member_id", None)
            result = self.api.flush_queue(events)
            acknowledged = result.get("acknowledged_event_ids")
            if not isinstance(acknowledged, list) or not all(isinstance(item, str) for item in acknowledged):
                raise ValueError("Server does not support offline event acknowledgements")
            pending_ids = {e["event_id"]: e["id"] for e in pending}
            if not set(acknowledged).issubset(pending_ids):
                raise ValueError("Server returned an unknown offline event acknowledgement")
            ids = [pending_ids[event_id] for event_id in set(acknowledged)]
            self.offline.mark_synced(ids)
            self._update_queue_pill()
            remaining = len(pending) - len(ids)
            event_label = "event" if len(ids) == 1 else "events"
            if remaining:
                self._event_log.add_event(
                    f"Synced {len(ids)} offline {event_label}; {remaining} pending", success=False,
                )
            else:
                self._event_log.add_event(f"Synced {len(ids)} offline {event_label}", success=True)
            # The server may have processed or skipped events; refresh its
            # canonical open-session state after replay either way.
            self._refresh_cache()
        except sqlite3.Error:
            self._show_storage_error()
            self._update_queue_pill()
        except Exception as exc:
            self._event_log.add_event(f"\u26A0  Queue flush failed: {exc}", success=False)

    def _update_queue_pill(self) -> None:
        try:
            count = self.offline.queue_count
            review_count = self.offline.review_count
        except sqlite3.Error:
            self.pill_queue.set_error("Queue unavailable")
            self.pill_queue.setAccessibleName("Offline queue unavailable")
            self.pill_review.setVisible(True)
            self.pill_review.set_error("Review unavailable")
            self.pill_review.setAccessibleName("Attendance review unavailable")
            return
        self.pill_queue.setAccessibleName(f"Offline queue: {count} pending {'scan' if count == 1 else 'scans'}")
        self.pill_review.setAccessibleName(f"Attendance review: {review_count} unresolved {'scan' if review_count == 1 else 'scans'}")
        self.pill_review.setVisible(review_count > 0)
        self.pill_review.set_error(f"Review: {review_count}")
        if count > 0:
            self.pill_queue.set_error(f"Queue: {count}")
        else:
            self.pill_queue.set_active("Queue: 0")

    # ================================================================= Simulator (debug only)

    def _open_simulator(self) -> None:
        """Open the scan simulator dialog (debug mode)."""
        dlg = SimulatorDialog(self.api, self)
        dlg.scan_requested.connect(self._on_simulated_scan)
        dlg.exec()

    def _on_simulated_scan(self, serial: str, method: str) -> None:
        """Handle a simulated scan from the dialog."""
        self._event_log.add_event(f"\U0001F9EA  SIM: {method} scan for {serial[:8]}…", success=True)
        self._do_scan(
            serial=serial,
            method=method,
            nfc_payload=f"meridian://scan?serial={serial}&payload=SIM" if method == "nfc" else None,
            totp_code="000000" if method == "qr" else None,
            selfie_b64=None,
        )

    # ================================================================= Settings (PIN-locked)

    def _open_settings(self) -> None:
        """Authenticate as admin via backend login before opening settings."""
        if self._scan_active or self._pending_scans:
            self._event_log.add_event("Scan processing; open settings after it finishes", success=False)
            return
        self._settings_open = True
        self._scan_idle_timer.stop()
        try:
            self._open_settings_dialog()
        finally:
            self._settings_open = False
            self._return_to_idle()

    def _open_settings_dialog(self) -> None:
        login_dlg = AdminLoginDialog(self.api, self)
        if not login_dlg.exec() or not login_dlg.authenticated:
            if not login_dlg.authenticated and login_dlg.result():
                self._event_log.add_event("\u26D4  Settings: access denied", success=False)
            return

        self._event_log.add_event("\U0001F513  Admin authenticated — settings opened", success=True)
        identity = login_dlg.identity
        review_callback = None
        try:
            review_count = self.offline.review_count
            pending = bool(self.offline.queue_count or review_count)
        except sqlite3.Error:
            self._show_storage_error()
            self._update_queue_pill()
            return
        if identity["role"] == "admin" and review_count:
            review_callback = self._review_live_scan
        dlg = SettingsDialog(self.config, self.api, self, review_callback=review_callback,
                             pending=pending)
        if dlg.exec():
            self._nfc_thread.stop()
            self._qr_thread.stop()
            self._scan_pool.shutdown(wait=False)
            self.api.close()
            self.offline.close()
            self.api = ApiClient(self.config)
            self.offline = OfflineManager(self.config.offline_cache_path, self.config.api_key or "dev")
            if not self._restore_offline_cache():
                self._event_log.add_event("Offline cache unavailable; waiting for server refresh", success=False)
            self._update_queue_pill()
            self._scan_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
            self._start_threads()

    def _review_live_scan(self) -> None:
        """Allow an authenticated admin to acknowledge a manually reconciled attempt."""
        try:
            attempts = self.offline.get_live_attempts()
            if not attempts:
                QMessageBox.information(self, "Attendance review", "There are no unresolved live scans.")
                return
            labels = [f"{timestamp} | {method.upper()} | Pass {serial}" for serial, _, timestamp, method in attempts]
            selected, ok = QInputDialog.getItem(self, "Attendance review", "Choose a scan to review", labels, 0, False)
            if not ok:
                return
            serial, member_id, timestamp, method = attempts[labels.index(selected)]
            message = (
                f"Scan: {timestamp}\nMethod: {method}\nPass: {serial}\nMember: {member_id or 'Unknown'}\n\n"
                "Verify the attendance record and audit log in the admin application. Correct the record if needed. "
                "Confirm only after that review is complete. This acknowledgement will not send an attendance event."
            )
            choice = QMessageBox.question(self, "Confirm manual reconciliation", message,
                                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                                          QMessageBox.StandardButton.Cancel)
            if choice != QMessageBox.StandardButton.Yes:
                return
            login_dlg = AdminLoginDialog(self.api, self)
            if not login_dlg.exec() or not login_dlg.authenticated or login_dlg.identity["role"] != "admin":
                QMessageBox.warning(self, "Attendance review", "Administrator authentication required. The scan remains unresolved.")
                return
            if not self._refresh_cache():
                QMessageBox.warning(self, "Attendance review", "Could not refresh attendance. The scan remains unresolved.")
                return
            self.offline.resolve_live_attempt(serial, login_dlg.identity["id"])
            self._update_queue_pill()
            self._event_log.add_event("Manual attendance review recorded", success=True)
        except (sqlite3.Error, ValueError):
            QMessageBox.warning(self, "Attendance review", "Could not record the review. The scan remains unresolved.")

    # ================================================================= Cleanup

    def closeEvent(self, event) -> None:
        if self._scan_active or self._pending_scans:
            self._event_log.add_event("Scan processing; close after it finishes", success=False)
            event.ignore()
            return
        self._scan_idle_timer.stop()
        self._scan_pool.shutdown(wait=False)
        self._nfc_thread.stop()
        self._qr_thread.stop()
        self.api.close()
        self.offline.close()
        super().closeEvent(event)
