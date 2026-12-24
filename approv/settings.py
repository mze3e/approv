"""Where ApproV keeps its data and reads its settings from."""

from __future__ import annotations

import os
from pathlib import Path

SEED_DIR = Path(__file__).resolve().parent / "seed"


def data_dir() -> Path:
    """The folder holding the FlashDuck store and the token key."""
    return Path(os.environ.get("APPROV_DATA") or "approv-data")


def config_dir() -> Path:
    """Seed roles, the sample workflow and the validation rules."""
    return Path(os.environ.get("APPROV_CONFIG_DIR") or SEED_DIR)


def validation_rules_path() -> Path:
    return config_dir() / "type_validation.yaml"
