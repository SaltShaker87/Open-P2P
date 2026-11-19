"""Model extractor and client for any OpenAI-compatible endpoint (vLLM or TensorFold on the Spark).

The app talks only to /chat/completions, so models and runtimes swap with a config change.
Model output is never trusted: every proposed fact goes through the rule engine.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from advisor_prep.config import Settings
from advisor_prep.models import Category, ChartBundle, Document, RawFact, SourceRef

log = logging.getLogger(__name__)


class LocalOnlyError(RuntimeError):
    pass


def is_local_endpoint(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host in ("localhost",) or host.endswith(".local") or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


class LLMClient:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None):
        self.s = settings
        if not settings.synthetic_only and not is_local_endpoint(settings.model_base_url):
            # Spec 14: real data only ever goes to the local model.
            raise LocalOnlyError(f"Real-data mode refuses non-local model endpoint {settings.model_base_url}")
        headers = {"Authorization": f"Bearer {settings.model_api_key}"} if settings.model_api_key else {}
        self.http = httpx.Client(
            base_url=settings.model_base_url.rstrip("/"),
            headers=headers,
            timeout=settings.model_timeout,
            transport=transport,
        )

    @property
    def model(self) -> str:
        return self.s.model_name

    def chat(self, messages: list[dict[str, str]], schema: dict[str, Any] | None = None, max_tokens: int = 8000) -> str:
        body: dict[str, Any] = {
            "model": self.s.model_name,
            "messages": messages,
            "temperature": self.s.model_temperature,
            "max_tokens": max_tokens,
        }
        if schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "facts", "schema": schema, "strict": True},
            }
        r = self.http.post("/chat/completions", json=body)
        if r.status_code == 400 and schema:
            # Some runtimes only support json_object.
            body["response_format"] = {"type": "json_object"}
            r = self.http.post("/chat/completions", json=body)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"] or ""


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
    content = content.strip()
    if content.startswith("```"):
        content = content.strip("`").split("\n", 1)[-1]
    start, end = content.find("{"), content.rfind("}")
    data = json.loads(content[start : end + 1])
    facts = data.get("facts", [])
    return facts if isinstance(facts, list) else []


class LLMExtractor:
    def __init__(self, client: LLMClient):
        self.client = client
        self.name = f"llm:{client.model}"
        self.errors: list[str] = []
        self.seconds = 0.0

    def extract(self, bundle: ChartBundle) -> list[RawFact]:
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
        except (httpx.HTTPError, ValueError, KeyError) as e:
            self.errors.append(f"{doc.doc_id}: {e}")
            log.warning("extraction failed for %s: %s", doc.doc_id, e)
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
