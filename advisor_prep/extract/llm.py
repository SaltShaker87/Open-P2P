"""Model extractor and client for any OpenAI-compatible endpoint (vLLM or TensorFold on the Spark).

The app talks only to /chat/completions, so models and runtimes swap with a config change.
Model output is never trusted: every proposed fact goes through the rule engine.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlparse

import httpx

from advisor_prep.config import MODEL_PROVIDERS, Settings, resolved_thinking
from advisor_prep.models import Category, ChartBundle, Document, RawFact, SourceRef

log = logging.getLogger(__name__)

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


class LocalOnlyError(RuntimeError):
    pass


def normalize_base_url(url: str) -> str:
    """Clean up a user-entered OpenAI-compatible base URL.

    Accepts bare host:port (adds /v1) as well as full /v1 or /v1/chat/completions URLs.
    """
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Endpoint URL is required.")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Endpoint URL must start with http:// or https:// and include a host.")
    cleaned = raw.rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)].rstrip("/")
            parsed = urlparse(cleaned)
    if not parsed.path or parsed.path == "/":
        cleaned = f"{cleaned}/v1"
    return cleaned


def is_local_endpoint(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


_EMBED_RE = re.compile(r"embed", re.IGNORECASE)
# Settings probes every local preset at once. Each one gives up after about a second
# so opening Settings never waits on a server that is not running.
PRESET_PROBE_TIMEOUT = 1.0
_OLLAMA_PORTS = {11434, 11435}


def is_embedding_model(name: str) -> bool:
    """Embedding models are a poor fit for reading notes. Names containing "embed" count."""
    return bool(_EMBED_RE.search(name or ""))


def format_byte_size(n: int | float) -> str:
    size = float(n)
    gib = 1024**3
    mib = 1024**2
    if size >= gib:
        return f"{size / gib:.1f} GB"
    if size >= mib:
        return f"{size / mib:.0f} MB"
    return f"{size:.0f} B"


def is_ollama_endpoint(url: str) -> bool:
    """True for Ollama's usual ports: 11434, and 11435 for the local proxy."""
    try:
        return urlparse(url).port in _OLLAMA_PORTS
    except ValueError:
        return False


def ollama_tags_url(base_url: str) -> str | None:
    """Ollama's /api/tags lives beside /v1, and only on the known Ollama ports."""
    parsed = urlparse(base_url)
    if not is_ollama_endpoint(base_url) or not parsed.hostname or parsed.scheme not in ("http", "https"):
        return None
    return f"{parsed.scheme}://{parsed.hostname}:{parsed.port}/api/tags"


def _model_record(model_id: str) -> dict[str, Any]:
    return {"id": model_id, "embedding": is_embedding_model(model_id)}


def _parse_openai_models(payload: Any) -> list[dict[str, Any]]:
    raw_items: list[Any] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            raw_items = payload["data"]
        elif isinstance(payload.get("models"), list):
            raw_items = payload["models"]
    elif isinstance(payload, list):
        raw_items = payload
    records: list[dict[str, Any]] = []
    for item in raw_items:
        model_id = ""
        if isinstance(item, str) and item.strip():
            model_id = item.strip()
        elif isinstance(item, dict):
            mid = item.get("id") or item.get("name") or item.get("model")
            if mid:
                model_id = str(mid).strip()
        if model_id:
            records.append(_model_record(model_id))
    return records


def _ollama_tag_index(payload: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        return {}
    index: dict[str, dict[str, Any]] = {}
    for item in payload["models"]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("model") or "").strip()
        if not name:
            continue
        info: dict[str, Any] = {}
        if isinstance(item.get("size"), int | float):
            info["size_bytes"] = int(item["size"])
            info["size_label"] = format_byte_size(item["size"])
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        if details.get("parameter_size"):
            info["parameter_size"] = str(details["parameter_size"])
        if details.get("quantization_level"):
            info["quantization"] = str(details["quantization_level"])
        index[name] = info
        index.setdefault(name.split(":", 1)[0], info)
    return index


