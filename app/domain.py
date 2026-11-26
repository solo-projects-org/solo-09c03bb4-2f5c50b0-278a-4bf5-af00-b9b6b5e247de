from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any


def normalize_allergen_code(value: Any) -> str:
    """Normalize an allergen code/name while preserving Chinese characters."""
    text = str(value or "").strip()
    if not text:
        return ""
    text = re.sub(r"[\s\-/\\.:,;()（）\[\]{}]+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_")
    return text.upper()


def normalize_label_text(value: Any) -> str:
    """Remove separators for tolerant alias matching."""
    return "".join(ch.lower() for ch in str(value or "") if ch.isalnum())


def dedupe(values: Iterable[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        code = normalize_allergen_code(value)
        if code and code not in seen:
            seen.add(code)
            result.append(code)
    return result


def build_alias_index(
    allergen_defs: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, str], list[tuple[str, str]]]:
    exact: dict[str, str] = {}
    contains: list[tuple[str, str]] = []
    for item in allergen_defs:
        code = normalize_allergen_code(item.get("code"))
        candidates = [code, item.get("name", ""), *list(item.get("aliases", []))]
        for candidate in candidates:
            key = normalize_label_text(candidate)
            if not key:
                continue
            exact.setdefault(key, code)
            contains.append((key, code))
    # Long aliases first so e.g. "鸡蛋" wins over a generic alias if needed.
    contains.sort(key=lambda pair: len(pair[0]), reverse=True)
    return exact, contains


def infer_allergen_code(
    label_text: str, allergen_defs: Sequence[Mapping[str, Any]]
) -> str | None:
    exact, contains = build_alias_index(allergen_defs)
    key = normalize_label_text(label_text)
    if not key:
        return None
    if key in exact:
        return exact[key]
    for alias_key, code in contains:
        # Very short ASCII aliases could cause false positives; Chinese one
        # character aliases are intentionally allowed for this demo domain.
        if alias_key and alias_key in key:
            return code
    return None


def label_covers_allergen(
    allergen_code: str,
    label_items: Sequence[Mapping[str, Any]],
    allergen_defs: Sequence[Mapping[str, Any]],
) -> bool:
    code = normalize_allergen_code(allergen_code)
    for item in label_items:
        item_code = normalize_allergen_code(item.get("allergen_code"))
        if item_code == code:
            return True
        text = str(item.get("item_text") or item.get("text") or "")
        if infer_allergen_code(text, allergen_defs) == code:
            return True
    return False


def process_transition(
    batch_before: Iterable[str], station_before: Iterable[str]
) -> set[str]:
    """A processing contact leaves the union on both batch and station."""
    return set(batch_before) | set(station_before)


def acceptance_transition(
    station_before: Iterable[str], cleared: Iterable[str]
) -> set[str]:
    """Acceptance removes only allergens explicitly listed for that station."""
    return set(station_before) - set(cleared)


def missing_allergens_for_batch(
    result_allergens: Iterable[str],
    label_items: Sequence[Mapping[str, Any]],
    allergen_defs: Sequence[Mapping[str, Any]],
) -> list[str]:
    missing = [
        code
        for code in sorted(set(result_allergens))
        if not label_covers_allergen(code, label_items, allergen_defs)
    ]
    return missing


def key_set(entries: Iterable[Mapping[str, Any]]) -> set[tuple[str, str]]:
    return {(str(e["batch_no"]), normalize_allergen_code(e["allergen_code"])) for e in entries}


def diff_missing_entries(
    old_entries: Sequence[Mapping[str, Any]],
    new_entries: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    old_map = {(e["batch_no"], normalize_allergen_code(e["allergen_code"])): e for e in old_entries}
    new_map = {(e["batch_no"], normalize_allergen_code(e["allergen_code"])): e for e in new_entries}
    added_keys = sorted(set(new_map) - set(old_map))
    resolved_keys = sorted(set(old_map) - set(new_map))
    return [new_map[k] for k in added_keys], [old_map[k] for k in resolved_keys]
