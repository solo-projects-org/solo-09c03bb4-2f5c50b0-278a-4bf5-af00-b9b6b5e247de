from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _bool_env(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


DB_PATH = Path(
    os.getenv("FACTORY_DB_PATH")
    or os.getenv("DB_PATH")
    or str(BASE_DIR / "factory_allergen.db")
)
SEED_FILE = Path(os.getenv("SEED_FILE") or str(BASE_DIR / "data" / "seed.json"))
SEED_ON_STARTUP = _bool_env("SEED_ON_STARTUP", True)
ENABLE_RESET = _bool_env("ENABLE_RESET", True)
