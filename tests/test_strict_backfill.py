from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import config, database, services
from app.main import app


# ---------------------------------------------------------------------------
# Custom dataset: two stations with strict acceptances placed after the
# relevant process steps, plus room for earlier backfills.
#
#   10  B-1 在 S1 加工            -> S1 / B-1: {MILK, EGG}
#   20  B-2(SOY) 在 S1 加工       -> S1 / B-2: {MILK, EGG, SOY}
#   40  S1 严格验收 清 MILK       (strict, MILK 在验收前确实在场)
#   50  B-2 转 S2 加工            -> S2 / B-2: {EGG, SOY}
#   60  S2 严格验收 清 EGG        (strict, EGG 在验收前确实在场)
# ---------------------------------------------------------------------------
STRICT_DATASET = {
    "allergens": [
        {"code": "MILK", "name": "乳", "aliases": ["牛乳"]},
        {"code": "EGG", "name": "蛋", "aliases": ["鸡蛋"]},
        {"code": "SOY", "name": "大豆", "aliases": ["大豆"]},
        {"code": "PEANUT", "name": "花生", "aliases": ["花生"]},
    ],
    "batches": [
        {
            "batch_no": "B-1",
            "product_name": "乳餐包",
            "raw_allergens": ["MILK", "EGG", "PEANUT"],
            "label_items": [{"text": "牛乳", "allergen_code": "MILK"}],
        },
        {
            "batch_no": "B-2",
            "product_name": "豆包",
            "raw_allergens": ["SOY"],
            "label_items": [{"text": "大豆", "allergen_code": "SOY"}],
        },
    ],
    "events": [
        {"seq": 10, "type": "process", "batch_no": "B-1", "station_code": "S1"},
        {"seq": 20, "type": "process", "batch_no": "B-2", "station_code": "S1"},
        {
            "seq": 40,
            "type": "acceptance",
            "station_code": "S1",
            "cleared_allergens": ["MILK"],
            "strict": True,
            "note": "S1 严格验收",
        },
        {"seq": 50, "type": "process", "batch_no": "B-2", "station_code": "S2"},
        {
            "seq": 60,
            "type": "acceptance",
            "station_code": "S2",
            "cleared_allergens": ["EGG"],
            "strict": True,
            "note": "S2 严格验收",
        },
    ],
}


@pytest.fixture
def strict_client(tmp_path, monkeypatch):
    db_path = tmp_path / "strict.db"
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "SEED_ON_STARTUP", False)

    conn = services.connect(db_path)
    try:
        database.init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        from app.importer import import_dataset

        import_dataset(conn, STRICT_DATASET, replace=False)
        services.recalculate_all_states(conn, 1)
        missing = services.calculate_current_missing(conn)
        services.write_missing_snapshot(conn, 1, missing)
        services.write_acceptance_flow_snapshot(conn, 1)
        conn.execute(
            "INSERT INTO change_receipt(version, previous_version, change_kind, target_seq, "
            "expected_version, request_json, receipt_json) "
            "VALUES (1, 0, 'import', NULL, NULL, '{}', '{}')"
        )
        conn.execute("INSERT INTO app_meta(id, current_version) VALUES (1, 1)")
        conn.execute("COMMIT")
    finally:
        conn.close()

    with TestClient(app) as test_client:
        yield test_client


def test_backfill_breaking_later_strict_acceptance_is_rolled_back(strict_client):
    # seq=15 at S1 clears MILK before the strict seq=40, which itself clears
    # MILK. After the backfill, MILK is no longer present when seq=40 runs.
    response = strict_client.post(
        "/api/acceptances",
        json={
            "expected_version": 1,
            "seq": 15,
            "station_code": "S1",
            "cleared_allergens": ["MILK"],
            "note": "更早的清洁验收补录",
        },
    )
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "calculation_failed"
    assert detail["reason"] == "downstream_strict_acceptance_broken"
    assert detail["strict_acceptance_seq"] == 40
    assert detail["newly_missing_allergens"] == ["MILK"]
    assert detail["blocked_seq"] == 15
    violations = detail["strict_violations"]
    assert {v["seq"] for v in violations} == {40}
    assert violations[0]["present_before_backfill"] == ["EGG", "MILK", "PEANUT", "SOY"]
    assert violations[0]["present_after_backfill"] == ["EGG", "PEANUT", "SOY"]

    # Rollback: no new version, no new flow row, checklist unchanged.
    health = strict_client.get("/health").json()
    assert health["current_version"] == 1
    state = strict_client.get("/api/state").json()
    assert state["version"] == 1
    assert [item["seq"] for item in state["acceptance_flow"]] == [40, 60]
    assert strict_client.get("/api/versions").json()["count"] == 1

    # The rejected seq is not visible in the plant event flow.
    events = strict_client.get("/api/events").json()["events"]
    assert all(event["seq"] != 15 for event in events)

    # A second attempt with the same seq is still treated as a fresh request.
    retry = strict_client.post(
        "/api/acceptances",
        json={
            "expected_version": 1,
            "seq": 15,
            "station_code": "S1",
            "cleared_allergens": ["MILK"],
        },
    )
    assert retry.status_code == 422
    assert retry.json()["detail"]["strict_acceptance_seq"] == 40


