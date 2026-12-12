"""Point-in-time marginability forecasting package (Phase 2)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_MARGINABILITY_CONFIG_PATH = PROJECT_ROOT / "config" / "marginability_model.yml"


def load_marginability_config(config_path: Path | str | None = None) -> dict[str, Any]:
    """Load `config/marginability_model.yml` (or a custom YAML path)."""
    path = Path(config_path) if config_path is not None else DEFAULT_MARGINABILITY_CONFIG_PATH
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected mapping in marginability config: {path}")
    return data