def _with_model_extra(item: dict[str, Any], extra: dict[str, Any] | None) -> dict[str, Any]:
    if not extra:
        return item
    merged = dict(item)
    for key in ("parameter_size", "size_bytes", "size_label", "quantization"):
        if extra.get(key) not in (None, ""):
            merged[key] = extra[key]
    return merged


def _apply_ollama_tags(catalog: list[dict[str, Any]], payload: Any) -> list[dict[str, Any]]:
    index = _ollama_tag_index(payload)
    if not index:
        return catalog
    if catalog:
        merged: list[dict[str, Any]] = []
        for item in catalog:
            extra = index.get(item["id"]) or index.get(item["id"].split(":", 1)[0])
            merged.append(_with_model_extra(item, extra))
        return merged
    # /v1/models was empty. Use the tag names, skipping the short alias when the full name is present.
    picked: list[str] = []
    seen: set[str] = set()
    for name in index:
        if ":" not in name and any(other.startswith(f"{name}:") for other in index):
            continue
        if name in seen:
            continue
        seen.add(name)
        picked.append(name)
    return [_with_model_extra(_model_record(name), index[name]) for name in picked]


def _sort_catalog(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: dict[str, dict[str, Any]] = {}
    for item in items:
        deduped.setdefault(item["id"], item)
    return sorted(deduped.values(), key=lambda item: (bool(item.get("embedding")), item["id"].lower()))


def _extract_content(payload: dict[str, Any]) -> str:
    """Visible answer only. Hidden reasoning is never part of what the user sees."""
    msg = payload["choices"][0]["message"]
    content = msg.get("content")
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("text")]
        return "\n".join(parts)
    return str(content or "")


def _finish_and_content(payload: dict[str, Any]) -> tuple[str, str]:
    choice = payload["choices"][0]
    return str(choice.get("finish_reason") or ""), _extract_content(payload)


# Connecting is quick on a live host, so a dead one should fail long before the generation timeout.
_CONNECT_TIMEOUT = 10.0
# Notes in a row that may get no response before the rest of the case is skipped.
# Two, so that one dropped connection or one very slow note does not lose the case.
_MAX_UNANSWERED = 2

# A thinking model can spend a small max_tokens budget before it writes message.content.
# One retry gives it room to finish. 8192 is the floor; larger requests grow by 4x.
_LENGTH_RETRY_FLOOR = 8192

REASONING_EXHAUSTED_MESSAGE = (
    "The model exhausted its output token limit while reasoning and returned no answer. "
    "Turn off Model thinking (reasoning) in Settings → AI Model Connection so the model "
    "writes the answer directly instead of spending the limit on hidden reasoning."
)


class ModelOutputError(RuntimeError):
    """The model responded, but there is no answer that is safe to show."""


def _expanded_max_tokens(max_tokens: int) -> int:
    return max(int(max_tokens) * 4, _LENGTH_RETRY_FLOOR)


def _friendly_http_error(exc: Exception, base_url: str, model: str = "") -> str:
    if isinstance(exc, ModelOutputError):
        return str(exc)
    if isinstance(exc, httpx.ConnectError):
        return f"Could not reach {base_url}. Make sure the AI server (or SSH tunnel) is running."
    if isinstance(exc, httpx.TimeoutException):
        return f"Timed out waiting for {base_url}. The model may still be loading or busy."
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        detail = ""
        try:
            body = exc.response.json()
            err = body.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or "")
            elif isinstance(err, str):
                detail = err
        except ValueError:
            detail = exc.response.text.strip()[:160]
        if code in (401, 403):
            return "The AI server rejected the API key (unauthorized). Check your API key in Settings."
        if code == 404 and model:
            return f"Model '{model}' was not found on {base_url}. Try clicking Load models to pick an available model."
        return f"AI server returned HTTP {code}" + (f": {detail}" if detail else ".")
    return f"{type(exc).__name__}: {exc}"


