from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .domain import dedupe, infer_allergen_code, normalize_allergen_code


class DatasetError(ValueError):
    pass


def load_dataset(path: Path | str) -> dict[str, Any]:
    p = Path(path)
    with p.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise DatasetError("种子数据顶层必须是 JSON 对象")
    return data


def ensure_allergen(
    conn: sqlite3.Connection,
    code: Any,
    name: str | None = None,
    aliases: list[str] | None = None,
) -> str:
    normalized = normalize_allergen_code(code)
    if not normalized:
        raise DatasetError("过敏原编码不能为空")
    row = conn.execute(
        "SELECT code, name, aliases_json FROM allergen_def WHERE code = ?",
        (normalized,),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO allergen_def(code, name, aliases_json) VALUES (?, ?, ?)",
            (normalized, name or str(code), json.dumps(aliases or [], ensure_ascii=False)),
        )
    elif name and name != normalized and row["name"] == normalized:
        conn.execute("UPDATE allergen_def SET name = ? WHERE code = ?", (name, normalized))
    return normalized


def _clear_existing(conn: sqlite3.Connection) -> None:
    tables = [
        "change_receipt",
        "acceptance_flow_item",
        "missing_label_item",
        "event_state",
        "acceptance_allergen",
        "event",
        "label_item",
        "batch_raw_allergen",
        "batch",
        "allergen_def",
        "app_meta",
    ]
    for table in tables:
        conn.execute(f"DELETE FROM {table}")


def _normalized_event_type(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"process", "processing", "production", "加工", "加工记录"}:
        return "process"
    if text in {"acceptance", "cleaning", "clean", "验收", "清洁验收"}:
        return "acceptance"
    raise DatasetError(f"未知记录类型: {value!r}（应为 process 或 acceptance）")


def import_dataset(
    conn: sqlite3.Connection, dataset: dict[str, Any], *, replace: bool = False
) -> None:
    """Import a JSON-compatible dataset. Caller owns the transaction."""
    if replace:
        _clear_existing(conn)

    if not replace and conn.execute("SELECT COUNT(*) AS n FROM batch").fetchone()["n"]:
        raise DatasetError("数据库已有批次数据；如需替换请使用 replace=True 或管理接口")

    allergen_defs = dataset.get("allergens", [])
    if not isinstance(allergen_defs, list):
        raise DatasetError("allergens 必须是数组")

    for item in allergen_defs:
        if not isinstance(item, dict) or "code" not in item:
            raise DatasetError("allergens 项必须包含 code")
        aliases = item.get("aliases", [])
        if not isinstance(aliases, list):
            raise DatasetError(f"过敏原 {item.get('code')} 的 aliases 必须是数组")
        ensure_allergen(conn, item["code"], item.get("name"), [str(a) for a in aliases])

    batches = dataset.get("batches", [])
    if not isinstance(batches, list) or not batches:
        raise DatasetError("batches 必须是非空数组")

    allergen_rows = [dict(r) for r in conn.execute("SELECT * FROM allergen_def").fetchall()]

    for index, batch in enumerate(batches):
        if not isinstance(batch, dict):
            raise DatasetError(f"batches[{index}] 必须是对象")
        batch_no = str(batch.get("batch_no") or batch.get("batchNumber") or "").strip()
        if not batch_no:
            raise DatasetError(f"batches[{index}] 缺少 batch_no")
        conn.execute(
            "INSERT INTO batch(batch_no, product_name) VALUES (?, ?)",
            (batch_no, str(batch.get("product_name") or batch.get("name") or "")),
        )

        raw_codes = dedupe(
            batch.get("raw_allergens", batch.get("rawAllergens", batch.get("allergens", [])))
        )
        for order, code in enumerate(raw_codes):
            ensure_allergen(conn, code)
            conn.execute(
                "INSERT INTO batch_raw_allergen(batch_no, allergen_code, sort_order) "
                "VALUES (?, ?, ?)",
                (batch_no, code, order),
            )

        label_items = batch.get("label_items", batch.get("labelItems", []))
        if not isinstance(label_items, list):
            raise DatasetError(f"批次 {batch_no} 的 label_items 必须是数组")
        for order, label in enumerate(label_items):
            if isinstance(label, str):
                text = label.strip()
                explicit_code = None
            elif isinstance(label, dict):
                text = str(label.get("text") or label.get("item") or label.get("name") or "").strip()
                explicit_code = label.get("allergen_code") or label.get("allergenCode")
            else:
                raise DatasetError(f"批次 {batch_no} 存在无法识别的标签列项: {label!r}")
            if not text:
                continue
            code = normalize_allergen_code(explicit_code) if explicit_code else infer_allergen_code(text, allergen_rows)
            if code:
                ensure_allergen(conn, code)
            conn.execute(
                "INSERT INTO label_item(batch_no, item_text, allergen_code, sort_order) "
                "VALUES (?, ?, ?, ?)",
                (batch_no, text, code, order),
            )

    events = dataset.get("events", [])
    if not isinstance(events, list) or not events:
        raise DatasetError("events 必须是非空数组")

    seen_seq: set[int] = set()
    for index, event in enumerate(events):
        if not isinstance(event, dict):
            raise DatasetError(f"events[{index}] 必须是对象")
        try:
            seq = int(event.get("seq", event.get("sequence_no", event.get("serial_no"))))
        except (TypeError, ValueError) as exc:
            raise DatasetError(f"events[{index}] 缺少整数 seq/流水号") from exc
        if seq in seen_seq:
            raise DatasetError(f"流水号 {seq} 在导入数据中重复")
        existing = conn.execute("SELECT seq FROM event WHERE seq = ?", (seq,)).fetchone()
        if existing:
            raise DatasetError(f"流水号 {seq} 已存在")
        seen_seq.add(seq)

        event_type = _normalized_event_type(event.get("type", event.get("event_type")))
        station = str(
            event.get("station_code") or event.get("station") or event.get("workstation") or ""
        ).strip()
        if not station:
            raise DatasetError(f"流水号 {seq} 缺少 station_code/工位")
        note = str(event.get("note") or "").strip()
        strict = bool(event.get("strict", event.get("strict_flag", False)))

        batch_no: str | None = None
        if event_type == "process":
            batch_no = str(event.get("batch_no") or event.get("batch") or "").strip()
            if not batch_no:
                raise DatasetError(f"加工流水 {seq} 缺少 batch_no/批号")
            if not conn.execute("SELECT 1 FROM batch WHERE batch_no = ?", (batch_no,)).fetchone():
                raise DatasetError(f"加工流水 {seq} 引用了不存在的批次 {batch_no}")

        conn.execute(
            "INSERT INTO event(seq, event_type, batch_no, station_code, status, note, strict_flag) "
            "VALUES (?, ?, ?, ?, 'active', ?, ?)",
            (seq, event_type, batch_no, station, note, 1 if strict else 0),
        )

        if event_type == "acceptance":
            raw_cleared = event.get(
                "cleared_allergens",
                event.get("clearedAllergens", event.get("allergens", [])),
            )
            for order, code in enumerate(dedupe(raw_cleared)):
                ensure_allergen(conn, code)
                conn.execute(
                    "INSERT INTO acceptance_allergen(seq, allergen_code, sort_order) "
                    "VALUES (?, ?, ?)",
                    (seq, code, order),
                )
