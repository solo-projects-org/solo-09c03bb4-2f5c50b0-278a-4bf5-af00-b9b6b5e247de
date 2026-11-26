from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app import config, services
from app.main import app


def test_targeted_recompute_matches_full_recalculation(tmp_path, monkeypatch):
    db_path = tmp_path / "equivalence.db"
    monkeypatch.setattr(config, "DB_PATH", db_path)

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

        r1 = client.post(
            "/api/acceptances",
            json={
                "expected_version": 1,
                "seq": 15,
                "station_code": "S1",
                "cleared_allergens": ["MILK"],
            },
        )
        assert r1.status_code == 201

        # An acceptance on S2 between B-2602(seq30) and B-2603(seq40).
        r2 = client.post(
            "/api/acceptances",
            json={
                "expected_version": 2,
                "seq": 35,
                "station_code": "S2",
                "cleared_allergens": ["EGG"],
            },
        )
        assert r2.status_code == 201
        assert r2.json()["affected_seqs"] == [35, 40]

        r3 = client.post(
            "/api/acceptances/15/withdraw",
            json={"expected_version": 3},
        )
        assert r3.status_code == 200

    conn = services.connect(db_path)
    try:
        targeted = {
            row["seq"]: (row["batch_after_json"], row["station_after_json"])
            for row in conn.execute("SELECT * FROM event_state ORDER BY seq").fetchall()
        }

        conn.execute("BEGIN")
        services.recalculate_all_states(conn, 999)
        full = {
            row["seq"]: (row["batch_after_json"], row["station_after_json"])
            for row in conn.execute("SELECT * FROM event_state ORDER BY seq").fetchall()
        }
        conn.rollback()

        assert targeted == full

        # Explicit expected final cross-station result after withdrawing S1
        # cleaning while S2 seq35 still clears EGG only.
        assert json.loads(full[40][0]) == ["MILK", "SOY"]
        current = services.get_state(conn)
        assert {(x["batch_no"], x["allergen_code"]) for x in current["missing_items"]} == {
            ("B-2602", "MILK"),
            ("B-2603", "MILK"),
        }
    finally:
        conn.close()
