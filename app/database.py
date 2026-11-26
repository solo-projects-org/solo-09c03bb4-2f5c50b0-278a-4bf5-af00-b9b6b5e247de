from __future__ import annotations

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


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)


@contextmanager
def read_conn() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
