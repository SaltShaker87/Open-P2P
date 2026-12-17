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
from typing import Any
from urllib.parse import urlparse

import httpx

from advisor_prep.config import Settings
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


def _extract_content(payload: dict[str, Any]) -> str:
    msg = payload["choices"][0]["message"]
    content = msg.get("content")
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("text")]
        return "\n".join(parts)
    return str(content or "")


def _friendly_http_error(exc: Exception, base_url: str, model: str = "") -> str:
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
            timeout=settings.model_timeout,
            transport=transport,
        )

    @property
    def model(self) -> str:
        return self.s.model_name.strip()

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
        req_kwargs: dict[str, Any] = {"timeout": timeout} if timeout is not None else {}
        if schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "facts", "schema": schema, "strict": True},
            }
        r = self.http.post("/chat/completions", json=body, **req_kwargs)
        if r.status_code in (400, 422) and schema:
            # Some local runtimes only support json_object.
            body["response_format"] = {"type": "json_object"}
            r = self.http.post("/chat/completions", json=body, **req_kwargs)
            if r.status_code in (400, 422):
                # Some runtimes reject response_format altogether; the system prompt still asks for JSON.
                body.pop("response_format", None)
                r = self.http.post("/chat/completions", json=body, **req_kwargs)
        r.raise_for_status()
        return _extract_content(r.json())

    def list_models(self, timeout: float = 15.0) -> list[str]:
        r = self.http.get("/models", timeout=timeout)
        r.raise_for_status()
        payload = r.json()
        raw_items: list[Any] = []
        if isinstance(payload, dict):
            if isinstance(payload.get("data"), list):
                raw_items = payload["data"]
            elif isinstance(payload.get("models"), list):
                raw_items = payload["models"]
        elif isinstance(payload, list):
            raw_items = payload
        names: list[str] = []
        for item in raw_items:
            if isinstance(item, str) and item.strip():
                names.append(item.strip())
            elif isinstance(item, dict):
                mid = item.get("id") or item.get("name") or item.get("model")
                if mid:
                    names.append(str(mid).strip())
        return sorted(set(names))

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
            r = self.http.post("/chat/completions", json=body, timeout=timeout)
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

    def extract(self, bundle: ChartBundle) -> list[RawFact]:
        if not self.client.model:
            self.errors.append("No model name is configured in Settings.")
            return []
        out: list[RawFact] = []
        for doc in bundle.documents:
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
            items = _parse(content)
        except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:
            msg = (
                _friendly_http_error(e, self.client.base_url, self.client.model)
                if isinstance(e, httpx.HTTPError)
                else str(e)
            )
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
