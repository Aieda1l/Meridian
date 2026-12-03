"""Offline mode — AES-GCM encrypted member cache and SQLite event queue."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

from .exceptions import OfflineQueueFullError

logger = logging.getLogger(__name__)

MAX_QUEUE_SIZE = 10_000


def canonical_serial(serial: str | None) -> str:
    try:
        return str(uuid.UUID(serial))
    except (ValueError, TypeError, AttributeError):
        return serial or ""


class OfflineManager:
    """Manages encrypted member cache and an offline event queue."""

    def __init__(self, cache_path: str, api_key: str):
        self.cache_path = os.path.abspath(cache_path)
        self._salt_path = os.path.splitext(self.cache_path)[0] + ".salt"
        self._salt = self._load_or_create_salt()
        self._key = self._derive_key(api_key, self._salt)
        self._db_path = os.path.splitext(self.cache_path)[0] + "_queue.db"
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._init_queue_db()

    # -- key derivation --------------------------------------------------

    def _load_or_create_salt(self) -> bytes:
        """Load an existing random salt or generate a new one."""
        if os.path.exists(self._salt_path):
            with open(self._salt_path, "rb") as f:
                salt = f.read()
            if len(salt) == 16:
                return salt
        salt = os.urandom(16)
        with open(self._salt_path, "wb") as f:
            f.write(salt)
        return salt

    @staticmethod
    def _derive_key(api_key: str, salt: bytes) -> bytes:
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=100_000,
        )
        return kdf.derive(api_key.encode())

    # -- encrypted cache --------------------------------------------------

    def save_cache(self, data: dict) -> None:
        plaintext = json.dumps(data).encode()
        aesgcm = AESGCM(self._key)
        nonce = os.urandom(12)
        ct = aesgcm.encrypt(nonce, plaintext, None)
        with open(self.cache_path, "wb") as f:
            f.write(nonce + ct)

    def load_cache(self) -> dict | None:
        if not os.path.exists(self.cache_path):
            return None
        try:
            with open(self.cache_path, "rb") as f:
                raw = f.read()
            nonce, ct = raw[:12], raw[12:]
            aesgcm = AESGCM(self._key)
            plaintext = aesgcm.decrypt(nonce, ct, None)
            return json.loads(plaintext)
        except Exception:
            logger.warning("Failed to decrypt offline cache — file may be corrupted or key changed")
            return None

    # -- sqlite queue -----------------------------------------------------

    def _init_queue_db(self) -> None:
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS offline_queue (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    payload   TEXT    NOT NULL,
                    timestamp TEXT    NOT NULL,
                    synced    INTEGER DEFAULT 0,
                    event_id  TEXT
                )"""
            )
            columns = self._conn.execute("PRAGMA table_info(offline_queue)").fetchall()
            if not any(column[1] == "event_id" for column in columns):
                self._conn.execute("ALTER TABLE offline_queue ADD COLUMN event_id TEXT")
            rows = self._conn.execute(
                "SELECT id FROM offline_queue WHERE event_id IS NULL AND synced=0"
            ).fetchall()
            self._conn.executemany(
                "UPDATE offline_queue SET event_id=? WHERE id=?",
                [(str(uuid.uuid4()), row[0]) for row in rows],
            )
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_offline_queue_event_id ON offline_queue(event_id)"
            )
            # A live request may commit before its response reaches the kiosk.
            # Keep these attempts separate from the automatically replayed queue.
            self._conn.execute("""CREATE TABLE IF NOT EXISTS live_scan_attempts (
                serial TEXT PRIMARY KEY, member_id TEXT, timestamp TEXT NOT NULL,
                method TEXT NOT NULL
            )""")
            self._conn.execute("""CREATE TABLE IF NOT EXISTS live_scan_reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT, serial TEXT NOT NULL,
                member_id TEXT, timestamp TEXT NOT NULL, method TEXT NOT NULL,
                reviewed_at TEXT NOT NULL, reviewed_by TEXT NOT NULL
            )""")

    def record_live_attempt(self, serial: str, member_id: str | None, timestamp: str, method: str) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO live_scan_attempts (serial, member_id, timestamp, method) VALUES (?, ?, ?, ?)",
                (serial, member_id, timestamp, method),
            )

    def clear_live_attempt(self, serial: str) -> None:
        with self._conn:
            self._conn.execute("DELETE FROM live_scan_attempts WHERE serial=?", (serial,))

    def has_live_attempt(self, serial: str, member_id: str | None) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM live_scan_attempts WHERE serial=? OR member_id=? "
            "OR member_id IS NULL OR ? IS NULL LIMIT 1", (serial, member_id, member_id),
        ).fetchone() is not None

    def get_live_attempts(self) -> list[tuple]:
        return self._conn.execute(
            "SELECT serial, member_id, timestamp, method FROM live_scan_attempts ORDER BY timestamp",
        ).fetchall()

    def resolve_live_attempt(self, serial: str, admin_id: str) -> None:
        """Keep a local record of the administrator's manual reconciliation."""
        with self._conn:
            cursor = self._conn.execute(
                "INSERT INTO live_scan_reviews (serial, member_id, timestamp, method, reviewed_at, reviewed_by) "
                "SELECT serial, member_id, timestamp, method, ?, ? FROM live_scan_attempts WHERE serial=?",
                (datetime.now(timezone.utc).isoformat(), admin_id, serial),
            )
            if cursor.rowcount != 1:
                raise ValueError("Scan attempt no longer exists")
            self._conn.execute("DELETE FROM live_scan_attempts WHERE serial=?", (serial,))

    def pending_scan_identities(self) -> list[tuple[str, str | None]]:
        rows = self._conn.execute(
            "SELECT json_extract(payload, '$.serial'), json_extract(payload, '$.local_member_id') "
            "FROM offline_queue WHERE synced=0 ORDER BY id",
        ).fetchall()
        return [(canonical_serial(serial), member_id) for serial, member_id in rows]

    def bind_cached_members(self, member_ids: dict[str, str]) -> None:
        """Retain legacy queue identity before a cache refresh replaces a serial."""
        with self._conn:
            rows = self._conn.execute(
                "SELECT id, json_extract(payload, '$.serial') FROM offline_queue "
                "WHERE synced=0 AND json_extract(payload, '$.local_member_id') IS NULL",
            ).fetchall()
            for row_id, serial in rows:
                member_id = member_ids.get(canonical_serial(serial))
                if member_id:
                    self._conn.execute(
                        "UPDATE offline_queue SET payload=json_set(payload, '$.local_member_id', ?) WHERE id=?",
                        (member_id, row_id),
                    )
            for serial, member_id, _, _ in self.get_live_attempts():
                if member_id is None and serial in member_ids:
                    self._conn.execute(
                        "UPDATE live_scan_attempts SET member_id=? WHERE serial=?",
                        (member_ids[serial], serial),
                    )

    @property
    def review_count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM live_scan_attempts").fetchone()[0]

    def queue_event(self, payload: dict, *, clear_attempt: str | None = None) -> None:
        # Count and insert in a single SQLite write statement so concurrent
        # connections cannot each consume the final available slot.
        with self._conn:
            cursor = self._conn.execute(
                "INSERT INTO offline_queue (payload, timestamp, event_id) "
                "SELECT ?, ?, ? WHERE ("
                "  SELECT COUNT(*) FROM offline_queue WHERE synced=0"
                ") < ?",
                (json.dumps(payload), datetime.now(timezone.utc).isoformat(), str(uuid.uuid4()), MAX_QUEUE_SIZE),
            )
            if cursor.rowcount == 0:
                raise OfflineQueueFullError("Offline queue is full")
            if clear_attempt is not None:
                self._conn.execute("DELETE FROM live_scan_attempts WHERE serial=?", (clear_attempt,))

    def get_pending_events(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT id, payload, timestamp, event_id FROM offline_queue WHERE synced=0 ORDER BY id"
        ).fetchall()
        return [
            {"id": r[0], "payload": json.loads(r[1]), "timestamp": r[2], "event_id": r[3]}
            for r in rows
        ]

    def mark_synced(self, event_ids: list[int]) -> None:
        if not event_ids:
            return
        placeholders = ",".join("?" * len(event_ids))
        self._conn.execute(f"UPDATE offline_queue SET synced=1 WHERE id IN ({placeholders})", event_ids)
        self._conn.commit()

    @property
    def queue_count(self) -> int:
        count = self._conn.execute("SELECT COUNT(*) FROM offline_queue WHERE synced=0").fetchone()[0]
        return count

    def close(self) -> None:
        """Close the persistent SQLite connection."""
        self._conn.close()
