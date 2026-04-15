# -*- coding: utf-8 -*-
"""
server/app/database.py
----------------------
SQLite wrapper for the Magnet Frame Pro license server.

Tables
------
* ``licenses``        — one row per serial key (paid, lifetime or trial).
* ``trials``          — tracks which machines have already started a trial.
* ``activations``     — one row per (serial_key, machine_id) attempt.
* ``events``          — full audit log of every license-related event.
* ``admin_users``     — admin accounts for the web dashboard.
* ``admin_sessions``  — server-side sessions for signed-in admins.

Event type strings used by the events table:
  activation_success, activation_failed, activation_machine_mismatch,
  activation_already_used,
  validation_success, validation_failed, validation_expired,
  trial_started, trial_already_used, trial_expired,
  yearly_expired, switched_to_demo, reset_machine, disabled_license,
  license_created, license_disabled, license_enabled, license_reset,
  license_extended, admin_login, admin_logout, admin_login_failed
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import os
import sqlite3
from pathlib import Path
from typing import Iterator

from . import config as _cfg


# ---------------------------------------------------------------------------
# Database path resolution.
# Supports:
#   - Absolute path via DATABASE_PATH
#   - Relative path (resolved against server/ folder)
# ---------------------------------------------------------------------------
_SERVER_ROOT = Path(__file__).resolve().parent.parent  # → server/

_raw_db = _cfg.DATABASE_PATH or "licenses.db"
_db_path = Path(_raw_db)
if not _db_path.is_absolute():
    _db_path = _SERVER_ROOT / _db_path
DB_PATH: Path = _db_path


def _connect() -> sqlite3.Connection:
    """Open a new connection with sensible defaults."""
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextlib.contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    """Context manager yielding a connection; commits on normal exit."""
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r["name"] == column for r in rows)


def _add_column_if_missing(
    conn: sqlite3.Connection, table: str, column: str, ddl: str
) -> None:
    if not _column_exists(conn, table, column):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


# ---------------------------------------------------------------------------
# Password hashing helpers live here to avoid a circular import with auth.py
# during first-boot seeding.
# ---------------------------------------------------------------------------
def _hash_password(password: str) -> str:
    """Produce a ``pbkdf2_sha256$<iter>$<salt>$<hash>`` string."""
    import hashlib
    import base64
    import secrets as _secrets

    iterations = 200_000
    salt = _secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    digest_b64 = base64.b64encode(digest).decode("ascii")
    return f"pbkdf2_sha256${iterations}${salt_b64}${digest_b64}"


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def init_db() -> None:
    """Create (or migrate) the tables. Idempotent — safe on every boot."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with get_connection() as conn:
        # ------------------------------------------------------------------
        # Base tables — original schema (unchanged for backwards compat).
        # ------------------------------------------------------------------
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS licenses (
                serial_key   TEXT PRIMARY KEY,
                license_type TEXT NOT NULL,
                machine_id   TEXT,
                status       TEXT NOT NULL DEFAULT 'unused',
                activated_at TEXT,
                expires_at   TEXT,
                created_at   TEXT NOT NULL,
                notes        TEXT
            );

            CREATE TABLE IF NOT EXISTS trials (
                machine_id  TEXT PRIMARY KEY,
                started_at  TEXT NOT NULL,
                expires_at  TEXT NOT NULL,
                serial_key  TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_licenses_machine
                ON licenses(machine_id);
            CREATE INDEX IF NOT EXISTS idx_licenses_status
                ON licenses(status);
            CREATE INDEX IF NOT EXISTS idx_licenses_type
                ON licenses(license_type);
            CREATE INDEX IF NOT EXISTS idx_licenses_created
                ON licenses(created_at);
            """
        )

        # ------------------------------------------------------------------
        # Additive migrations on licenses.
        # ------------------------------------------------------------------
        _add_column_if_missing(conn, "licenses", "customer_name",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "customer_email",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "last_validation_at",
                               "TEXT")
        _add_column_if_missing(conn, "licenses", "disabled_at",
                               "TEXT")
        _add_column_if_missing(conn, "licenses", "disabled_reason",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "disabled_by",
                               "TEXT DEFAULT ''")
        # ----- Periodic validation bookkeeping (additive, non-breaking) -----
        _add_column_if_missing(conn, "licenses", "next_validation_due_at",
                               "TEXT")
        _add_column_if_missing(conn, "licenses", "validation_status",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "licenses", "validation_message",
                               "TEXT DEFAULT ''")

        # ------------------------------------------------------------------
        # Additive: activations + events + indexes.
        # ------------------------------------------------------------------
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS activations (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                serial_key    TEXT NOT NULL,
                machine_id    TEXT NOT NULL,
                activated_at  TEXT NOT NULL,
                last_seen_at  TEXT,
                status        TEXT NOT NULL DEFAULT 'active',
                ip            TEXT,
                notes         TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_activations_serial
                ON activations(serial_key);
            CREATE INDEX IF NOT EXISTS idx_activations_machine
                ON activations(machine_id);
            CREATE INDEX IF NOT EXISTS idx_activations_last_seen
                ON activations(last_seen_at);

            CREATE TABLE IF NOT EXISTS events (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                serial_key TEXT,
                machine_id TEXT,
                event_type TEXT NOT NULL,
                message    TEXT,
                ip         TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_serial
                ON events(serial_key);
            CREATE INDEX IF NOT EXISTS idx_events_type
                ON events(event_type);
            CREATE INDEX IF NOT EXISTS idx_events_created
                ON events(created_at);
            """
        )

        # Additive on activations/events.
        _add_column_if_missing(conn, "activations", "user_agent",
                               "TEXT DEFAULT ''")
        _add_column_if_missing(conn, "events", "actor",
                               "TEXT DEFAULT ''")

        # ------------------------------------------------------------------
        # NEW admin auth tables.
        # ------------------------------------------------------------------
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS admin_users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                username      TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                created_at    TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS admin_sessions (
                token       TEXT PRIMARY KEY,
                username    TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                expires_at  TEXT NOT NULL,
                ip          TEXT,
                user_agent  TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_admin_sessions_expires
                ON admin_sessions(expires_at);
            """
        )

        # ------------------------------------------------------------------
        # Seed a default admin user if the table is empty.
        # ------------------------------------------------------------------
        row = conn.execute("SELECT COUNT(*) AS c FROM admin_users").fetchone()
        if (row["c"] if row else 0) == 0:
            username = (os.environ.get("ADMIN_USERNAME")
                        or _cfg.ADMIN_USERNAME or "admin").strip()
            password = (os.environ.get("ADMIN_PASSWORD")
                        or _cfg.ADMIN_PASSWORD or "admin123")
            conn.execute(
                """
                INSERT INTO admin_users (username, password_hash, created_at)
                VALUES (?, ?, ?)
                """,
                (username, _hash_password(password), _now_iso()),
            )