def test_backfill_not_listed_by_later_strict_acceptance_commits(strict_client):
    # Clearing PEANUT at seq=15 does not break strict seq=40 (it only clears
    # MILK, and MILK remains at S1 when seq=40 runs) nor strict seq=60 (EGG).
    response = strict_client.post(
        "/api/acceptances",
        json={
            "expected_version": 1,
            "seq": 15,
            "station_code": "S1",
            "cleared_allergens": ["PEANUT"],
            "note": "不影响严格验收列明项的补录",
        },
    )
    assert response.status_code == 201, response.text
    receipt = response.json()
    assert receipt["version"] == 2
    # seq=40 and seq=60 are on the targeted recomputation chain and still valid.
    assert 40 in receipt["affected_seqs"]
    assert 60 in receipt["affected_seqs"]
    flow = {item["seq"]: item for item in receipt["acceptance_flow"]}
    assert flow[40]["strict"] is True
    assert flow[60]["strict"] is True
    assert flow[15]["strict"] is False


# Dataset in which a strict acceptance is *already* violated at publication
# time (seq=30 lists MILK although MILK was already removed by the normal
# seq=20 acceptance). Earlier backfills that do not add a new missing item
# must still be allowed.
PRE_EXISTING_VIOLATION_DATASET = {
    "allergens": [
        {"code": "MILK", "name": "乳", "aliases": ["牛乳"]},
        {"code": "EGG", "name": "蛋", "aliases": ["鸡蛋"]},
    ],
    "batches": [
        {
            "batch_no": "B-1",
            "product_name": "乳餐包",
            "raw_allergens": ["MILK", "EGG"],
            "label_items": [{"text": "牛乳", "allergen_code": "MILK"}],
        }
    ],
    "events": [
        {"seq": 10, "type": "process", "batch_no": "B-1", "station_code": "S1"},
        {
            "seq": 20,
            "type": "acceptance",
            "station_code": "S1",
            "cleared_allergens": ["MILK"],
            "note": "普通验收先清掉 MILK",
        },
        {
            "seq": 30,
            "type": "acceptance",
            "station_code": "S1",
            "cleared_allergens": ["MILK", "EGG"],
            "strict": True,
            "note": "严格验收：MILK 在验收前本就已缺失（历史遗留）",
        },
    ],
}


@pytest.fixture
def pre_violation_client(tmp_path, monkeypatch):
    db_path = tmp_path / "pre-violation.db"
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "SEED_ON_STARTUP", False)

    conn = services.connect(db_path)
    try:
        database.init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        from app.importer import import_dataset

        import_dataset(conn, PRE_EXISTING_VIOLATION_DATASET, replace=False)
        services.recalculate_all_states(conn, 1)
        missing = services.calculate_current_missing(conn)
        services.write_missing_snapshot(conn, 1, missing)
        services.write_acceptance_flow_snapshot(conn, 1)
        conn.execute(
            "INSERT INTO change_receipt(version, previous_version, change_kind, target_seq, "
            "expected_version, request_json, receipt_json) "
            "VALUES (1, 0, 'import', NULL, NULL, '{}', '{}')"
        )
        conn.execute("INSERT INTO app_meta(id, current_version) VALUES (1, 1)")
        conn.execute("COMMIT")
    finally:
        conn.close()

    with TestClient(app) as test_client:
        yield test_client


def test_pre_existing_strict_violation_does_not_block_unrelated_backfill(pre_violation_client):
    # seq=15 clears EGG only. Strict seq=30 lists MILK and EGG:
    #   - MILK was already absent before seq=30 (removed by normal seq=20);
    #   - EGG remains present before seq=30 (seq=15 removes EGG at seq=15, but
    #     seq=20 removes only MILK so EGG would not return... EGG cleared at 15
    #     means EGG is absent at seq=30 too -> this would be a NEW violation).
    # Use a different allergen that seq=30 does not list to avoid any new miss.
    response = pre_violation_client.post(
        "/api/acceptances",
        json={
            "expected_version": 1,
            "seq": 25,
            "station_code": "S1",
            "cleared_allergens": ["MILK"],
            "note": "MILK 在 seq=20 已清，补录 seq=25 不会给 seq=30 新增缺项",
        },
    )
    # At seq=25 the station holds {EGG} (MILK removed at seq=20), so this
    # normal acceptance changes nothing; strict seq=30's pre-existing MILK
    # miss is unchanged and no new item becomes missing -> commit.
    assert response.status_code == 201, response.text
    assert response.json()["version"] == 2

    # Contrast: a backfill that newly removes EGG before strict seq=30 must
    # still be rejected with seq=30 and the newly missing item reported.
    blocked = pre_violation_client.post(
        "/api/acceptances",
        json={
            "expected_version": 2,
            "seq": 15,
            "station_code": "S1",
            "cleared_allergens": ["EGG"],
            "note": "会让严格验收 seq=30 新增缺少 EGG",
        },
    )
    assert blocked.status_code == 422
    detail = blocked.json()["detail"]
    assert detail["reason"] == "downstream_strict_acceptance_broken"
    assert detail["strict_acceptance_seq"] == 30
    # MILK is excluded: it was already missing before the backfill.
    assert detail["newly_missing_allergens"] == ["EGG"]
    assert pre_violation_client.get("/health").json()["current_version"] == 2