class LLMClient:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        self.s = settings
        self.base_url = normalize_base_url(settings.model_base_url)
        if not settings.synthetic_only and not is_local_endpoint(self.base_url):
            # Spec 14: real data only ever goes to the local model.
            raise LocalOnlyError(f"Real-data mode refuses non-local model endpoint {self.base_url}")
        headers = {"Authorization": f"Bearer {settings.model_api_key}"} if settings.model_api_key else {}
        self.http = httpx.Client(
            base_url=self.base_url,
            headers=headers,
            timeout=httpx.Timeout(settings.model_timeout, connect=min(_CONNECT_TIMEOUT, settings.model_timeout)),
            transport=transport,
        )

    @property
    def model(self) -> str:
        return self.s.model_name.strip()

    def _reasoning_disabled(self) -> bool:
        """Whether this request should ask the server not to spend tokens on hidden reasoning.

        auto (the saved default) does this only for Ollama on ports 11434 and 11435.
        off does it for every server. on never does.
        """
        mode = resolved_thinking(self.s.model_thinking)
        if mode == "on":
            return False
        if mode == "off":
            return True
        return is_ollama_endpoint(self.base_url)

    def _apply_reasoning_effort(self, body: dict[str, Any]) -> None:
        if self._reasoning_disabled():
            body["reasoning_effort"] = "none"

    def _post_chat(self, body: dict[str, Any], req_kwargs: dict[str, Any]) -> httpx.Response:
        """POST /chat/completions.

        A non-Ollama server that rejects reasoning_effort (HTTP 400 or 422) is retried once without it.
        Ollama is expected to accept the field, so a 400 from Ollama is left alone.
        """
        response = self.http.post("/chat/completions", json=body, **req_kwargs)
        if response.status_code in (400, 422) and "reasoning_effort" in body and not is_ollama_endpoint(self.base_url):
            body.pop("reasoning_effort", None)
            response = self.http.post("/chat/completions", json=body, **req_kwargs)
        return response

    def chat(
        self,
        messages: list[dict[str, str]],
        schema: dict[str, Any] | None = None,
        max_tokens: int = 8000,
        timeout: float | None = None,
    ) -> str:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.s.model_temperature,
            "max_tokens": max_tokens,
        }
        self._apply_reasoning_effort(body)
        req_kwargs: dict[str, Any] = {"timeout": timeout} if timeout is not None else {}
        if schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "facts", "schema": schema, "strict": True},
            }
        response = self._post_chat(body, req_kwargs)
        if response.status_code in (400, 422) and schema:
            # Some local runtimes only support json_object.
            body["response_format"] = {"type": "json_object"}
            response = self._post_chat(body, req_kwargs)
            if response.status_code in (400, 422):
                # Some runtimes reject response_format altogether; the system prompt still asks for JSON.
                body.pop("response_format", None)
                response = self._post_chat(body, req_kwargs)
        response.raise_for_status()
        finish, content = _finish_and_content(response.json())
        if finish == "length" and not content.strip():
            expanded = _expanded_max_tokens(max_tokens)
            log.warning(
                "empty completion hit finish_reason=length at max_tokens=%s; retrying once with max_tokens=%s",
                max_tokens,
                expanded,
            )
            body["max_tokens"] = expanded
            retry = self._post_chat(body, req_kwargs)
            retry.raise_for_status()
            finish, content = _finish_and_content(retry.json())
            if not content.strip() and finish == "length":
                raise ModelOutputError(REASONING_EXHAUSTED_MESSAGE)
        return content

    def list_model_catalog(self, timeout: float = 15.0, *, budget: float | None = None) -> list[dict[str, Any]]:
        """List models from /v1/models. Ollama endpoints also pick up size and parameter count from /api/tags.

        `budget` caps the whole call (models request plus the optional tags request). Settings
        probes pass about one second so a quiet port cannot stall the page.
        """
        started = time.monotonic()
        request_timeout = budget if budget is not None else timeout
        response = self.http.get("/models", timeout=request_timeout)
        response.raise_for_status()
        catalog = _parse_openai_models(response.json())
        tags_url = ollama_tags_url(self.base_url)
        if tags_url:
            elapsed = time.monotonic() - started
            tags_timeout = min(1.0, timeout) if budget is None else budget - elapsed
            if tags_timeout > 0.05:
                try:
                    tags_response = self.http.get(tags_url, timeout=tags_timeout)
                    tags_response.raise_for_status()
                    catalog = _apply_ollama_tags(catalog, tags_response.json())
                except (httpx.HTTPError, ValueError, TypeError, KeyError):
                    # Tags are optional. /v1/models alone is enough.
                    pass
        return _sort_catalog(catalog)

    def list_models(self, timeout: float = 15.0) -> list[str]:
        return [item["id"] for item in self.list_model_catalog(timeout=timeout)]

    def test_connection(self, timeout: float = 20.0) -> dict[str, Any]:
        t0 = time.monotonic()
        models: list[str] = []
        try:
            models = self.list_models(timeout=min(timeout, 10.0))
        except (httpx.ConnectError, httpx.TimeoutException) as e:
            return {
                "ok": False,
                "latency_ms": round((time.monotonic() - t0) * 1000),
                "base_url": self.base_url,
                "model": self.model,
                "models": [],
                "message": _friendly_http_error(e, self.base_url, self.model),
            }
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (401, 403):
                return {
                    "ok": False,
                    "latency_ms": round((time.monotonic() - t0) * 1000),
                    "base_url": self.base_url,
                    "model": self.model,
                    "models": [],
                    "message": _friendly_http_error(e, self.base_url, self.model),
                }
            # Some custom servers do not implement GET /models; continue to chat probe.
        except ValueError:
            pass

        probe_model = self.model or (models[0] if models else "")
        if not probe_model:
            return {
                "ok": False,
                "latency_ms": round((time.monotonic() - t0) * 1000),
                "base_url": self.base_url,
                "model": "",
                "models": models,
                "message": "Server was reached, but no model name was given and none were listed.",
            }

        t_chat = time.monotonic()
        try:
            body = {
                "model": probe_model,
                "messages": [{"role": "user", "content": "Reply with OK."}],
                "temperature": 0.0,
                "max_tokens": 16,
            }
            self._apply_reasoning_effort(body)
            r = self._post_chat(body, {"timeout": timeout})
            r.raise_for_status()
            _extract_content(r.json())
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
            msg = _friendly_http_error(e, self.base_url, probe_model)
            if models and probe_model not in models:
                preview = ", ".join(models[:5])
                msg = f"Endpoint reached, but model '{probe_model}' did not respond. Available: {preview}"
            return {
                "ok": False,
                "latency_ms": round((time.monotonic() - t_chat) * 1000),
                "base_url": self.base_url,
                "model": probe_model,
                "models": models,
                "message": msg,
            }

        elapsed_ms = round((time.monotonic() - t_chat) * 1000)
        return {
            "ok": True,
            "latency_ms": elapsed_ms,
            "base_url": self.base_url,
            "model": probe_model,
            "models": models,
            "message": f"Connected in {elapsed_ms} ms — model '{probe_model}' responded.",
        }


