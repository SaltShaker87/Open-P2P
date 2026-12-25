"""Settings and editable configuration files.

Everything a physician advisor may want to change lives in plain files under config/.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("ADVISOR_PREP_CONFIG_DIR", ROOT / "config"))
DEFAULT_SANDBOX_KEY_PATH = "data/epic_sandbox/privatekey.pem"
DEFAULT_SANDBOX_CERT_PATH = "data/epic_sandbox/publickey509.pem"

SANDBOX_TEST_PATIENTS_URL = "https://fhir.epic.com/Documentation?docId=testpatients"

SANDBOX_PATIENTS: list[dict[str, str]] = [
    {
        "name": "Warren McGinnis",
        "id": "e0w0LEDCYtfckT6N.CkJKCw3",
        "mrn": "203710",
        "note": "Notes, vitals, labs, procedures",
    },
    {
        "name": "Elijah Davis",
        "id": "egqBHVfQlt4Bw3XGXoxVxHg3",
        "mrn": "203709",
        "note": "Notes, medications, conditions",
    },
    {
        "name": "Olivia Roberts",
        "id": "eh2xYHuzl9nkSFVvV3osUHg3",
        "mrn": "203715",
        "note": "Notes, conditions",
    },
    {
        "name": "Camila Lopez",
        "id": "erXuFYUfucBZaryVksYEcMg3",
        "mrn": "203713",
        "note": "Labs, medications, procedures",
    },
    {
        "name": "Derrick Lin",
        "id": "eq081-VQEgP8drUUqCWzHfw3",
        "mrn": "203711",
        "note": "Medications, conditions",
    },
    {
        "name": "Linda Ross",
        "id": "eIXesllypH3M9tAA5WdJftQ3",
        "mrn": "203712",
        "note": "Medications, vitals, conditions",
    },
    {
        "name": "Desiree Powell",
        "id": "eAB3mDIBBcyUKviyzrxsnAw3",
        "mrn": "203714",
        "note": "Vitals, immunizations",
    },
]

# Saved settings still store provider id + base_url + model. These presets are the
# one-click engines in Settings. `probe` marks a fixed local server we can check quickly.
MODEL_PROVIDERS: list[dict[str, Any]] = [
    {
        "id": "heuristic",
        "label": "Offline baseline",
        "description": "Reads the chart with built-in rules. No AI server needed.",
        "base_url": "",
        "uses_endpoint": False,
        "local_only_safe": True,
        "probe": False,
    },
    {
        "id": "ollama",
        "label": "Ollama",
        "description": "Local Ollama on this computer, port 11434.",
        "base_url": "http://127.0.0.1:11434/v1",
        "uses_endpoint": True,
        "local_only_safe": True,
        "probe": True,
    },
    {
        "id": "ollama-proxy",
        "label": "Ollama (Proxy)",
        "description": "Ollama through the local proxy, port 11435.",
        "base_url": "http://127.0.0.1:11435/v1",
        "uses_endpoint": True,
        "local_only_safe": True,
        "probe": True,
    },
    {
        "id": "llama-server",
        "label": "llama-server",
        "description": "llama.cpp on this computer, port 8410.",
        "base_url": "http://127.0.0.1:8410/v1",
        "uses_endpoint": True,
        "local_only_safe": True,
        "probe": True,
    },
    {
        "id": "vllm",
        "label": "vLLM",
        "description": "vLLM on this computer, port 8000.",
        "base_url": "http://127.0.0.1:8000/v1",
        "uses_endpoint": True,
        "local_only_safe": True,
        "probe": True,
    },
    {
        "id": "custom",
        "label": "Custom OpenAI-compatible endpoint",
        "description": "Any other address that speaks the same API, including a remote Spark over a tunnel.",
        "base_url": "",
        "uses_endpoint": True,
        "local_only_safe": True,
        "probe": False,
    },
]
VALID_PROVIDERS = {p["id"] for p in MODEL_PROVIDERS if p["uses_endpoint"]}

# auto: ask Ollama (ports 11434 and 11435) to skip hidden reasoning, and leave every other server alone.
# off: always ask the server to skip hidden reasoning. on: let a thinking model reason before it answers.
_THINKING_ON = frozenset({"on", "true", "yes", "1", "enabled"})
_THINKING_OFF = frozenset({"off", "false", "no", "0", "disabled", "none"})


def normalize_thinking(value: Any) -> str:
    """Return auto, off, or on. Unknown values raise ValueError."""
    raw = "auto" if value is None else str(value).strip().lower()
    if raw in _THINKING_ON:
        return "on"
    if raw in _THINKING_OFF:
        return "off"
    if raw in {"auto", ""}:
        return "auto"
    raise ValueError("Model thinking must be off, on, or auto.")


def resolved_thinking(value: Any) -> str:
    """Same as normalize_thinking, but a bad saved value falls back to auto."""
    try:
        return normalize_thinking(value)
    except ValueError:
        return "auto"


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
    model_provider: str = "custom"
    model_base_url: str = "http://127.0.0.1:8000/v1"
    model_name: str = ""
    model_api_key: str = ""
    model_timeout: float = 600.0
    model_temperature: float = 0.0
    model_thinking: str = "auto"
    admission_window_hours: float = 12.0
    recert_day: int = 12
    fhir_base_url: str = "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4"
    fhir_token_url: str = "https://fhir.epic.com/interconnect-fhir-oauth/oauth2/token"
    fhir_client_id: str = ""
    fhir_private_key_path: str = ""
    fhir_key_id: str = "advisor-prep-sandbox-1"
    fhir_concurrency: int = 4  # requests in flight; kept low because Epic's rate limits are per organization
    fhir_page_size: int = 100  # _count on searches; 0 leaves it out
    fhir_timeout_seconds: float = 30.0  # read timeout for one request
    fhir_deadline_seconds: float = 900.0  # one whole chart
    updates_repo: str = "SaltShaker87/Open-P2P"
    updates_auto_check: bool = True
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def synthetic_only(self) -> bool:
        return self.data_mode != "real"

    def resolved_db_path(self) -> Path:
        p = Path(self.db_path)
        return p if p.is_absolute() else ROOT / p

    def with_model_overrides(self, saved: dict[str, Any] | None) -> Settings:
        """Return a copy with saved model settings applied (thread-safe)."""
        if not saved:
            return self
        updates: dict[str, Any] = {}
        if saved.get("extractor") in ("heuristic", "llm"):
            updates["extractor"] = str(saved["extractor"])
        if saved.get("provider") in VALID_PROVIDERS:
            updates["model_provider"] = str(saved["provider"])
        if "base_url" in saved and saved["base_url"] is not None:
            updates["model_base_url"] = str(saved["base_url"])
        if "model" in saved and saved["model"] is not None:
            updates["model_name"] = str(saved["model"])
        if "api_key" in saved and saved["api_key"] is not None:
            updates["model_api_key"] = str(saved["api_key"])
        if "timeout_seconds" in saved and saved["timeout_seconds"] is not None:
            updates["model_timeout"] = float(saved["timeout_seconds"])
        if "temperature" in saved and saved["temperature"] is not None:
            updates["model_temperature"] = float(saved["temperature"])
        if "thinking" in saved and saved["thinking"] is not None:
            updates["model_thinking"] = resolved_thinking(saved["thinking"])
        return replace(self, **updates)

    def with_fhir_overrides(self, saved: dict[str, Any] | None) -> Settings:
        """Return a copy with saved Epic FHIR settings applied (thread-safe)."""
        if not saved:
            return self
        updates: dict[str, Any] = {}
        if "base_url" in saved and saved["base_url"] is not None:
            updates["fhir_base_url"] = str(saved["base_url"])
        if "token_url" in saved and saved["token_url"] is not None:
            updates["fhir_token_url"] = str(saved["token_url"])
        if "client_id" in saved and saved["client_id"] is not None:
            updates["fhir_client_id"] = str(saved["client_id"])
        if "private_key_path" in saved and saved["private_key_path"] is not None:
            updates["fhir_private_key_path"] = str(saved["private_key_path"])
        if "key_id" in saved and saved["key_id"] is not None:
            updates["fhir_key_id"] = str(saved["key_id"])
        return replace(self, **updates)

    def resolved_fhir_key_path(self) -> Path | None:
        raw = self.fhir_private_key_path.strip()
        if not raw:
            return None
        p = Path(raw)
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
    ("model", "provider"): "model_provider",
    ("model", "base_url"): "model_base_url",
    ("model", "model"): "model_name",
    ("model", "api_key"): "model_api_key",
    ("model", "timeout_seconds"): "model_timeout",
    ("model", "temperature"): "model_temperature",
    ("model", "thinking"): "model_thinking",
    ("timeline", "admission_window_hours"): "admission_window_hours",
    ("timeline", "recert_day"): "recert_day",
    ("fhir", "base_url"): "fhir_base_url",
    ("fhir", "token_url"): "fhir_token_url",
    ("fhir", "client_id"): "fhir_client_id",
    ("fhir", "private_key_path"): "fhir_private_key_path",
    ("fhir", "key_id"): "fhir_key_id",
    ("fhir", "concurrency"): "fhir_concurrency",
    ("fhir", "page_size"): "fhir_page_size",
    ("fhir", "timeout_seconds"): "fhir_timeout_seconds",
    ("fhir", "deadline_seconds"): "fhir_deadline_seconds",
    ("updates", "repo"): "updates_repo",
    ("updates", "auto_check"): "updates_auto_check",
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
            # Coerce to the declared type: settings.toml may hold `600` for a float field.
            setattr(settings, attr, _coerce(env, getattr(Settings, attr)))
    return settings


# libyaml is about 10x faster; the pure Python loader is the fallback when PyYAML was built without it.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def parse_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_YAML_LOADER)


def files_key(paths: Iterable[Path]) -> tuple[tuple[str, int, int], ...]:
    """A cache key that changes when a file in ``paths`` is added, removed, or edited."""
    return tuple((str(p), st.st_mtime_ns, st.st_size) for p in paths for st in [p.stat()])


@cache
def _load_yaml(name: str, mtime: float) -> dict[str, Any]:
    del mtime  # part of the cache key so edits to the file are picked up without a restart
    return parse_yaml((CONFIG_DIR / name).read_text()) or {}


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
