from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import config
from app.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "allergen-test.db"
    monkeypatch.setattr(config, "DB_PATH", db_path)
    with TestClient(app) as test_client:
        yield test_client


def keys(items):
    return {(item["batch_no"], item["allergen_code"]) for item in items}


def test_seed_initial_state_cross_station_contamination(client):
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["current_version"] == 1

    state = client.get("/api/state").json()
    assert state["version"] == 1
    assert keys(state["missing_items"]) == {
        ("B-2602", "MILK"),
        ("B-2603", "EGG"),
        ("B-2603", "MILK"),
    }

    events = client.get("/api/events").json()["events"]
    by_seq = {event["seq"]: event for event in events}
    assert [event["seq"] for event in events] == [10, 20, 30, 40, 50, 60]
    assert by_seq[20]["batch_allergens_after"] == ["EGG", "MILK"]
    assert by_seq[40]["batch_allergens_after"] == ["EGG", "MILK", "SOY"]
    assert by_seq[50]["batch_allergens_after"] == ["WHEAT"]


def test_supplement_then_withdraw_cross_station_and_version_guards(client):
    supplement_response = client.post(
        "/api/acceptances",
        json={
            "expected_version": 1,
            "seq": 15,
            "station_code": "S1",
            "cleared_allergens": ["MILK"],
            "note": "补录 S1 清洗验收",
        },
    )
    assert supplement_response.status_code == 201, supplement_response.text
    receipt = supplement_response.json()

    assert receipt["version"] == 2
    assert receipt["change_type"] == "supplement"
    assert receipt["affected_seqs"] == [15, 20, 30, 40, 60]
    assert receipt["recomputed_seqs"] == [15, 20, 30, 40, 60]
    # S3 seq=50 is not reachable by same-station or same-batch edges.
    assert receipt["skipped_process_seqs"] == [50]
    assert keys(receipt["added"]) == set()
    assert keys(receipt["resolved"]) == {
        ("B-2602", "MILK"),
        ("B-2603", "MILK"),
    }
    assert keys(receipt["missing_items"]) == {("B-2603", "EGG")}

    # Stale version must not publish another sequence or checklist version.
    stale = client.post(
        "/api/acceptances",
        json={
            "expected_version": 1,
            "seq": 16,
            "station_code": "S1",
            "cleared_allergens": ["MILK"],
        },
    )
    assert stale.status_code == 409
    detail = stale.json()["detail"]
    assert detail["error"] == "version_conflict"
    assert detail["current_version"] == 2
    assert detail["current"]["version"] == 2

    state_after_conflict = client.get("/api/state").json()
    assert state_after_conflict["version"] == 2
    assert all(item["seq"] != 16 for item in state_after_conflict["acceptance_flow"])

    # A failed calculation also leaves the current published version intact.
    failed = client.post(
        "/api/acceptances",
        json={
            "expected_version": 2,
            "seq": 99,
            "station_code": "S1",
            "cleared_allergens": ["WHEAT"],
            "strict": True,
        },
    )
    assert failed.status_code == 422
    assert failed.json()["detail"]["error"] == "calculation_failed"
    assert failed.json()["detail"]["current"]["version"] == 2
    assert client.get("/api/state").json()["version"] == 2

    # Withdraw the cross-station cleaning using the seen version 2.
    withdraw_response = client.post(
        "/api/acceptances/15/withdraw",
        json={"expected_version": 2, "reason": "录入错误"},
    )
    assert withdraw_response.status_code == 200, withdraw_response.text
    withdrawn = withdraw_response.json()
    assert withdrawn["version"] == 3
    assert withdrawn["change_type"] == "withdraw"
    assert withdrawn["affected_seqs"] == [20, 30, 40, 60]
    assert withdrawn["skipped_process_seqs"] == [50]
    assert keys(withdrawn["added"]) == {
        ("B-2602", "MILK"),
        ("B-2603", "MILK"),
    }
    assert keys(withdrawn["resolved"]) == set()
    assert keys(withdrawn["missing_items"]) == {
        ("B-2602", "MILK"),
        ("B-2603", "EGG"),
        ("B-2603", "MILK"),
    }

    events = client.get("/api/events").json()["events"]
    target = next(event for event in events if event["seq"] == 15)
    assert target["status"] == "withdrawn"
    by_seq = {event["seq"]: event for event in events}
    assert by_seq[40]["batch_allergens_after"] == ["EGG", "MILK", "SOY"]

    stale_withdraw = client.post(
        "/api/acceptances/15/withdraw",
        json={"expected_version": 2},
    )
    assert stale_withdraw.status_code == 409
    assert stale_withdraw.json()["detail"]["current_version"] == 3

    # Published snapshots remain available for audit and stale clients.
    snapshot_v1 = client.get("/api/state?version=1").json()
    snapshot_v2 = client.get("/api/state?version=2").json()
    assert snapshot_v1["version"] == 1
    assert [item["seq"] for item in snapshot_v1["acceptance_flow"]] == [60]
    assert keys(snapshot_v1["missing_items"]) == {
        ("B-2602", "MILK"),
        ("B-2603", "EGG"),
        ("B-2603", "MILK"),
    }
    assert snapshot_v2["version"] == 2
    assert [item["seq"] for item in snapshot_v2["acceptance_flow"]] == [15, 60]
    assert keys(snapshot_v2["missing_items"]) == {("B-2603", "EGG")}


def test_rest_delete_with_query_version(client):
    created = client.post(
        "/api/acceptances",
        json={
            "expected_version": 1,
            "seq": 18,
            "station_code": "S3",
            "cleared_allergens": ["WHEAT"],
        },
    )
    assert created.status_code == 201
    deleted = client.delete("/api/acceptances/18?expected_version=2&reason=rest")
    assert deleted.status_code == 200
    assert deleted.json()["version"] == 3
    assert deleted.json()["target_seq"] == 18
