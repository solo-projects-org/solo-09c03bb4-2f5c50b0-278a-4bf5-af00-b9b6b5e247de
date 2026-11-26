from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from . import config
from .database import connect, init_db
from .domain import (
    acceptance_transition,
    diff_missing_entries,
    missing_allergens_for_batch,
    process_transition,
)
from .importer import import_dataset, load_dataset

logger = logging.getLogger("factory_allergen")


class ServiceError(Exception):
    def __init__(
        self,
        message: str,
        *,
        code: str = "bad_request",
        status_code: int = 400,
        details: dict[str, Any] | None = None,
        current_state: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details or {}
        self.current_state = current_state

    def to_detail(self) -> dict[str, Any]:
        detail: dict[str, Any] = {
            "error": self.code,
            "message": self.message,
            **self.details,
        }
        if self.current_state is not None:
            detail["current"] = self.current_state
        return detail


class NotFoundError(ServiceError):
    def __init__(self, message: str, **kwargs: Any) -> None:
        super().__init__(message, code="not_found", status_code=404, **kwargs)


class VersionConflictError(ServiceError):
    def __init__(self, message: str, **kwargs: Any) -> None:
        super().__init__(message, code="version_conflict", status_code=409, **kwargs)


class CalculationError(ServiceError):
    def __init__(self, message: str, **kwargs: Any) -> None:
        super().__init__(message, code="calculation_failed", status_code=422, **kwargs)


# ---------------------------------------------------------------------------
# Serialization / reads
# ---------------------------------------------------------------------------


def _loads_set(value: str | None) -> set[str]:
    if not value:
        return set()
    return set(json.loads(value))


def allergen_obj(conn: sqlite3.Connection, code: str) -> dict[str, Any]:
    row = conn.execute("SELECT code, name, aliases_json FROM allergen_def WHERE code = ?", (code,)).fetchone()
    if row is None:
        return {"code": code, "name": code, "aliases": []}
    return {
        "code": row["code"],
        "name": row["name"],
        "aliases": json.loads(row["aliases_json"] or "[]"),
    }


def _label_items_for_batch(conn: sqlite3.Connection, batch_no: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT item_text, allergen_code, sort_order FROM label_item "
        "WHERE batch_no = ? ORDER BY sort_order, id",
        (batch_no,),
    ).fetchall()
    return [
        {"text": r["item_text"], "allergen_code": r["allergen_code"]}
        for r in rows
    ]


def acceptance_flow_for_version(conn: sqlite3.Connection, version: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM acceptance_flow_item WHERE version = ? ORDER BY seq",
        (version,),
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        codes = json.loads(row["cleared_allergens_json"] or "[]")
        result.append(
            {
                "seq": row["seq"],
                "station_code": row["station_code"],
                "cleared_allergens": codes,
                "allergen_details": [allergen_obj(conn, code) for code in codes],
                "note": row["note"],
                "strict": bool(row["strict_flag"]),
            }
        )
    return result


def missing_for_version(conn: sqlite3.Connection, version: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT m.batch_no, m.allergen_code, m.last_process_seq,
               b.product_name
        FROM missing_label_item m
        LEFT JOIN batch b ON b.batch_no = m.batch_no
        WHERE m.version = ?
        ORDER BY m.batch_no, m.allergen_code
        """,
        (version,),
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        result.append(
            {
                "batch_no": row["batch_no"],
                "product_name": row["product_name"] or "",
                "allergen_code": row["allergen_code"],
                "allergen_name": allergen_obj(conn, row["allergen_code"])["name"],
                "last_process_seq": row["last_process_seq"],
                "label_items": _label_items_for_batch(conn, row["batch_no"]),
            }
        )
    return result


def get_current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT current_version FROM app_meta WHERE id = 1").fetchone()
    if row is None:
        raise ServiceError("数据库尚未初始化", code="not_initialized", status_code=503)
    return int(row["current_version"])


def get_state(conn: sqlite3.Connection, version: int | None = None) -> dict[str, Any]:
    current = get_current_version(conn)
    requested = current if version is None else int(version)
    if requested < 1 or requested > current:
        raise NotFoundError(f"版号 {requested} 不存在；当前版号为 {current}")

    receipt_row = conn.execute(
        "SELECT created_at, change_kind, target_seq FROM change_receipt WHERE version = ?",
        (requested,),
    ).fetchone()
    flow = acceptance_flow_for_version(conn, requested)
    missing = missing_for_version(conn, requested)
    return {
        "version": requested,
        "current_version": current,
        "is_current": requested == current,
        "created_at": receipt_row["created_at"] if receipt_row else None,
        "change_kind": receipt_row["change_kind"] if receipt_row else None,
        "target_seq": receipt_row["target_seq"] if receipt_row else None,
        "acceptance_flow": flow,
        # Convenience alias for API consumers looking for acceptances.
        "acceptances": flow,
        "missing_items": missing,
        "missing_count": len(missing),
        "acceptance_count": len(flow),
    }


def list_events(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM event ORDER BY seq").fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        codes = [
            r["allergen_code"]
            for r in conn.execute(
                "SELECT allergen_code FROM acceptance_allergen WHERE seq = ? ORDER BY sort_order",
                (row["seq"],),
            ).fetchall()
        ]
        state = conn.execute("SELECT * FROM event_state WHERE seq = ?", (row["seq"],)).fetchone()
        result.append(
            {
                "seq": row["seq"],
                "event_type": row["event_type"],
                "batch_no": row["batch_no"],
                "station_code": row["station_code"],
                "status": row["status"],
                "note": row["note"],
                "strict": bool(row["strict_flag"]) if row["event_type"] == "acceptance" else False,
                "created_version": row["created_version"],
                "withdrawn_version": row["withdrawn_version"],
                "cleared_allergens": codes,
                "batch_allergens_after": _loads_set(state["batch_after_json"]) if state and state["batch_after_json"] else (None if row["event_type"] == "acceptance" else set()),
                "station_allergens_after": _loads_set(state["station_after_json"]) if state else set(),
            }
        )
    # JSON cannot serialize sets; convert at boundary.
    for event in result:
        if isinstance(event["batch_allergens_after"], set):
            event["batch_allergens_after"] = sorted(event["batch_allergens_after"])
        if isinstance(event["station_allergens_after"], set):
            event["station_allergens_after"] = sorted(event["station_allergens_after"])
    return result


def list_batches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    current_version = get_current_version(conn)
    current_missing = missing_for_version(conn, current_version)
    missing_by_batch: dict[str, list[dict[str, Any]]] = {}
    for item in current_missing:
        missing_by_batch.setdefault(item["batch_no"], []).append(item)

    batches = conn.execute("SELECT * FROM batch ORDER BY batch_no").fetchall()
    result: list[dict[str, Any]] = []
    for batch in batches:
        raw = [
            r["allergen_code"]
            for r in conn.execute(
                "SELECT allergen_code FROM batch_raw_allergen "
                "WHERE batch_no = ? ORDER BY sort_order",
                (batch["batch_no"],),
            ).fetchall()
        ]
        last = conn.execute(
            """
            SELECT e.seq, es.batch_after_json
            FROM event e
            JOIN event_state es ON es.seq = e.seq
            WHERE e.batch_no = ? AND e.event_type = 'process' AND e.status = 'active'
            ORDER BY e.seq DESC
            LIMIT 1
            """,
            (batch["batch_no"],),
        ).fetchone()
        result_allergens = sorted(_loads_set(last["batch_after_json"])) if last else raw
        result.append(
            {
                "batch_no": batch["batch_no"],
                "product_name": batch["product_name"],
                "raw_allergens": raw,
                "label_items": _label_items_for_batch(conn, batch["batch_no"]),
                "last_process_seq": last["seq"] if last else None,
                "result_allergens": result_allergens,
                "missing_items": missing_by_batch.get(batch["batch_no"], []),
            }
        )
    return result


def list_versions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT version, previous_version, change_kind, target_seq, "
        "expected_version, created_at, receipt_json "
        "FROM change_receipt ORDER BY version DESC"
    ).fetchall()
    result = []
    for row in rows:
        receipt = json.loads(row["receipt_json"])
        result.append(
            {
                "version": row["version"],
                "previous_version": row["previous_version"],
                "change_kind": row["change_kind"],
                "target_seq": row["target_seq"],
                "expected_version": row["expected_version"],
                "created_at": row["created_at"],
                "added_count": len(receipt.get("added", [])),
                "resolved_count": len(receipt.get("resolved", [])),
                "affected_seqs": receipt.get("affected_seqs", []),
            }
        )
    return result


def get_version_receipt(conn: sqlite3.Connection, version: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM change_receipt WHERE version = ?", (version,)).fetchone()
    if row is None:
        raise NotFoundError(f"版号 {version} 不存在")
    receipt = json.loads(row["receipt_json"])
    request = json.loads(row["request_json"] or "{}")
    return {
        "version": row["version"],
        "previous_version": row["previous_version"],
        "change_kind": row["change_kind"],
        "target_seq": row["target_seq"],
        "expected_version": row["expected_version"],
        "created_at": row["created_at"],
        "request": request,
        "receipt": receipt,
    }


# ---------------------------------------------------------------------------
# Calculation
# ---------------------------------------------------------------------------


def _allergen_defs(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT code, name, aliases_json FROM allergen_def").fetchall()]


def _raw_allergen_map(conn: sqlite3.Connection) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    rows = conn.execute("SELECT batch_no, allergen_code FROM batch_raw_allergen").fetchall()
    for row in rows:
        result.setdefault(row["batch_no"], set()).add(row["allergen_code"])
    # Ensure every batch has an entry even with no raw allergens.
    for row in conn.execute("SELECT batch_no FROM batch").fetchall():
        result.setdefault(row["batch_no"], set())
    return result


def _cleared_allergens(conn: sqlite3.Connection, seq: int) -> set[str]:
    return {
        r["allergen_code"]
        for r in conn.execute(
            "SELECT allergen_code FROM acceptance_allergen WHERE seq = ?", (seq,)
        ).fetchall()
    }


def _upsert_event_state(
    conn: sqlite3.Connection,
    *,
    seq: int,
    batch_no: str | None,
    station_code: str,
    batch_after: set[str] | None,
    station_after: set[str],
    version: int,
) -> None:
    conn.execute(
        """
        INSERT INTO event_state(
            seq, batch_no, station_code, batch_after_json,
            station_after_json, updated_version
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(seq) DO UPDATE SET
            batch_no = excluded.batch_no,
            station_code = excluded.station_code,
            batch_after_json = excluded.batch_after_json,
            station_after_json = excluded.station_after_json,
            updated_version = excluded.updated_version
        """,
        (
            seq,
            batch_no,
            station_code,
            json.dumps(sorted(batch_after), ensure_ascii=False) if batch_after is not None else None,
            json.dumps(sorted(station_after), ensure_ascii=False),
            version,
        ),
    )


def recalculate_all_states(conn: sqlite3.Connection, version: int) -> None:
    """Full reference calculation, also used for initial import."""
    conn.execute("DELETE FROM event_state")
    raw_map = _raw_allergen_map(conn)
    batch_states: dict[str, set[str]] = {b: set(codes) for b, codes in raw_map.items()}
    station_states: dict[str, set[str]] = {}

    events = conn.execute(
        "SELECT * FROM event WHERE status = 'active' ORDER BY seq"
    ).fetchall()
    for event in events:
        seq = event["seq"]
        station = event["station_code"]
        if event["event_type"] == "process":
            batch_no = event["batch_no"]
            before_batch = batch_states.get(batch_no, set(raw_map.get(batch_no, set())))
            before_station = station_states.get(station, set())
            after = process_transition(before_batch, before_station)
            batch_states[batch_no] = after
            station_states[station] = after
            _upsert_event_state(
                conn,
                seq=seq,
                batch_no=batch_no,
                station_code=station,
                batch_after=after,
                station_after=after,
                version=version,
            )
        else:
            cleared = _cleared_allergens(conn, seq)
            after = acceptance_transition(station_states.get(station, set()), cleared)
            station_states[station] = after
            _upsert_event_state(
                conn,
                seq=seq,
                batch_no=None,
                station_code=station,
                batch_after=None,
                station_after=after,
                version=version,
            )


def calculate_current_missing(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    defs = _allergen_defs(conn)
    raw_map = _raw_allergen_map(conn)
    batches = conn.execute("SELECT batch_no, product_name FROM batch ORDER BY batch_no").fetchall()
    result: list[dict[str, Any]] = []

    for batch in batches:
        batch_no = batch["batch_no"]
        label_rows = conn.execute(
            "SELECT item_text AS text, allergen_code FROM label_item WHERE batch_no = ? ORDER BY sort_order, id",
            (batch_no,),
        ).fetchall()
        label_items = [dict(r) for r in label_rows]

        last = conn.execute(
            """
            SELECT e.seq AS seq, es.batch_after_json AS batch_after_json
            FROM event e
            LEFT JOIN event_state es ON es.seq = e.seq
            WHERE e.batch_no = ?
              AND e.event_type = 'process'
              AND e.status = 'active'
            ORDER BY e.seq DESC
            LIMIT 1
            """,
            (batch_no,),
        ).fetchone()

        if last is None:
            result_allergens = set(raw_map.get(batch_no, set()))
            last_seq = None
        else:
            if last["batch_after_json"] is None:
                raise CalculationError(
                    f"最后一道加工流水 {last['seq']} 缺少核算状态",
                    details={"batch_no": batch_no, "seq": last["seq"]},
                )
            result_allergens = _loads_set(last["batch_after_json"])
            last_seq = last["seq"]

        for code in missing_allergens_for_batch(result_allergens, label_items, defs):
            result.append(
                {
                    "batch_no": batch_no,
                    "product_name": batch["product_name"] or "",
                    "allergen_code": code,
                    "allergen_name": allergen_obj(conn, code)["name"],
                    "last_process_seq": last_seq,
                    "label_items": label_items,
                }
            )
    return result


def write_missing_snapshot(
    conn: sqlite3.Connection, version: int, missing: list[dict[str, Any]]
) -> None:
    for item in missing:
        conn.execute(
            """
            INSERT INTO missing_label_item(
                version, batch_no, allergen_code, last_process_seq
            ) VALUES (?, ?, ?, ?)
            """,
            (
                version,
                item["batch_no"],
                item["allergen_code"],
                item.get("last_process_seq"),
            ),
        )


def write_acceptance_flow_snapshot(conn: sqlite3.Connection, version: int) -> None:
    rows = conn.execute(
        "SELECT seq, station_code, note, strict_flag FROM event "
        "WHERE event_type = 'acceptance' AND status = 'active' ORDER BY seq"
    ).fetchall()
    for row in rows:
        codes = sorted(_cleared_allergens(conn, row["seq"]))
        conn.execute(
            """
            INSERT INTO acceptance_flow_item(
                version, seq, station_code, cleared_allergens_json, note, strict_flag
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                version,
                row["seq"],
                row["station_code"],
                json.dumps(codes, ensure_ascii=False),
                row["note"],
                int(row["strict_flag"]),
            ),
        )


# ---------------------------------------------------------------------------
# Targeted recomputation
# ---------------------------------------------------------------------------


def _next_active_station_seq(
    conn: sqlite3.Connection, station: str, after_seq: int
) -> int | None:
    row = conn.execute(
        """
        SELECT seq FROM event
        WHERE station_code = ? AND seq > ? AND status = 'active'
        ORDER BY seq ASC LIMIT 1
        """,
        (station, after_seq),
    ).fetchone()
    return int(row["seq"]) if row else None


def _next_active_batch_seq(
    conn: sqlite3.Connection, batch_no: str, after_seq: int
) -> int | None:
    row = conn.execute(
        """
        SELECT seq FROM event
        WHERE batch_no = ? AND event_type = 'process'
          AND status = 'active' AND seq > ?
        ORDER BY seq ASC LIMIT 1
        """,
        (batch_no, after_seq),
    ).fetchone()
    return int(row["seq"]) if row else None


def collect_affected_seqs(
    conn: sqlite3.Connection, target_seq: int, change_kind: str
) -> list[int]:
    """
    Follow the two only channels that can carry contamination:
    next active record at the same station, and next process of same batch.
    Other process records are not enqueued.
    """
    initial: list[int] = []
    if change_kind == "supplement":
        initial = [target_seq]
    elif change_kind == "withdraw":
        target = conn.execute("SELECT station_code FROM event WHERE seq = ?", (target_seq,)).fetchone()
        if target is None:
            raise NotFoundError(f"验收流水 {target_seq} 不存在")
        nxt = _next_active_station_seq(conn, target["station_code"], target_seq)
        if nxt is not None:
            initial = [nxt]
    else:
        raise ServiceError(f"未知变更类型 {change_kind}")

    seen: set[int] = set()
    stack = list(initial)
    while stack:
        seq = int(stack.pop())
        if seq in seen:
            continue
        event = conn.execute(
            "SELECT * FROM event WHERE seq = ? AND status = 'active'", (seq,)
        ).fetchone()
        if event is None:
            continue
        seen.add(seq)

        station_next = _next_active_station_seq(conn, event["station_code"], seq)
        if station_next is not None and station_next not in seen:
            stack.append(station_next)

        if event["event_type"] == "process" and event["batch_no"]:
            batch_next = _next_active_batch_seq(conn, event["batch_no"], seq)
            if batch_next is not None and batch_next not in seen:
                stack.append(batch_next)

    return sorted(seen)


def _previous_station_state(
    conn: sqlite3.Connection,
    station: str,
    before_seq: int,
    *,
    exclude_seq: int | None = None,
) -> set[str]:
    row = conn.execute(
        """
        SELECT e.seq AS seq, es.station_after_json AS json
        FROM event e
        LEFT JOIN event_state es ON es.seq = e.seq
        WHERE e.station_code = ? AND e.seq < ? AND e.status = 'active'
          AND (? IS NULL OR e.seq != ?)
        ORDER BY e.seq DESC
        LIMIT 1
        """,
        (station, before_seq, exclude_seq, exclude_seq),
    ).fetchone()
    if row is None:
        return set()
    if row["json"] is None:
        raise CalculationError(
            f"同工位前序流水 {row['seq']} 缺少核算状态",
            details={"station_code": station, "seq": row["seq"]},
        )
    return _loads_set(row["json"])


def _previous_batch_state(conn: sqlite3.Connection, batch_no: str, before_seq: int) -> set[str]:
    row = conn.execute(
        """
        SELECT e.seq AS seq, es.batch_after_json AS json
        FROM event e
        LEFT JOIN event_state es ON es.seq = e.seq
        WHERE e.batch_no = ? AND e.event_type = 'process'
          AND e.seq < ? AND e.status = 'active'
        ORDER BY e.seq DESC
        LIMIT 1
        """,
        (batch_no, before_seq),
    ).fetchone()
    if row is None:
        return _raw_allergen_map(conn).get(batch_no, set())
    if row["json"] is None:
        raise CalculationError(
            f"同批次前序加工流水 {row['seq']} 缺少核算状态",
            details={"batch_no": batch_no, "seq": row["seq"]},
        )
    return _loads_set(row["json"])


def recompute_affected_states(
    conn: sqlite3.Connection, affected_seqs: list[int], version: int
) -> None:
    for seq in sorted(affected_seqs):
        event = conn.execute(
            "SELECT * FROM event WHERE seq = ? AND status = 'active'", (seq,)
        ).fetchone()
        if event is None:
            continue
        station_before = _previous_station_state(conn, event["station_code"], seq)

        if event["event_type"] == "process":
            batch_no = event["batch_no"]
            batch_before = _previous_batch_state(conn, batch_no, seq)
            after = process_transition(batch_before, station_before)
            _upsert_event_state(
                conn,
                seq=seq,
                batch_no=batch_no,
                station_code=event["station_code"],
                batch_after=after,
                station_after=after,
                version=version,
            )
        else:
            cleared = _cleared_allergens(conn, seq)
            after = acceptance_transition(station_before, cleared)
            _upsert_event_state(
                conn,
                seq=seq,
                batch_no=None,
                station_code=event["station_code"],
                batch_after=None,
                station_after=after,
                version=version,
            )


def skipped_process_seqs(
    conn: sqlite3.Connection, target_seq: int, affected_seqs: list[int]
) -> list[int]:
    affected = set(affected_seqs)
    rows = conn.execute(
        """
        SELECT seq FROM event
        WHERE event_type = 'process' AND status = 'active' AND seq > ?
        ORDER BY seq
        """,
        (target_seq,),
    ).fetchall()
    return [int(r["seq"]) for r in rows if int(r["seq"]) not in affected]


def capture_strict_pre_states(
    conn: sqlite3.Connection,
    *,
    new_seq: int,
    station_code: str,
    affected_seqs: list[int],
) -> dict[int, set[str]]:
    """Station residue immediately before each affected strict acceptance.

    Must be called *before* the new acceptance is inserted/recomputed: it
    captures the residue under the current published version so that later
    checks can distinguish allergens the earlier backfill actually removed
    from allergens the strict acceptance was already missing.
    """
    affected = set(affected_seqs)
    rows = conn.execute(
        """
        SELECT seq, station_code FROM event
        WHERE event_type = 'acceptance'
          AND status = 'active'
          AND strict_flag = 1
          AND seq > ?
        ORDER BY seq
        """,
        (new_seq,),
    ).fetchall()
    pre_states: dict[int, set[str]] = {}
    for row in rows:
        if int(row["seq"]) not in affected:
            continue
        # The newly backfilled row is already in event at this point but has
        # no event_state yet and is not part of the old published calculation,
        # so it must be excluded when reading the old predecessor state.
        pre_states[int(row["seq"])] = _previous_station_state(
            conn, row["station_code"], int(row["seq"]), exclude_seq=new_seq
        )
    return pre_states


def strict_acceptance_violations(
    conn: sqlite3.Connection,
    *,
    new_seq: int,
    affected_seqs: list[int],
    previous_pre_states: dict[int, set[str]],
) -> list[dict[str, Any]]:
    """Strict acceptances newly broken by the backfilled acceptance.

    For each later strict acceptance reached by the targeted recomputation,
    compare the station residue immediately before it before and after the
    backfill. Only allergens it explicitly clears that are present in the
    old residue but absent in the new one are reported ("newly missing").
    Allergens it was already missing are not part of a violation.
    """
    affected = set(affected_seqs)
    rows = conn.execute(
        """
        SELECT seq, station_code FROM event
        WHERE event_type = 'acceptance'
          AND status = 'active'
          AND strict_flag = 1
          AND seq > ?
        ORDER BY seq
        """,
        (new_seq,),
    ).fetchall()
    violations: list[dict[str, Any]] = []
    for row in rows:
        seq = int(row["seq"])
        if seq not in affected or seq not in previous_pre_states:
            continue
        before = previous_pre_states[seq]
        after = _previous_station_state(conn, row["station_code"], seq)
        cleared = _cleared_allergens(conn, seq)
        newly_missing = sorted(cleared & (before - after))
        if newly_missing:
            violations.append(
                {
                    "seq": seq,
                    "station_code": row["station_code"],
                    "newly_missing_allergens": newly_missing,
                    "cleared_allergens": sorted(cleared),
                    "present_before_backfill": sorted(before),
                    "present_after_backfill": sorted(after),
                }
            )
    return violations


# ---------------------------------------------------------------------------
# Version publication and changes
# ---------------------------------------------------------------------------


def _publish_version_snapshots(
    conn: sqlite3.Connection, version: int, missing: list[dict[str, Any]]
) -> None:
    write_missing_snapshot(conn, version, missing)
    write_acceptance_flow_snapshot(conn, version)


def _insert_receipt_and_meta(
    conn: sqlite3.Connection,
    *,
    version: int,
    previous_version: int,
    change_kind: str,
    target_seq: int | None,
    expected_version: int | None,
    request_data: dict[str, Any],
    receipt: dict[str, Any],
) -> None:
    conn.execute(
        """
        INSERT INTO change_receipt(
            version, previous_version, change_kind, target_seq,
            expected_version, request_json, receipt_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            version,
            previous_version,
            change_kind,
            target_seq,
            expected_version,
            json.dumps(request_data, ensure_ascii=False, default=list),
            json.dumps(receipt, ensure_ascii=False, default=list),
        ),
    )
    if previous_version == 0:
        conn.execute(
            "INSERT INTO app_meta(id, current_version) VALUES (1, ?)",
            (version,),
        )
    else:
        conn.execute(
            "UPDATE app_meta SET current_version = ?, updated_at = CURRENT_TIMESTAMP WHERE id = 1",
            (version,),
        )


def _safe_state(conn: sqlite3.Connection) -> dict[str, Any] | None:
    try:
        return get_state(conn)
    except Exception:  # noqa: BLE001 - error path must not mask original error
        logger.exception("读取现行版号快照失败")
        return None


def _response_from_state(state: dict[str, Any], receipt: dict[str, Any]) -> dict[str, Any]:
    return {
        **receipt,
        "version": state["version"],
        "current_version": state["current_version"],
        "acceptance_flow": state["acceptance_flow"],
        "acceptances": state["acceptances"],
        "missing_items": state["missing_items"],
        "missing_count": state["missing_count"],
        "acceptance_count": state["acceptance_count"],
    }


def supplement_acceptance(
    *,
    expected_version: int,
    seq: int,
    station_code: str,
    cleared_allergens: list[str],
    note: str = "",
    strict: bool = False,
) -> dict[str, Any]:
    from .importer import ensure_allergen  # local to avoid circular module concerns

    station_code = station_code.strip()
    if not station_code:
        raise ServiceError("station_code/工位不能为空", code="invalid_station")
    if seq <= 0:
        raise ServiceError("seq/流水号必须为正整数", code="invalid_seq")

    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = get_current_version(conn)
        current_state = get_state(conn, current)
        if int(expected_version) != current:
            raise VersionConflictError(
                f"版号已过期：请求基于 {expected_version}，现行版号为 {current}",
                details={"expected_version": int(expected_version), "current_version": current},
                current_state=current_state,
            )

        if conn.execute("SELECT 1 FROM event WHERE seq = ?", (seq,)).fetchone():
            raise ServiceError(
                f"全厂流水号 {seq} 已存在，不能重复补录",
                code="seq_conflict",
                status_code=409,
                details={"seq": seq, "current_version": current},
                current_state=current_state,
            )

        new_version = current + 1
        codes: list[str] = []
        for raw_code in cleared_allergens:
            code = ensure_allergen(conn, raw_code)
            if code not in codes:
                codes.append(code)

        # Own strict check runs before inserting the new row: the "previous
        # station state" query must not see the backfilled acceptance itself.
        if strict:
            present = _previous_station_state(conn, station_code, seq)
            absent = sorted(set(codes) - present)
            if absent:
                raise CalculationError(
                    "严格核算失败：验收列明的过敏原在验收前不在该工位残留中",
                    details={
                        "seq": seq,
                        "station_code": station_code,
                        "absent_allergens": absent,
                        "present_allergens": sorted(present),
                    },
                )

        conn.execute(
            """
            INSERT INTO event(
                seq, event_type, batch_no, station_code, status,
                note, strict_flag, created_version
            ) VALUES (?, 'acceptance', NULL, ?, 'active', ?, ?, ?)
            """,
            (seq, station_code, note, 1 if strict else 0, new_version),
        )
        for order, code in enumerate(codes):
            conn.execute(
                "INSERT INTO acceptance_allergen(seq, allergen_code, sort_order) VALUES (?, ?, ?)",
                (seq, code, order),
            )

        affected = collect_affected_seqs(conn, seq, "supplement")

        # Snapshot the pre-acceptance residue of every later strict acceptance
        # reached by the targeted recomputation, while event_state still holds
        # the current published version.
        strict_pre_states = capture_strict_pre_states(
            conn,
            new_seq=seq,
            station_code=station_code,
            affected_seqs=affected,
        )

        recompute_affected_states(conn, affected, new_version)

        # Later strict acceptances must still find every allergen they list in
        # the residue immediately before them. Only allergens removed by this
        # backfill count; items the strict acceptance was already missing are
        # pre-existing and do not block the change.
        violations = strict_acceptance_violations(
            conn,
            new_seq=seq,
            affected_seqs=affected,
            previous_pre_states=strict_pre_states,
        )
        if violations:
            first = violations[0]
            raise CalculationError(
                "严格核算失败：补录会使后续严格验收缺少其列明要清除的过敏原，已退回本次补录",
                details={
                    "reason": "downstream_strict_acceptance_broken",
                    "blocked_seq": seq,
                    "strict_acceptance_seq": first["seq"],
                    "station_code": first["station_code"],
                    "newly_missing_allergens": first["newly_missing_allergens"],
                    "strict_violations": violations,
                },
            )

        old_entries = missing_for_version(conn, current)
        new_missing = calculate_current_missing(conn)
        added, resolved = diff_missing_entries(old_entries, new_missing)

        _publish_version_snapshots(conn, new_version, new_missing)
        skipped = skipped_process_seqs(conn, seq, affected)

        receipt = {
            "status": "committed",
            "change_type": "supplement",
            "previous_version": current,
            "target_seq": seq,
            "affected_seqs": affected,
            "recomputed_seqs": affected,
            "skipped_process_seqs": skipped,
            "added": added,
            "resolved": resolved,
            "added_count": len(added),
            "resolved_count": len(resolved),
        }
        request_data = {
            "expected_version": expected_version,
            "seq": seq,
            "station_code": station_code,
            "cleared_allergens": codes,
            "note": note,
            "strict": strict,
        }
        _insert_receipt_and_meta(
            conn,
            version=new_version,
            previous_version=current,
            change_kind="supplement",
            target_seq=seq,
            expected_version=expected_version,
            request_data=request_data,
            receipt=receipt,
        )
        new_state = get_state(conn, new_version)
        conn.execute("COMMIT")
        return _response_from_state(new_state, receipt)
    except ServiceError as exc:
        conn.execute("ROLLBACK")
        if exc.current_state is None:
            exc.current_state = _safe_state(conn)
        raise
    except Exception as exc:  # noqa: BLE001 - publish failure must leave old version
        logger.exception("补录验收核算失败")
        conn.execute("ROLLBACK")
        state = _safe_state(conn)
        raise CalculationError(
            f"补录核算失败，现行流水和名单未换版: {exc}",
            current_state=state,
        ) from exc
    finally:
        conn.close()


def withdraw_acceptance(
    *, expected_version: int, seq: int, reason: str = ""
) -> dict[str, Any]:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = get_current_version(conn)
        current_state = get_state(conn, current)
        if int(expected_version) != current:
            raise VersionConflictError(
                f"版号已过期：请求基于 {expected_version}，现行版号为 {current}",
                details={"expected_version": int(expected_version), "current_version": current},
                current_state=current_state,
            )

        event = conn.execute("SELECT * FROM event WHERE seq = ?", (seq,)).fetchone()
        if event is None:
            raise NotFoundError(
                f"验收流水 {seq} 不存在",
                details={"seq": seq, "current_version": current},
                current_state=current_state,
            )
        if event["event_type"] != "acceptance":
            raise ServiceError(
                f"流水 {seq} 是加工记录，不能按验收撤回",
                code="not_acceptance",
                status_code=422,
                details={"seq": seq},
                current_state=current_state,
            )
        if event["status"] == "withdrawn":
            raise ServiceError(
                f"验收流水 {seq} 已是撤回状态",
                code="already_withdrawn",
                status_code=409,
                details={"seq": seq, "current_version": current},
                current_state=current_state,
            )

        new_version = current + 1
        old_entries = missing_for_version(conn, current)

        conn.execute(
            "UPDATE event SET status = 'withdrawn', withdrawn_version = ? WHERE seq = ?",
            (new_version, seq),
        )
        conn.execute("DELETE FROM event_state WHERE seq = ?", (seq,))

        affected = collect_affected_seqs(conn, seq, "withdraw")
        recompute_affected_states(conn, affected, new_version)

        new_missing = calculate_current_missing(conn)
        added, resolved = diff_missing_entries(old_entries, new_missing)
        _publish_version_snapshots(conn, new_version, new_missing)
        skipped = skipped_process_seqs(conn, seq, affected)

        receipt = {
            "status": "committed",
            "change_type": "withdraw",
            "previous_version": current,
            "target_seq": seq,
            "affected_seqs": affected,
            "recomputed_seqs": affected,
            "skipped_process_seqs": skipped,
            "added": added,
            "resolved": resolved,
            "added_count": len(added),
            "resolved_count": len(resolved),
            "reason": reason,
        }
        request_data = {"expected_version": expected_version, "seq": seq, "reason": reason}
        _insert_receipt_and_meta(
            conn,
            version=new_version,
            previous_version=current,
            change_kind="withdraw",
            target_seq=seq,
            expected_version=expected_version,
            request_data=request_data,
            receipt=receipt,
        )
        new_state = get_state(conn, new_version)
        conn.execute("COMMIT")
        return _response_from_state(new_state, receipt)
    except ServiceError as exc:
        conn.execute("ROLLBACK")
        if exc.current_state is None:
            exc.current_state = _safe_state(conn)
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("撤回验收核算失败")
        conn.execute("ROLLBACK")
        state = _safe_state(conn)
        raise CalculationError(
            f"撤回核算失败，现行流水和名单未换版: {exc}",
            current_state=state,
        ) from exc
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Bootstrap / reset / import
# ---------------------------------------------------------------------------


def _publish_initial_version(conn: sqlite3.Connection, *, source: str) -> dict[str, Any]:
    recalculate_all_states(conn, 1)
    missing = calculate_current_missing(conn)
    _publish_version_snapshots(conn, 1, missing)
    receipt = {
        "status": "committed",
        "change_type": "import",
        "previous_version": 0,
        "target_seq": None,
        "affected_seqs": [],
        "recomputed_seqs": [r["seq"] for r in conn.execute("SELECT seq FROM event_state ORDER BY seq")],
        "skipped_process_seqs": [],
        "added": missing,
        "resolved": [],
        "added_count": len(missing),
        "resolved_count": 0,
        "source": source,
    }
    _insert_receipt_and_meta(
        conn,
        version=1,
        previous_version=0,
        change_kind="import",
        target_seq=None,
        expected_version=None,
        request_data={"source": source},
        receipt=receipt,
    )
    state = get_state(conn, 1)
    return {**receipt, **state}


def bootstrap_if_needed(seed_path: Path | str | None = None) -> bool:
    path = Path(seed_path) if seed_path else config.SEED_FILE
    conn = connect()
    try:
        init_db(conn)
        row = conn.execute("SELECT 1 FROM app_meta WHERE id = 1").fetchone()
        if row is not None:
            return False
        dataset = load_dataset(path)
        conn.execute("BEGIN IMMEDIATE")
        import_dataset(conn, dataset, replace=False)
        _publish_initial_version(conn, source=str(path))
        conn.execute("COMMIT")
        return True
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def reset_to_seed(seed_path: Path | str | None = None) -> dict[str, Any]:
    path = Path(seed_path) if seed_path else config.SEED_FILE
    dataset = load_dataset(path)
    conn = connect()
    try:
        init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        import_dataset(conn, dataset, replace=True)
        result = _publish_initial_version(conn, source=str(path))
        conn.execute("COMMIT")
        return result
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def import_dataset_file(path: Path | str, db_path: Path | str | None = None) -> dict[str, Any]:
    dataset = load_dataset(path)
    conn = connect(db_path)
    try:
        init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        import_dataset(conn, dataset, replace=True)
        result = _publish_initial_version(conn, source=str(path))
        conn.execute("COMMIT")
        return result
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
