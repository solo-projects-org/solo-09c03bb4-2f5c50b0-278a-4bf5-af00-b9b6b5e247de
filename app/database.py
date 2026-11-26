from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import config

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS allergen_def (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    aliases_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS batch (
    batch_no TEXT PRIMARY KEY,
    product_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS batch_raw_allergen (
    batch_no TEXT NOT NULL REFERENCES batch(batch_no) ON DELETE CASCADE,
    allergen_code TEXT NOT NULL REFERENCES allergen_def(code),
    sort_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_no, allergen_code)
);

CREATE TABLE IF NOT EXISTS label_item (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no TEXT NOT NULL REFERENCES batch(batch_no) ON DELETE CASCADE,
    item_text TEXT NOT NULL,
    allergen_code TEXT REFERENCES allergen_def(code),
    sort_order INTEGER NOT NULL DEFAULT 0,
    UNIQUE (batch_no, item_text)
);

-- One plant-wide sequence space. Process rows are immutable in this demo;
-- acceptance rows can become withdrawn while remaining auditable.
CREATE TABLE IF NOT EXISTS event (
    seq INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL CHECK (event_type IN ('process', 'acceptance')),
    batch_no TEXT REFERENCES batch(batch_no),
    station_code TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'withdrawn')),
    note TEXT NOT NULL DEFAULT '',
    -- Only meaningful for acceptance rows. A strict acceptance must have every
    -- listed allergen present in the station residue immediately before it;
    -- backfilling an earlier acceptance that breaks this is rejected.
    strict_flag INTEGER NOT NULL DEFAULT 0
        CHECK (strict_flag IN (0, 1)),
    created_version INTEGER,
    withdrawn_version INTEGER,
    CHECK (
        (event_type = 'process' AND batch_no IS NOT NULL AND status = 'active')
        OR event_type = 'acceptance'
    )
);

CREATE INDEX IF NOT EXISTS idx_event_station_seq
    ON event(station_code, seq);
CREATE INDEX IF NOT EXISTS idx_event_batch_seq
    ON event(batch_no, seq);
CREATE INDEX IF NOT EXISTS idx_event_type_seq
    ON event(event_type, seq);

CREATE TABLE IF NOT EXISTS acceptance_allergen (
    seq INTEGER NOT NULL REFERENCES event(seq) ON DELETE CASCADE,
    allergen_code TEXT NOT NULL REFERENCES allergen_def(code),
    sort_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (seq, allergen_code)
);

-- Recomputed state immediately after an active event.
-- batch_after_json is NULL for acceptance records.
CREATE TABLE IF NOT EXISTS event_state (
    seq INTEGER PRIMARY KEY REFERENCES event(seq) ON DELETE CASCADE,
    batch_no TEXT,
    station_code TEXT NOT NULL,
    batch_after_json TEXT,
    station_after_json TEXT NOT NULL,
    updated_version INTEGER NOT NULL
);

-- Versioned published label checklist.
CREATE TABLE IF NOT EXISTS missing_label_item (
    version INTEGER NOT NULL,
    batch_no TEXT NOT NULL REFERENCES batch(batch_no),
    allergen_code TEXT NOT NULL REFERENCES allergen_def(code),
    last_process_seq INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (version, batch_no, allergen_code)
);

-- Versioned published acceptance flow. The same version is used by
-- missing_label_item and app_meta.current_version.
CREATE TABLE IF NOT EXISTS acceptance_flow_item (
    version INTEGER NOT NULL,
    seq INTEGER NOT NULL,
    station_code TEXT NOT NULL,
    cleared_allergens_json TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    strict_flag INTEGER NOT NULL DEFAULT 0 CHECK (strict_flag IN (0, 1)),
    PRIMARY KEY (version, seq)
);

CREATE TABLE IF NOT EXISTS change_receipt (
    version INTEGER PRIMARY KEY,
    previous_version INTEGER NOT NULL,
    change_kind TEXT NOT NULL,
    target_seq INTEGER,
    expected_version INTEGER,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    request_json TEXT NOT NULL DEFAULT '{}',
    receipt_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    current_version INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    # autocommit mode; write transactions explicitly with BEGIN IMMEDIATE.
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _backfill_legacy_strict_flags(conn: sqlite3.Connection) -> None:
    """Recover strict flags for databases created before the column existed.

    The strict bit of a supplemented acceptance is preserved in the
    supplement request snapshot stored on the change receipt. Acceptances
    imported directly from seed data were never strict (the JSON importer
    gained strict support together with this column) and therefore default
    to 0.
    """
    receipts = conn.execute(
        "SELECT request_json FROM change_receipt WHERE change_kind = 'supplement'"
    ).fetchall()
    for row in receipts:
        try:
            request = json.loads(row["request_json"] or "{}")
        except json.JSONDecodeError:
            continue
        if not request.get("strict"):
            continue
        seq = request.get("seq")
        if seq is None:
            continue
        conn.execute(
            "UPDATE event SET strict_flag = 1 WHERE seq = ? AND event_type = 'acceptance'",
            (seq,),
        )


def run_migrations(conn: sqlite3.Connection) -> None:
    """Idempotent ALTER TABLE migrations for pre-existing SQLite databases."""
    event_columns = _table_columns(conn, "event")
    if event_columns and "strict_flag" not in event_columns:
        conn.execute("ALTER TABLE event ADD COLUMN strict_flag INTEGER NOT NULL DEFAULT 0")
        _backfill_legacy_strict_flags(conn)

    flow_columns = _table_columns(conn, "acceptance_flow_item")
    if flow_columns and "strict_flag" not in flow_columns:
        conn.execute(
            "ALTER TABLE acceptance_flow_item ADD COLUMN strict_flag INTEGER NOT NULL DEFAULT 0"
        )
        # Snapshot rows mirror the current event flag at publication time.
        conn.execute(
            """
            UPDATE acceptance_flow_item
            SET strict_flag = (
                SELECT COALESCE(e.strict_flag, 0)
                FROM event e
                WHERE e.seq = acceptance_flow_item.seq
            )
            """
        )


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    run_migrations(conn)


@contextmanager
def read_conn() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