def test_own_strict_check_still_blocks_absent_allergen(strict_client):
    response = strict_client.post(
        "/api/acceptances",
        json={
            "expected_version": 1,
            "seq": 5,
            "station_code": "S2",
            "cleared_allergens": ["MILK"],
            "strict": True,
        },
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["error"] == "calculation_failed"
    assert detail["absent_allergens"] == ["MILK"]
    assert strict_client.get("/health").json()["current_version"] == 1


def test_cross_station_strict_chain_via_batch_transfer(strict_client):
    # Backfill at S1 (seq=15) clearing EGG propagates B-2 -> S2 and would
    # starve strict seq=60 at S2 which clears EGG.
    response = strict_client.post(
        "/api/acceptances",
        json={
            "expected_version": 1,
            "seq": 15,
            "station_code": "S1",
            "cleared_allergens": ["EGG"],
            "strict": False,
        },
    )
    # seq=40 clears MILK only, so it stays valid; but strict seq=60 loses EGG.
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["strict_acceptance_seq"] == 60
    assert detail["station_code"] == "S2"
    assert detail["newly_missing_allergens"] == ["EGG"]
    assert {v["seq"] for v in detail["strict_violations"]} == {60}
    assert strict_client.get("/health").json()["current_version"] == 1


# ---------------------------------------------------------------------------
# Legacy SQLite database: built with the OLD schema (no strict_flag column)
# and a supplement receipt carrying strict=true. Opening it must migrate the
# schema, recover the flag, and then enforce it on later backfills.
# ---------------------------------------------------------------------------
LEGACY_SCHEMA = """
CREATE TABLE allergen_def (
    code TEXT PRIMARY KEY, name TEXT NOT NULL, aliases_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE batch (
    batch_no TEXT PRIMARY KEY, product_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE batch_raw_allergen (
    batch_no TEXT NOT NULL, allergen_code TEXT NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_no, allergen_code)
);
CREATE TABLE label_item (
    id INTEGER PRIMARY KEY AUTOINCREMENT, batch_no TEXT NOT NULL, item_text TEXT NOT NULL,
    allergen_code TEXT, sort_order INTEGER NOT NULL DEFAULT 0,
    UNIQUE (batch_no, item_text)
);
CREATE TABLE event (
    seq INTEGER PRIMARY KEY,
    event_type TEXT NOT NULL CHECK (event_type IN ('process', 'acceptance')),
    batch_no TEXT, station_code TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'withdrawn')),
    note TEXT NOT NULL DEFAULT '', created_version INTEGER, withdrawn_version INTEGER
);
CREATE TABLE acceptance_allergen (
    seq INTEGER NOT NULL, allergen_code TEXT NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (seq, allergen_code)
);
CREATE TABLE event_state (
    seq INTEGER PRIMARY KEY, batch_no TEXT, station_code TEXT NOT NULL,
    batch_after_json TEXT, station_after_json TEXT NOT NULL, updated_version INTEGER NOT NULL
);
CREATE TABLE missing_label_item (
    version INTEGER NOT NULL, batch_no TEXT NOT NULL, allergen_code TEXT NOT NULL,
    last_process_seq INTEGER, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (version, batch_no, allergen_code)
);
CREATE TABLE acceptance_flow_item (
    version INTEGER NOT NULL, seq INTEGER NOT NULL, station_code TEXT NOT NULL,
    cleared_allergens_json TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (version, seq)
);
CREATE TABLE change_receipt (
    version INTEGER PRIMARY KEY, previous_version INTEGER NOT NULL, change_kind TEXT NOT NULL,
    target_seq INTEGER, expected_version INTEGER, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    request_json TEXT NOT NULL DEFAULT '{}', receipt_json TEXT NOT NULL
);
CREATE TABLE app_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1), current_version INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def _build_legacy_db(path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(LEGACY_SCHEMA)
        conn.executemany(
            "INSERT INTO allergen_def(code, name, aliases_json) VALUES (?, ?, '[]')",
            [("MILK", "乳"), ("EGG", "蛋")],
        )
        conn.execute("INSERT INTO batch(batch_no, product_name) VALUES ('B-1', '餐包')")
        conn.execute(
            "INSERT INTO batch_raw_allergen(batch_no, allergen_code, sort_order) "
            "VALUES ('B-1', 'MILK', 0)"
        )
        conn.execute(
            "INSERT INTO label_item(batch_no, item_text, allergen_code, sort_order) "
            "VALUES ('B-1', '牛乳', 'MILK', 0)"
        )
        # 10 process -> S1 {MILK}; 40 strict acceptance clears MILK (created
        # via a strict supplement in the legacy app version).
        conn.execute(
            "INSERT INTO event(seq, event_type, batch_no, station_code, status, note, created_version) "
            "VALUES (10, 'process', 'B-1', 'S1', 'active', '', NULL)"
        )
        conn.execute(
            "INSERT INTO event(seq, event_type, batch_no, station_code, status, note, created_version) "
            "VALUES (40, 'acceptance', NULL, 'S1', 'active', '严格验收', 2)"
        )
        conn.execute(
            "INSERT INTO acceptance_allergen(seq, allergen_code, sort_order) VALUES (40, 'MILK', 0)"
        )
        conn.execute(
            "INSERT INTO event_state(seq, batch_no, station_code, batch_after_json, "
            "station_after_json, updated_version) VALUES (10, 'B-1', 'S1', '[\"MILK\"]', '[\"MILK\"]', 2)"
        )
        conn.execute(
            "INSERT INTO event_state(seq, batch_no, station_code, batch_after_json, "
            "station_after_json, updated_version) VALUES (40, NULL, 'S1', NULL, '[]', 2)"
        )
        conn.execute(
            "INSERT INTO acceptance_flow_item(version, seq, station_code, cleared_allergens_json, note) "
            "VALUES (2, 40, 'S1', '[\"MILK\"]', '严格验收')"
        )
        # Version 1 import receipt and version 2 strict supplement receipt.
        conn.execute(
            "INSERT INTO change_receipt(version, previous_version, change_kind, target_seq, "
            "expected_version, request_json, receipt_json) VALUES "
            "(1, 0, 'import', NULL, NULL, '{}', '{}')"
        )
        strict_request = json.dumps(
            {
                "expected_version": 1,
                "seq": 40,
                "station_code": "S1",
                "cleared_allergens": ["MILK"],
                "strict": True,
            },
            ensure_ascii=False,
        )
        conn.execute(
            "INSERT INTO change_receipt(version, previous_version, change_kind, target_seq, "
            "expected_version, request_json, receipt_json) VALUES "
            "(2, 1, 'supplement', 40, 1, ?, '{}')",
            (strict_request,),
        )
        conn.execute("INSERT INTO app_meta(id, current_version) VALUES (1, 2)")
        conn.commit()
    finally:
        conn.close()


def test_legacy_sqlite_strict_flag_recovered_and_enforced(tmp_path, monkeypatch):
    db_path = tmp_path / "legacy.db"
    _build_legacy_db(db_path)

    # Opening with the new code migrates the schema in place.
    conn = database.connect(db_path)
    try:
        database.init_db(conn)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(event)")}
        assert "strict_flag" in columns
        flag = conn.execute("SELECT strict_flag FROM event WHERE seq = 40").fetchone()[0]
        assert flag == 1
        flow_flag = conn.execute(
            "SELECT strict_flag FROM acceptance_flow_item WHERE seq = 40 AND version = 2"
        ).fetchone()[0]
        assert flow_flag == 1
    finally:
        conn.close()

    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "SEED_ON_STARTUP", False)
    with TestClient(app) as client:
        assert client.get("/health").json()["current_version"] == 2
        # Backfill seq=15 at S1 clearing MILK starves the recovered strict
        # acceptance seq=40 -> 422 rollback, version stays at 2.
        blocked = client.post(
            "/api/acceptances",
            json={
                "expected_version": 2,
                "seq": 15,
                "station_code": "S1",
                "cleared_allergens": ["MILK"],
            },
        )
        assert blocked.status_code == 422
        detail = blocked.json()["detail"]
        assert detail["strict_acceptance_seq"] == 40
        assert detail["newly_missing_allergens"] == ["MILK"]
        assert client.get("/health").json()["current_version"] == 2

        # A benign backfill (clears nothing relevant) still commits normally.
        ok = client.post(
            "/api/acceptances",
            json={
                "expected_version": 2,
                "seq": 15,
                "station_code": "S1",
                "cleared_allergens": ["EGG"],
            },
        )
        assert ok.status_code == 201, ok.text
        assert ok.json()["version"] == 3