def _preset_shell(preset: dict[str, Any]) -> dict[str, Any]:
    local = bool(preset.get("probe"))
    if not preset.get("uses_endpoint"):
        status = "ready"
    elif local:
        status = "offline"
    else:
        status = "custom"
    return {
        "id": preset["id"],
        "label": preset["label"],
        "description": preset["description"],
        "base_url": preset.get("base_url") or "",
        "uses_endpoint": bool(preset.get("uses_endpoint")),
        "local": local,
        "status": status,
        "reachable": None,
        "models": [],
        "details": [],
    }


def _probe_one(
    settings: Settings,
    preset: dict[str, Any],
    *,
    transport: httpx.BaseTransport | None,
    timeout: float,
) -> dict[str, Any]:
    view = _preset_shell(preset)
    started = time.monotonic()
    try:
        tuned = settings.with_model_overrides(
            {
                "extractor": "llm",
                "provider": preset["id"],
                "base_url": preset["base_url"],
                "model": "",
                "timeout_seconds": timeout,
            }
        )
        client = LLMClient(tuned, transport=transport)
        try:
            details = client.list_model_catalog(timeout=timeout, budget=timeout)
        finally:
            client.http.close()
        view["status"] = "online"
        view["reachable"] = True
        view["base_url"] = client.base_url
        view["details"] = details
        view["models"] = [item["id"] for item in details]
    except Exception as exc:
        view["status"] = "offline"
        view["reachable"] = False
        if isinstance(exc, httpx.HTTPError):
            view["error"] = _friendly_http_error(exc, str(preset.get("base_url") or ""))
        elif isinstance(exc, LocalOnlyError | ValueError):
            view["error"] = str(exc)
        else:
            view["error"] = f"Could not reach {preset.get('base_url') or 'the endpoint'}."
    view["latency_ms"] = round((time.monotonic() - started) * 1000)
    return view


