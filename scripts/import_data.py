#!/usr/bin/env python3
"""Import a JSON dataset into SQLite and publish calculation version 1.

Example:
  python scripts/import_data.py --input data/seed.json --db factory.db
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.services import import_dataset_file  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", "-i", required=True, help="JSON dataset path")
    parser.add_argument(
        "--db",
        "-d",
        default=str(PROJECT_ROOT / "factory_allergen.db"),
        help="SQLite database path",
    )
    args = parser.parse_args()

    result = import_dataset_file(args.input, args.db)
    summary = {
        "database": args.db,
        "version": result["version"],
        "acceptance_count": result["acceptance_count"],
        "missing_count": result["missing_count"],
        "missing_items": [
            {"batch_no": x["batch_no"], "allergen_code": x["allergen_code"]}
            for x in result["missing_items"]
        ],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
