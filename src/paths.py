"""统一路径与本地配置管理。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "config"
TEMPLATE_DIR = CONFIG_DIR / "templates"
PANEL_DIR = ROOT_DIR / "panel"
BACKTEST_DIR = ROOT_DIR / "backtest"


def get_data_dir() -> Path:
    env_dir = os.environ.get("EVO2K_DATA_DIR")
    base = Path(env_dir) if env_dir else (ROOT_DIR / "data")
    base.mkdir(parents=True, exist_ok=True)
    return base


def get_db_path() -> Path:
    return get_data_dir() / "evo2k.db"


def get_evidence_dir() -> Path:
    d = get_data_dir() / "evidence"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_user_settings_path() -> Path:
    return get_data_dir() / "settings.json"


def get_nba_daily_settings_path() -> Path:
    return get_data_dir() / "nba_daily_settings.json"


def load_json_config(filename: str) -> dict[str, Any]:
    path = CONFIG_DIR / filename
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_settings() -> dict[str, Any]:
    defaults = load_json_config("app.json")
    user_path = get_user_settings_path()
    if user_path.is_file():
        try:
            with user_path.open("r", encoding="utf-8") as f:
                return _deep_merge(defaults, json.load(f))
        except (OSError, json.JSONDecodeError):
            return defaults
    return defaults


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """原子写入 JSON（同目录临时文件 + os.replace），防止并发读取看到半截文件。"""
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def save_settings(updates: dict[str, Any]) -> dict[str, Any]:
    merged = _deep_merge(load_settings(), updates)
    _atomic_write_json(get_user_settings_path(), merged)
    return merged


def load_nba_daily_config() -> dict[str, Any]:
    defaults = load_json_config("nba_daily.json")
    user_path = get_nba_daily_settings_path()
    if user_path.is_file():
        try:
            with user_path.open("r", encoding="utf-8") as f:
                return _deep_merge(defaults, json.load(f))
        except (OSError, json.JSONDecodeError):
            return defaults
    return defaults


def save_nba_daily_config(updates: dict[str, Any]) -> dict[str, Any]:
    merged = _deep_merge(load_nba_daily_config(), updates)
    _atomic_write_json(get_nba_daily_settings_path(), merged)
    return merged
