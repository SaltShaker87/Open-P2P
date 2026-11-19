"""Settings and editable configuration files.

Everything a physician advisor may want to change lives in plain files under config/.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("ADVISOR_PREP_CONFIG_DIR", ROOT / "config"))


@dataclass
class Settings:
    data_mode: str = "synthetic"
    db_path: str = "data/advisor_prep.sqlite3"
    host: str = "127.0.0.1"
    port: int = 8400
    dev_inputs: bool = True
    retention_days_after_final: int = 30
    retention_max_age_days: int = 120
    extractor: str = "heuristic"
    model_base_url: str = "http://127.0.0.1:8000/v1"
    model_name: str = ""
    model_api_key: str = ""
    model_timeout: float = 600.0
    model_temperature: float = 0.0
    admission_window_hours: float = 12.0
    recert_day: int = 12
    fhir_base_url: str = ""
    fhir_token_url: str = ""
    fhir_client_id: str = ""
    fhir_private_key_path: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def synthetic_only(self) -> bool:
        return self.data_mode != "real"

    def resolved_db_path(self) -> Path:
        p = Path(self.db_path)
        return p if p.is_absolute() else ROOT / p


_MAP = {
    ("app", "data_mode"): "data_mode",
    ("app", "db_path"): "db_path",
    ("app", "host"): "host",
    ("app", "port"): "port",
    ("app", "dev_inputs"): "dev_inputs",
    ("retention", "days_after_final_determination"): "retention_days_after_final",
    ("retention", "max_case_age_days"): "retention_max_age_days",
    ("model", "extractor"): "extractor",
    ("model", "base_url"): "model_base_url",
    ("model", "model"): "model_name",
    ("model", "api_key"): "model_api_key",
    ("model", "timeout_seconds"): "model_timeout",
    ("model", "temperature"): "model_temperature",
    ("timeline", "admission_window_hours"): "admission_window_hours",
    ("timeline", "recert_day"): "recert_day",
    ("fhir", "base_url"): "fhir_base_url",
    ("fhir", "token_url"): "fhir_token_url",
    ("fhir", "client_id"): "fhir_client_id",
    ("fhir", "private_key_path"): "fhir_private_key_path",
}


def _coerce(value: str, current: Any) -> Any:
    if isinstance(current, bool):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(current, int):
        return int(value)
    if isinstance(current, float):
        return float(value)
    return value


def load_settings(path: Path | None = None) -> Settings:
    settings = Settings()
    path = path or CONFIG_DIR / "settings.toml"
    if path.exists():
        data = tomllib.loads(path.read_text())
        for (section, key), attr in _MAP.items():
            if key in data.get(section, {}):
                setattr(settings, attr, data[section][key])
    for (section, key), attr in _MAP.items():
        env = os.environ.get(f"ADVISOR_PREP_{section}_{key}".upper())
        if env is not None:
            setattr(settings, attr, _coerce(env, getattr(settings, attr)))
    return settings


@cache
def _load_yaml(name: str, mtime: float) -> dict[str, Any]:
    del mtime  # part of the cache key so edits to the file are picked up without a restart
    return yaml.safe_load((CONFIG_DIR / name).read_text()) or {}


def load_yaml(name: str) -> dict[str, Any]:
    path = CONFIG_DIR / name
    return _load_yaml(name, path.stat().st_mtime)


def rules_vocab() -> dict[str, Any]:
    return load_yaml("rules.yaml")


def care_items() -> list[dict[str, Any]]:
    return load_yaml("hospital_only_care.yaml")["items"]


def payer_table() -> list[dict[str, Any]]:
    return load_yaml("payers.yaml")["payers"]


def decisions_config() -> dict[str, Any]:
    return load_yaml("decisions.yaml")
