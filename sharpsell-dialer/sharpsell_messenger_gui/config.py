"""Configuration loader for sharpsell_messenger_gui."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PACKAGE_DIR / "config.yaml"
DEFAULT_LOCAL_CONFIG_PATH = PACKAGE_DIR / "config.local.yaml"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(
    config_path: Path | None = None,
    local_config_path: Path | None = None,
) -> dict[str, Any]:
    """Load config.yaml and merge config.local.yaml if it exists."""
    base_p = config_path or DEFAULT_CONFIG_PATH
    local_p = local_config_path or DEFAULT_LOCAL_CONFIG_PATH
    data = yaml.safe_load(base_p.read_text(encoding="utf-8")) or {}
    if local_p.exists():
        local_data = yaml.safe_load(local_p.read_text(encoding="utf-8")) or {}
        if isinstance(local_data, dict):
            data = _deep_merge(data, local_data)
    return data


def save_local_config(local_data: dict[str, Any], local_config_path: Path | None = None) -> Path:
    """Save calibrated settings into config.local.yaml."""
    local_p = local_config_path or DEFAULT_LOCAL_CONFIG_PATH
    local_p.write_text(yaml.safe_dump(local_data, sort_keys=False), encoding="utf-8")
    return local_p