def probe_model_presets(
    settings: Settings | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    timeout: float = PRESET_PROBE_TIMEOUT,
) -> list[dict[str, Any]]:
    """Check the fixed local engines at the same time and return every Settings preset.

    Engines that are not running come back Offline. The offline baseline and a custom
    address are not probed.
    """
    base = settings or Settings()
    targets = [preset for preset in MODEL_PROVIDERS if preset.get("probe")]
    probed: dict[str, dict[str, Any]] = {}
    if targets:
        with ThreadPoolExecutor(max_workers=len(targets)) as pool:
            futures = {
                pool.submit(_probe_one, base, preset, transport=transport, timeout=timeout): preset["id"]
                for preset in targets
            }
            for future, preset_id in futures.items():
                probed[preset_id] = future.result()
    return [probed.get(preset["id"]) or _preset_shell(preset) for preset in MODEL_PROVIDERS]


EXACT_VALUE_KEYS = {
    "medication": "string",
    "dose": "string",
    "route": "string",
    "frequency": "string",
    "rate": "string",
    "continuous": "boolean",
    "fluid": "string",
    "fluid_kind": "string",
    "flow": "string",
    "device": "string",
    "on_oxygen": "boolean",
    "tolerating": "boolean",
    "acted_on": "boolean",
    "event": "boolean",
    "medically_ready": "boolean",
    "barrier": "string",
    "waiting_for": "string",
    "assist": "string",
    "recommendation": "string",
    "diagnosis": "string",
    "symptom": "string",
}

FACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": [c.value for c in Category if c != Category.ENCOUNTER],
                    },
                    "statement": {"type": "string"},
                    "quote": {"type": "string"},
                    "event_time": {"type": ["string", "null"]},
                    "exact_value": {
                        "type": "object",
                        "properties": {k: {"type": [t, "null"]} for k, t in EXACT_VALUE_KEYS.items()},
                        "additionalProperties": False,
                    },
                },
                "required": ["category", "statement", "quote", "exact_value"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["facts"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """You extract level-of-care facts from ONE hospital note for a physician advisor.
Return JSON: {"facts": [...]}. One record per fact. Include only facts that are in the note.

Each fact:
- category: one of the allowed categories.
- quote: ONE sentence copied word for word from the note. Never paraphrase the quote.
- statement: a short plain sentence using only words and numbers that are in the quote.
- exact_value: the exact dose, route (IV / PO / SC), frequency, rate, oxygen flow and device, etc.
- event_time: ISO time only if the note states when it happened, else null.

Hard rules:
- Use the author's exact diagnostic words. Never turn a symptom into a diagnosis
  (for example "confused" is not "encephalopathy"). Diagnoses only from physician notes.
- "infusion" or "drip" only for continuous administration (continuous=true). Intermittent doses are
  "IV" with their frequency. Keep fluid type and rate exactly; maintenance fluid is not a bolus.
- No adjectives such as profound, severe, critical. No day numbers. No opinions.
- Never say any criteria are met or not met.
- Record what the patient could NOT do as well as what they could (e.g. tolerating diet, room air).

Useful categories: IV medications, oxygen (on_oxygen true/false), oral intake (tolerating true/false),
vital signs and labs (acted_on true only if treatment followed), PT/OT function wording (assist level),
disposition and discharge barriers, pending cultures/consults/tests, physician diagnoses,
admission reasoning, and any documented expected length of stay or two-midnight expectation."""


def _doc_prompt(doc: Document) -> str:
    return (
        f"Note type: {doc.doc_type}\nAuthor: {doc.author} (role: {doc.author_role})\n"
        f"Written: {doc.datetime:%Y-%m-%d %H:%M}\n\n<note>\n{doc.text}\n</note>"
    )


def _parse(content: str) -> list[dict[str, Any]]:
    cleaned = _THINK_RE.sub("", content or "").strip()
    m = _FENCE_RE.search(cleaned)
    if m:
        cleaned = m.group(1).strip()
    obj_start, obj_end = cleaned.find("{"), cleaned.rfind("}")
    arr_start, arr_end = cleaned.find("["), cleaned.rfind("]")
    if obj_start != -1 and (arr_start == -1 or obj_start < arr_start) and obj_end > obj_start:
        data = json.loads(cleaned[obj_start : obj_end + 1])
        if isinstance(data, dict):
            facts = data.get("facts", [])
            return [f for f in facts if isinstance(f, dict)] if isinstance(facts, list) else []
    if arr_start != -1 and arr_end > arr_start:
        data = json.loads(cleaned[arr_start : arr_end + 1])
        if isinstance(data, list):
            return [f for f in data if isinstance(f, dict)]
    raise ValueError("Model response did not contain valid JSON facts")


class LLMExtractor:
    def __init__(self, client: LLMClient):
        self.client = client
        self.name = f"llm:{client.model}"
        self.errors: list[str] = []
        self.seconds = 0.0
        self._unanswered = 0

    def extract(self, bundle: ChartBundle) -> list[RawFact]:
        if not self.client.model:
            self.errors.append("No model name is configured in Settings.")
            return []
        out: list[RawFact] = []
        self._unanswered = 0
        for doc in bundle.documents:
            if self._unanswered >= _MAX_UNANSWERED:
                self.errors.append(f"{doc.doc_type} ({doc.doc_id}): skipped: model endpoint did not respond")
                continue
            out.extend(self.extract_document(doc))
        return out

    def extract_document(self, doc: Document) -> list[RawFact]:
        from datetime import datetime

        t0 = time.monotonic()
        try:
            content = self.client.chat(
                [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": _doc_prompt(doc)}],
                schema=FACT_SCHEMA,
            )
            self._unanswered = 0
            items = _parse(content)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, ModelOutputError) as e:
            msg = (
                _friendly_http_error(e, self.client.base_url, self.client.model)
                if isinstance(e, httpx.HTTPError | ModelOutputError)
                else str(e)
            )
            # Transport errors mean no response arrived. HTTP errors and bad answers prove the server is there.
            self._unanswered = self._unanswered + 1 if isinstance(e, httpx.TransportError) else 0
            self.errors.append(f"{doc.doc_type} ({doc.doc_id}): {msg}")
            log.warning("extraction failed for %s: %s", doc.doc_id, msg)
            return []
        finally:
            self.seconds += time.monotonic() - t0
        src = SourceRef(
            kind="note",
            ref_id=doc.doc_id,
            label=f"{doc.doc_type} ({doc.author}, {doc.datetime:%Y-%m-%d})",
            author=doc.author,
            author_role=doc.author_role,
            datetime=doc.datetime,
        )
        out = []
        for it in items:
            try:
                cat = Category(it.get("category"))
            except ValueError:
                cat = Category.OTHER
            when = None
            if it.get("event_time"):
                try:
                    when = datetime.fromisoformat(str(it["event_time"]))
                except ValueError:
                    when = None
            ev = {k: v for k, v in (it.get("exact_value") or {}).items() if v not in (None, "")}
            out.append(
                RawFact(
                    category=cat,
                    statement=str(it.get("statement", "")),
                    quote=str(it.get("quote", "")),
                    source=src,
                    datetime=when,
                    exact_value=ev,
                    extractor=self.name,
                )
            )
        return out


def ask_question(client: LLMClient, question: str, facts_text: str) -> str:
    """Backup AI question box on the call screen. The answer is shown as unchecked."""
    return client.chat(
        [
            {
                "role": "system",
                "content": "Answer the physician advisor's question in at most 3 short sentences, "
                "using only the checked facts below. Cite hospital day numbers. "
                "If the facts do not answer it, say so.\n\n" + facts_text,
            },
            {"role": "user", "content": question},
        ],
        max_tokens=400,
    )
