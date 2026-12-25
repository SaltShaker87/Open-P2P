"""Web server: JSON API + one static page. Opened from any hospital browser; nothing installed on PCs."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from advisor_prep.ai_review import list_p2p_presets, list_presets, run_p2p_ai, run_secondary_ai
from advisor_prep.config import (
    DEFAULT_SANDBOX_CERT_PATH,
    DEFAULT_SANDBOX_KEY_PATH,
    MODEL_PROVIDERS,
    ROOT,
    SANDBOX_PATIENTS,
    SANDBOX_TEST_PATIENTS_URL,
    VALID_PROVIDERS,
    Settings,
    care_items,
    load_settings,
    normalize_thinking,
    resolved_thinking,
)
from advisor_prep.gather.base import GatherRequest
from advisor_prep.gather.synthetic import PasteGatherer, TestsetGatherer, list_testset
from advisor_prep.lenses.comment import decision_options, full_note, pa_comment
from advisor_prep.lenses.guideline import check_guideline
from advisor_prep.models import (
    REQUEST_TYPE_LABELS,
    ChartBundle,
    Coverage,
    Encounter,
    Patient,
    RequestType,
    Section,
    Sentence,
)
from advisor_prep.packet import TAG_RE, build_packet, canonical_tag, strip_tags, tag_source_text
from advisor_prep.payers import resolve_payer
from advisor_prep.pipeline import Brief, Extractor
from advisor_prep.postcall import (
    ARGUMENT_PICKS,
    EXCEL_COLUMNS,
    OUTCOMES,
    PostCallForm,
    deid_record,
    excel_row,
    excel_values,
    learning_stats,
)
from advisor_prep.reference import entry as ref_entry
from advisor_prep.reference import payer_entries
from advisor_prep.request_type import guess_request_type
from advisor_prep.rules.engine import RuleEngine
from advisor_prep.search import search
from advisor_prep.storage import Store
from advisor_prep.textutil import find_quote
from advisor_prep.timeline import hospital_day
from advisor_prep.updates import UpdateCoordinator, UpdateError, UpdateRefused, UpdateService
from advisor_prep.worker import BriefWorker, effective_settings, make_extractor

STATIC = Path(__file__).parent / "static"
COOKIE = "ap_session"
# Browsers will not attach this header to a form posted from another site.
CSRF_HEADER = "x-open-p2p"


class LoginBody(BaseModel):
    username: str
    password: str


class NewCase(BaseModel):
    source: str  # testset / paste / fhir
    nurse_message: str = ""
    free_text: str = ""
    testset_id: str | None = None
    patient_id: str | None = None
    encounter_id: str | None = None
    notes: str = ""
    patient_name: str = ""
    mrn: str = ""
    arrival: str = ""
    admit_order_time: str = ""
    admit_status: str = "inpatient"
    discharge: str = ""
    payer: str = ""
    plan: str = ""
    service: str = ""


class TypeBody(BaseModel):
    request_type: RequestType


class DecisionBody(BaseModel):
    decision: str
    monitoring: bool = False


class TextBody(BaseModel):
    text: str = Field(max_length=20000)


class AIReviewBody(BaseModel):
    preset: str | None = None
    question: str = Field(default="", max_length=8000)


class ModelSettingsBody(BaseModel):
    extractor: str  # "heuristic" or "llm"
    provider: str = "custom"
    base_url: str = ""
    model: str = ""
    api_key: str | None = None
    clear_api_key: bool = False
    timeout_seconds: float = Field(default=600.0, ge=5.0, le=3600.0)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    thinking: str | None = None


class ModelProbeBody(BaseModel):
    base_url: str = ""
    model: str = ""
    api_key: str | None = None
    clear_api_key: bool = False
    timeout_seconds: float = Field(default=20.0, ge=2.0, le=120.0)
    thinking: str | None = None


class FhirSettingsBody(BaseModel):
    client_id: str = ""
    private_key_path: str = ""
    base_url: str = ""
    token_url: str = ""


class UpdateSettingsBody(BaseModel):
    auto_check: bool
    repo: str = Field(min_length=1, max_length=140)


def _model_label(cur: Settings) -> str:
    if cur.extractor != "llm":
        return "Offline baseline"
    name = cur.model_name.strip()
    short = name.rsplit("/", 1)[-1] if name else "no model"
    if len(short) > 28:
        short = short[:27] + "…"
    return f"AI: {short}"


def _model_view(cur: Settings) -> dict[str, Any]:
    return {
        "extractor": cur.extractor,
        "provider": cur.model_provider,
        "base_url": cur.model_base_url,
        "model": cur.model_name,
        "has_api_key": bool(cur.model_api_key),
        "timeout_seconds": cur.model_timeout,
        "temperature": cur.model_temperature,
        "thinking": resolved_thinking(cur.model_thinking),
        "model_label": _model_label(cur),
        "data_mode": cur.data_mode,
        "local_only_enforced": not cur.synthetic_only,
        "providers": MODEL_PROVIDERS,
    }


def _fhir_view(cur: Settings) -> dict[str, Any]:
    default_key = ROOT / DEFAULT_SANDBOX_KEY_PATH
    key_path_str = cur.fhir_private_key_path.strip() or (DEFAULT_SANDBOX_KEY_PATH if default_key.exists() else "")
    resolved_key = (
        (Path(key_path_str) if Path(key_path_str).is_absolute() else (ROOT / key_path_str)) if key_path_str else None
    )
    key_exists = bool(resolved_key and resolved_key.exists())
    cert_path = ROOT / DEFAULT_SANDBOX_CERT_PATH
    cert_exists = cert_path.exists()
    cert_pem = cert_path.read_text().strip() if cert_exists else ""
    return {
        "base_url": cur.fhir_base_url,
        "token_url": cur.fhir_token_url,
        "client_id": cur.fhir_client_id,
        "private_key_path": key_path_str,
        "key_exists": key_exists,
        "cert_path": str(cert_path),
        "cert_exists": cert_exists,
        "cert_pem": cert_pem,
        "configured": bool(cur.fhir_client_id.strip() and key_exists),
        "sandbox_only": cur.synthetic_only,
        "sandbox_patients": SANDBOX_PATIENTS if cur.synthetic_only else [],
    }


def _dt(s: str) -> datetime | None:
    return datetime.fromisoformat(s.replace("T", " ")) if s.strip() else None


QUEUE_PAGE_SIZE = 100
QUEUE_PAGE_MAX = 500


def create_app(
    settings: Settings | None = None,
    store: Store | None = None,
    extractor_factory: Callable[[], Extractor] | None = None,
    sync_build: bool = False,
    start_background: bool = True,
    llm_transport: Any = None,
    fhir_transport: Any = None,
    update_service: UpdateService | None = None,
    check_updates: bool | None = None,
) -> FastAPI:
    settings = settings or load_settings()
    store = store or Store(settings.resolved_db_path())

    def current_settings() -> Settings:
        return effective_settings(settings, store)

    def default_extractor() -> Extractor:
        cur = current_settings()
        if cur.extractor == "llm" and llm_transport is not None:
            from advisor_prep.extract.llm import LLMClient, LLMExtractor

            return LLMExtractor(LLMClient(cur, transport=llm_transport))
        return make_extractor(cur)

    factory = extractor_factory or default_extractor
    worker = BriefWorker(store, settings, factory, sync=sync_build)
    engine = RuleEngine()
    updates = UpdateCoordinator(store, settings, update_service or UpdateService(ROOT))
    if check_updates is None:
        check_updates = start_background

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if start_background:
            worker.start()
            threading.Thread(target=_retention_loop, args=(store, settings), daemon=True, name="retention").start()
        if check_updates:
            updates.start_daily()
        yield
        updates.stop_daily()

    app = FastAPI(title="Open P2P", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.store = store
    app.state.settings = settings
    app.state.worker = worker
    app.state.updates = updates

    # Added first so it sits inside the header middleware and sees whole bodies, which lets
    # minimum_size work. No response carries the session token in its body (BREACH).
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

    @app.middleware("http")
    async def no_store(request: Request, call_next: Callable[[Request], Any]) -> Response:
        resp: Response = await call_next(request)
        # Nothing stored on personal computers: no browser caching of patient data.
        # The app's own files hold none, so the browser may keep them if it revalidates each time.
        static = request.url.path.startswith("/static/")
        resp.headers["Cache-Control"] = "no-cache" if static else "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        return resp

    def user(request: Request) -> dict[str, Any]:
        u = store.session_user(request.cookies.get(COOKIE))
        if not u:
            raise HTTPException(401, "Sign in required")
        return u

    def require_admin(u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        if not u.get("admin"):
            raise HTTPException(
                403,
                "Only an admin can do that. In practice mode, sign in as dev (the server was started with --dev-user).",
            )
        return u

    def require_csrf(request: Request) -> None:
        """Block a cross-site form post. The sign-in cookie is also SameSite=strict."""
        if request.headers.get(CSRF_HEADER) != "1":
            raise HTTPException(403, "Reload the page and try again. This action has to come from the Open P2P page.")
        origin = request.headers.get("origin")
        if origin is None:
            return
        parsed = urlparse(origin)
        host = request.headers.get("host")
        if parsed.scheme not in {"http", "https"} or not host or parsed.netloc != host:
            raise HTTPException(403, "This action was blocked because it did not come from this server.")

    def load(case_id: str) -> tuple[dict[str, Any], ChartBundle, Brief | None]:
        row = store.get_case(case_id)
        if not row:
            raise HTTPException(404, "Case not found")
        bundle = ChartBundle.model_validate_json(row["bundle_json"])
        brief = Brief.model_validate_json(row["brief_json"]) if row["brief_json"] else None
        return row, bundle, brief

    def need_brief(brief: Brief | None) -> Brief:
        if brief is None:
            raise HTTPException(409, "Brief not ready yet")
        return brief

    # ------------------------------------------------------------ pages & health

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "data_mode": settings.data_mode}

    @app.get("/api/auth/info")
    def auth_info() -> dict[str, Any]:
        return {
            "data_mode": settings.data_mode,
            "synthetic_dev_available": bool(settings.synthetic_only and store.has_user("dev")),
        }

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    # ------------------------------------------------------------ auth

    @app.post("/api/login")
    def login(body: LoginBody, response: Response) -> dict[str, Any]:
        token = store.login(body.username, body.password)
        if not token:
            time.sleep(0.3)
            raise HTTPException(401, "Wrong username or password")
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=12 * 3600)
        store.log_access(body.username, None, "sign in")
        return {"ok": True}

    @app.post("/api/login/dev")
    def login_dev(response: Response) -> dict[str, Any]:
        if not settings.synthetic_only:
            raise HTTPException(403, "Quick practice sign-in is disabled in real-patient mode.")
        token = store.login("dev", "dev")
        if not token:
            raise HTTPException(404, "Practice user is not enabled on this server.")
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=12 * 3600)
        store.log_access("dev", None, "sign in (quick practice)")
        return {"ok": True}

    @app.post("/api/logout")
    def logout(request: Request, response: Response) -> dict[str, Any]:
        tok = request.cookies.get(COOKIE)
        if tok:
            store.logout(tok)
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/me")
    def me(u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        return u

    @app.get("/api/config")
    def config(u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        cur = current_settings()
        dev = settings.dev_inputs and settings.synthetic_only
        fhir_info = _fhir_view(cur)
        return {
            "user": u,
            "data_mode": settings.data_mode,
            "dev_inputs": dev,
            "extractor": cur.extractor,
            "model_provider": cur.model_provider,
            "model_name": cur.model_name,
            "model_label": _model_label(cur),
            "fhir_configured": fhir_info["configured"],
            "sandbox_patients": SANDBOX_PATIENTS if settings.synthetic_only else [],
            "sandbox_patients_url": SANDBOX_TEST_PATIENTS_URL if settings.synthetic_only else "",
            "decisions": decision_options(),
            "request_types": [{"value": t.value, "label": lbl} for t, lbl in REQUEST_TYPE_LABELS.items()],
            "argument_picks": ARGUMENT_PICKS,
            "outcomes": OUTCOMES,
            "excel_columns": EXCEL_COLUMNS,
            "testset": list_testset() if dev else [],
            "ai_presets": list_presets(),
            "p2p_ai_presets": list_p2p_presets(),
            "update_available": bool(updates.view()["update_available"]),
        }

    # ------------------------------------------------------------ settings

    def _probe_settings(body: ModelProbeBody) -> Settings:
        from advisor_prep.extract.llm import normalize_base_url

        cur = current_settings()
        raw_url = body.base_url.strip() or cur.model_base_url
        try:
            url = normalize_base_url(raw_url)
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        if body.clear_api_key:
            key = ""
        elif body.api_key is not None and body.api_key != "":
            key = body.api_key
        else:
            key = cur.model_api_key
        overrides: dict[str, Any] = {
            "extractor": "llm",
            "base_url": url,
            "model": body.model.strip() if body.model.strip() else cur.model_name,
            "api_key": key,
            "timeout_seconds": body.timeout_seconds,
        }
        if body.thinking is not None:
            try:
                overrides["thinking"] = normalize_thinking(body.thinking)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
        return cur.with_model_overrides(overrides)

    @app.get("/api/settings/model")
    def get_model_settings(u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        del u
        return _model_view(current_settings())

    @app.get("/api/settings/model/presets")
    def model_presets(u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        """Local engine cards for Settings. Probes run together and give up after about a second."""
        from advisor_prep.extract.llm import PRESET_PROBE_TIMEOUT, probe_model_presets

        del u
        return {
            "presets": probe_model_presets(current_settings(), transport=llm_transport, timeout=PRESET_PROBE_TIMEOUT)
        }

    @app.put("/api/settings/model")
    def save_model_settings(body: ModelSettingsBody, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        from advisor_prep.extract.llm import is_local_endpoint, normalize_base_url

        if body.extractor not in ("heuristic", "llm"):
            raise HTTPException(422, "Extractor must be 'heuristic' or 'llm'.")
        if body.provider not in VALID_PROVIDERS:
            raise HTTPException(422, f"Unknown provider '{body.provider}'.")
        cur = current_settings()
        base_url = cur.model_base_url
        if body.base_url.strip():
            try:
                base_url = normalize_base_url(body.base_url)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
        elif body.extractor == "llm":
            try:
                base_url = normalize_base_url(base_url)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
        model_name = body.model.strip()
        if body.extractor == "llm":
            if not settings.synthetic_only and not is_local_endpoint(base_url):
                raise HTTPException(
                    403,
                    f"Real-data mode only allows AI servers on the local network (blocked {base_url}).",
                )
            if not model_name:
                raise HTTPException(422, "Enter a model name (or click Load models) before saving.")
        if body.clear_api_key:
            api_key = ""
        elif body.api_key is not None and body.api_key != "":
            api_key = body.api_key
        else:
            api_key = cur.model_api_key
        if body.thinking is None:
            thinking = resolved_thinking(cur.model_thinking)
        else:
            try:
                thinking = normalize_thinking(body.thinking)
            except ValueError as e:
                raise HTTPException(422, str(e)) from e
        saved = {
            "extractor": body.extractor,
            "provider": body.provider,
            "base_url": base_url,
            "model": model_name,
            "api_key": api_key,
            "timeout_seconds": body.timeout_seconds,
            "temperature": body.temperature,
            "thinking": thinking,
        }
        store.set_setting("model", saved, username=u["username"])
        suffix = f": {model_name}" if body.extractor == "llm" else ""
        store.log_access(u["username"], None, f"update model settings ({body.extractor}{suffix})")
        return _model_view(current_settings())

    @app.post("/api/settings/model/models")
    def list_endpoint_models(body: ModelProbeBody, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        from advisor_prep.extract.llm import LLMClient, LocalOnlyError, _friendly_http_error

        del u
        probe = _probe_settings(body)
        try:
            client = LLMClient(probe, transport=llm_transport)
            details = client.list_model_catalog(timeout=min(body.timeout_seconds, 15.0))
            return {
                "ok": True,
                "base_url": client.base_url,
                "models": [item["id"] for item in details],
                "details": details,
            }
        except LocalOnlyError as e:
            raise HTTPException(403, str(e)) from e
        except Exception as e:
            return {
                "ok": False,
                "base_url": probe.model_base_url,
                "models": [],
                "details": [],
                "error": _friendly_http_error(e, probe.model_base_url),
            }

    @app.post("/api/settings/model/test")
    def test_endpoint_model(body: ModelProbeBody, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        from advisor_prep.extract.llm import LLMClient, LocalOnlyError

        del u
        probe = _probe_settings(body)
        try:
            client = LLMClient(probe, transport=llm_transport)
        except LocalOnlyError as e:
            raise HTTPException(403, str(e)) from e
        return client.test_connection(timeout=body.timeout_seconds)

    def _fhir_candidate(body: FhirSettingsBody) -> Settings:
        from advisor_prep.gather.fhir import SANDBOX_PREFIX

        cur = current_settings()
        base_url = (
            body.base_url.strip() or cur.fhir_base_url or "https://fhir.epic.com/interconnect-fhir-oauth/api/FHIR/R4"
        )
        token_url = (
            body.token_url.strip() or cur.fhir_token_url or "https://fhir.epic.com/interconnect-fhir-oauth/oauth2/token"
        )
        if settings.synthetic_only and (
            not base_url.startswith(SANDBOX_PREFIX) or not token_url.startswith(SANDBOX_PREFIX)
        ):
            raise HTTPException(403, "Before IT approval only Epic's test environment (fhir.epic.com) is allowed.")
        key_path = body.private_key_path.strip() or cur.fhir_private_key_path.strip()
        if not key_path and (ROOT / DEFAULT_SANDBOX_KEY_PATH).exists():
            key_path = DEFAULT_SANDBOX_KEY_PATH
        return cur.with_fhir_overrides(
            {
                "base_url": base_url,
                "token_url": token_url,
                "client_id": body.client_id.strip(),
                "private_key_path": key_path,
            }
        )

    @app.get("/api/settings/fhir")
    def get_fhir_settings(u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        del u
        return _fhir_view(current_settings())

    @app.put("/api/settings/fhir")
    def save_fhir_settings(body: FhirSettingsBody, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        cand = _fhir_candidate(body)
        saved = {
            "base_url": cand.fhir_base_url,
            "token_url": cand.fhir_token_url,
            "client_id": cand.fhir_client_id,
            "private_key_path": cand.fhir_private_key_path,
        }
        store.set_setting("fhir", saved, username=u["username"])
        store.log_access(u["username"], None, "update Epic FHIR settings")
        return _fhir_view(current_settings())

    @app.post("/api/settings/fhir/test")
    def test_fhir_connection(body: FhirSettingsBody, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        from advisor_prep.gather.fhir import EpicFhirGatherer, FhirError

        del u
        cand = _fhir_candidate(body)
        try:
            gatherer = EpicFhirGatherer(cand, transport=fhir_transport)
        except FhirError as e:
            raise HTTPException(403, str(e)) from e
        sample = SANDBOX_PATIENTS[0]["id"] if settings.synthetic_only else None
        return gatherer.test_connection(sample_patient_id=sample)

    def _update_view(u: dict[str, Any]) -> dict[str, Any]:
        payload = updates.view()
        payload["admin"] = bool(u.get("admin"))
        return payload

    @app.get("/api/settings/updates")
    def get_updates(u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        return _update_view(u)

    @app.put("/api/settings/updates")
    def save_updates(
        body: UpdateSettingsBody, request: Request, u: dict[str, Any] = Depends(require_admin)
    ) -> dict[str, Any]:
        require_csrf(request)
        try:
            return {**updates.save_prefs(body.auto_check, body.repo, u["username"]), "admin": True}
        except UpdateError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/settings/updates/check")
    def check_updates_now(request: Request, u: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        require_csrf(request)
        try:
            updates.check(u["username"])
        except UpdateRefused as exc:
            raise HTTPException(409, str(exc)) from exc
        return _update_view(u)

    @app.post("/api/settings/updates/apply")
    def apply_update(request: Request, u: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        """Install the latest published commit. The body is ignored: the commit comes from GitHub."""
        require_csrf(request)
        if not updates.start_apply(u["username"]):
            raise HTTPException(409, "An update is already running.")
        store.log_access(u["username"], None, "update install")
        return _update_view(u)

    # ------------------------------------------------------------ queue

    @app.get("/api/cases")
    def cases(
        limit: int = Query(QUEUE_PAGE_SIZE, ge=1, le=QUEUE_PAGE_MAX),
        before: str | None = None,
        u: dict[str, Any] = Depends(user),
    ) -> dict[str, Any]:
        """One page of the queue, newest first, plus the whole Follow-up list and the total count."""
        del u
        cursor: tuple[str, str] | None = None
        if before is not None:
            created_at, sep, case_id = before.partition("|")
            if not (created_at and sep and case_id):
                raise HTTPException(422, "Invalid cursor")
            cursor = (created_at, case_id)
        # One extra row says whether there is another page.
        rows = store.list_cases(limit + 1, cursor)
        more = len(rows) > limit
        rows = rows[:limit]
        follow = store.follow_up_cases(date.today().isoformat())
        for r in (*rows, *follow):
            r["request_type_label"] = REQUEST_TYPE_LABELS.get(RequestType(r["request_type"]), r["request_type"])
        next_cursor = f"{rows[-1]['created_at']}|{rows[-1]['id']}" if more else None
        return {"cases": rows, "follow_up": follow, "total": store.count_cases(), "next_cursor": next_cursor}

    @app.post("/api/cases")
    def new_case(body: NewCase, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        dev = settings.dev_inputs and settings.synthetic_only
        req = GatherRequest(
            patient_id=body.patient_id or body.testset_id,
            encounter_id=body.encounter_id,
            nurse_message=body.nurse_message,
            free_text=body.free_text,
        )
        try:
            if body.source == "testset":
                if not dev:
                    raise HTTPException(403, "Synthetic test cases are for development only")
                bundle = TestsetGatherer().gather(req)
            elif body.source == "paste":
                if not dev:
                    raise HTTPException(403, "Pasted notes are for development only")
                arrival = _dt(body.arrival)
                if not arrival:
                    raise HTTPException(422, "Arrival date and time are required")
                g = PasteGatherer(
                    body.notes,
                    Patient(name=body.patient_name or "Synthetic, Patient", mrn=body.mrn or "SYN-PASTE"),
                    Encounter(
                        encounter_id="paste",
                        arrival=arrival,
                        admit_order_time=_dt(body.admit_order_time),
                        admit_status=body.admit_status or None,
                        discharge=_dt(body.discharge),
                        service_department=body.service or None,
                    ),
                    Coverage(payer_name=body.payer or "Unknown", plan_name=body.plan or None),
                )
                bundle = g.gather(req)
            elif body.source == "fhir":
                from advisor_prep.gather.fhir import EpicFhirGatherer, FhirError

                if body.payer.strip() and not dev:
                    raise HTTPException(403, "Manual payer override on Epic cases is for development only")
                try:
                    bundle = EpicFhirGatherer(current_settings(), transport=fhir_transport).gather(req)
                except FhirError as e:
                    raise HTTPException(422, str(e)) from e
                if body.payer.strip():
                    bundle.coverage = Coverage(
                        payer_name=body.payer.strip(),
                        plan_name=body.plan.strip() or bundle.coverage.plan_name,
                        secondary_payer=bundle.coverage.secondary_payer,
                    )
            else:
                raise HTTPException(422, f"Unknown source {body.source}")
        except (KeyError, ValueError) as e:
            raise HTTPException(422, str(e)) from e
        rtype = guess_request_type(bundle.nurse_message)
        cid = store.create_case(
            created_by=u["username"],
            source=bundle.source,
            patient_name=bundle.patient.name,
            mrn=bundle.patient.mrn,
            encounter_id=bundle.encounter.encounter_id,
            payer=resolve_payer(bundle.coverage).display,
            nurse_message=bundle.nurse_message,
            request_type=rtype.value,
            bundle_json=bundle.model_dump_json(),
        )
        store.log_access(u["username"], cid, "create case")
        worker.submit(cid)
        return {"id": cid, "request_type": rtype.value}

    @app.get("/api/cases/{case_id}")
    def get_case(case_id: str, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        row, bundle, brief = load(case_id)
        store.log_access(u["username"], case_id, "open case")
        out: dict[str, Any] = {
            k: row[k]
            for k in (
                "id",
                "status",
                "error",
                "source",
                "patient_name",
                "mrn",
                "payer",
                "payer_type",
                "request_type",
                "request_type_confirmed",
                "decision",
                "decision_at",
                "decided_by",
                "pa_comment",
                "monitoring",
                "follow_up_date",
                "last_reviewed_at",
                "final_determination",
                "created_at",
            )
        }
        out["request_type_label"] = REQUEST_TYPE_LABELS[RequestType(row["request_type"])]
        out["patient"] = bundle.patient.model_dump(mode="json")
        out["free_text"] = bundle.free_text
        if brief:
            out["brief"] = brief.model_dump(mode="json")
            out["changed"] = _changed_since(row, brief, engine).model_dump()
            out["learning"], _ = store.deid_derived(learning_stats)
            refs = {r for sec in [*brief.secondary.sections(), brief.p2p.payer_panel] for r in sec.refs}
            out["references"] = {r: ref_entry(r) for r in refs if ref_entry(r)}
            out["payer_references"] = [
                {"id": e["id"], "title": e["title"], "source": e.get("source")}
                for e in payer_entries(brief.payer_folder)
            ]
        return out

    @app.get("/api/cases/{case_id}/status")
    def case_status(case_id: str, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        del u
        row = store.case_status(case_id)
        if not row:
            raise HTTPException(404, "Case not found")
        return row

    @app.delete("/api/cases/{case_id}")
    def delete_case(case_id: str, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        load(case_id)
        store.delete_case(case_id)
        store.log_access(u["username"], case_id, "delete case")
        return {"ok": True}

    @app.post("/api/cases/{case_id}/request-type")
    def set_type(case_id: str, body: TypeBody, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        load(case_id)
        store.update_case(case_id, request_type=body.request_type.value, request_type_confirmed=1, status="queued")
        store.log_access(u["username"], case_id, f"confirm request type {body.request_type.value}")
        worker.submit(case_id, reuse_extraction=True)
        return {"ok": True}

    @app.post("/api/cases/{case_id}/rebuild")
    def rebuild(case_id: str, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        load(case_id)
        store.update_case(case_id, status="queued")
        store.log_access(u["username"], case_id, "rebuild brief")
        worker.submit(case_id)
        return {"ok": True}

    @app.post("/api/cases/{case_id}/decision")
    def decide(case_id: str, body: DecisionBody, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        _, _, brief = load(case_id)
        brief = need_brief(brief)
        if body.decision not in decision_options():
            raise HTTPException(422, "Unknown decision")
        comment, cited = pa_comment(brief, body.decision, u["display_name"], engine)
        note = full_note(brief, body.decision, u["display_name"])
        monitoring = body.monitoring or body.decision == "Monitoring"
        now = datetime.now()
        store.update_case(
            case_id,
            decision=body.decision,
            decision_at=now.isoformat(timespec="seconds"),
            decided_by=u["username"],
            pa_comment=comment,
            monitoring=int(monitoring),
            follow_up_date=(date.today() + timedelta(days=1)).isoformat() if monitoring else None,
            review_snapshot_json=json.dumps([f.fact_id for f in brief.facts]),
            last_reviewed_at=now.isoformat(timespec="seconds"),
        )
        store.log_access(u["username"], case_id, f"decision {body.decision}")
        return {"pa_comment": comment, "cited_fact_ids": cited, "full_note": note, "monitoring": monitoring}

    @app.get("/api/cases/{case_id}/search")
    def search_case(case_id: str, q: str, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        del u
        _, _, brief = load(case_id)
        brief = need_brief(brief)
        res = search(brief.visible_facts(), q)
        return res.model_dump(mode="json")

    @app.get("/api/cases/{case_id}/facts/{fact_id}/source")
    def fact_source(case_id: str, fact_id: str, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        _, bundle, brief = load(case_id)
        brief = need_brief(brief)
        f = brief.fact(fact_id)
        if not f:
            raise HTTPException(404, "Fact not found")
        store.log_access(u["username"], case_id, f"view source {fact_id}")
        text, span = f.quote, (0, len(f.quote))
        if f.source.kind == "note":
            doc = bundle.doc(f.source.ref_id)
            if doc:
                text = doc.text
                span = find_quote(f.quote, doc.text) or (0, 0)
        return {
            "fact": f.model_dump(mode="json"),
            "label": f.source.label,
            "author": f.source.author,
            "datetime": f.source.datetime.isoformat() if f.source.datetime else None,
            "kind": f.source.kind,
            "text": text,
            "start": span[0],
            "end": span[1],
        }

    @app.post("/api/cases/{case_id}/guideline")
    def guideline(case_id: str, body: TextBody, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        del u
        _, _, brief = load(case_id)
        brief = need_brief(brief)
        return {"criteria": [c.model_dump() for c in check_guideline(body.text, brief.visible_facts())]}

    def _handle_ai_endpoint(
        case_id: str,
        body: AIReviewBody,
        u: dict[str, Any],
        *,
        runner: Callable[..., dict[str, Any]],
        log_prefix: str,
    ) -> dict[str, Any]:
        from advisor_prep.extract.llm import LLMClient, LocalOnlyError, _friendly_http_error

        _, bundle, brief = load(case_id)
        brief = need_brief(brief)
        cur = current_settings()
        if not body.preset and not body.question.strip():
            raise HTTPException(422, "Enter a question or choose an AI button first.")
        if not cur.model_name.strip():
            raise HTTPException(
                503,
                "Model not reachable — no AI model is configured yet. "
                "Open Settings to connect your AI server and pick a model.",
            )
        try:
            client = LLMClient(cur, transport=llm_transport)
            res = runner(client, bundle, brief, preset_id=body.preset, question=body.question)
        except LocalOnlyError as e:
            raise HTTPException(403, str(e)) from e
        except ValueError as e:
            raise HTTPException(422, str(e)) from e
        except Exception as e:
            raise HTTPException(503, _friendly_http_error(e, cur.model_base_url, cur.model_name)) from e
        store.log_access(u["username"], case_id, f"{log_prefix} ({res['mode']})")
        checked_text = strip_tags(res.get("rule_text", res["answer"]))
        problems = engine.check_free_text(checked_text, brief.context(), secondary=False)
        return {**res, "rule_flags": [p.model_dump() for p in problems]}

    @app.get("/api/cases/{case_id}/packet-tags/{tag}")
    def packet_tag_source(case_id: str, tag: str, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        """The chart record behind one AI citation tag such as VIT-04 (tags are rebuilt deterministically)."""
        _, bundle, brief = load(case_id)
        brief = need_brief(brief)
        m = TAG_RE.fullmatch(tag.strip().upper())
        if not m:
            raise HTTPException(404, "Unknown citation tag")
        info = build_packet(bundle, brief, include_p2p_details=True).tags.get(canonical_tag(m.group(1), m.group(2)))
        if not info:
            raise HTTPException(404, "This tag is not in the patient packet")
        store.log_access(u["username"], case_id, f"view source {info.tag}")
        return {**info.public(), "text": tag_source_text(info, bundle)}

    @app.get("/api/cases/{case_id}/docs/{doc_id}/source")
    def doc_source(case_id: str, doc_id: str, quote: str = "", u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        """A whole note with one quoted sentence highlighted (evidence-map quotes that are not checked facts)."""
        _, bundle, _ = load(case_id)
        doc = bundle.doc(doc_id)
        if not doc:
            raise HTTPException(404, "This note is not in the gathered chart")
        store.log_access(u["username"], case_id, f"view source {doc_id}")
        span = (find_quote(quote, doc.text) if quote else None) or (0, 0)
        return {
            "label": f"{doc.doc_type} ({doc.author}, {doc.datetime:%Y-%m-%d %H:%M})",
            "author": doc.author,
            "datetime": doc.datetime.isoformat(),
            "day": max(1, hospital_day(doc.datetime, bundle.encounter.arrival)),
            "text": doc.text,
            "start": span[0],
            "end": span[1],
        }

    @app.post("/api/cases/{case_id}/ai-review")
    def ai_review(case_id: str, body: AIReviewBody, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        return _handle_ai_endpoint(case_id, body, u, runner=run_secondary_ai, log_prefix="ai review")

    @app.post("/api/cases/{case_id}/p2p-ai")
    def p2p_ai(case_id: str, body: AIReviewBody, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        return _handle_ai_endpoint(case_id, body, u, runner=run_p2p_ai, log_prefix="p2p ai")

    @app.post("/api/cases/{case_id}/ask")
    def ask(case_id: str, body: TextBody, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        from advisor_prep.extract.llm import LLMClient, LocalOnlyError, ModelOutputError, ask_question

        _, _, brief = load(case_id)
        brief = need_brief(brief)
        cur = current_settings()
        store.log_access(u["username"], case_id, "ask AI")
        facts_text = "\n".join(
            f"Day {f.hospital_day} {f.datetime:%m/%d %H:%M} [{f.category.value}] {f.statement} "
            f"(source: {f.source.label})"
            for f in brief.visible_facts()
        )
        try:
            client = LLMClient(cur, transport=llm_transport)
            answer = ask_question(client, body.text, facts_text)
        except LocalOnlyError as e:
            raise HTTPException(403, str(e)) from e
        except ModelOutputError as e:
            raise HTTPException(503, str(e)) from e
        except Exception as e:
            raise HTTPException(503, f"Model not reachable at {cur.model_base_url}: {type(e).__name__}") from e
        problems = engine.check_free_text(answer, brief.context())
        return {"answer": answer, "unchecked": True, "rule_flags": [p.model_dump() for p in problems]}

    @app.get("/api/cases/{case_id}/postcall")
    def postcall_get(case_id: str, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        row, bundle, brief = load(case_id)
        brief = need_brief(brief)
        form = PostCallForm(
            pa_name=u["display_name"],
            p2p_date=date.today().strftime("%m/%d/%Y"),
            service_department=bundle.encounter.service_department or "",
            denial_reason=bundle.free_text[:300],
        )
        logs = [
            {**json.loads(r["data_json"]), "excel_row": r["excel_row"], "created_at": r["created_at"]}
            for r in store.call_logs(case_id)
        ]
        return {
            "defaults": form.model_dump(),
            "preview": dict(zip(EXCEL_COLUMNS, excel_values(bundle, brief, form), strict=True)),
            "logs": logs,
            "final_determination": row["final_determination"],
        }

    @app.post("/api/cases/{case_id}/postcall")
    def postcall_save(case_id: str, form: PostCallForm, u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        _, bundle, brief = load(case_id)
        brief = need_brief(brief)
        bad = [fid for fid in form.accepted_fact_ids if not brief.fact(fid)]
        if bad:
            raise HTTPException(422, f"Unknown facts: {bad}")
        row_tsv = excel_row(bundle, brief, form)
        store.save_call_log(case_id, u["username"], form.model_dump(), row_tsv)
        store.save_deid(deid_record(bundle, brief, form))
        if form.final_determination.strip():
            store.update_case(
                case_id,
                final_determination=form.final_determination.strip(),
                final_determination_at=datetime.now().isoformat(timespec="seconds"),
            )
        store.log_access(u["username"], case_id, "post-call log")
        return {
            "excel_row": row_tsv,
            "columns": EXCEL_COLUMNS,
            "values": dict(zip(EXCEL_COLUMNS, row_tsv.split("\t"), strict=True)),
        }

    # ------------------------------------------------------------ records

    @app.get("/api/access-log")
    def access(u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        del u
        return {"entries": store.access_log()}

    @app.get("/api/rejections")
    def rejections(u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        del u
        return {"entries": store.rejections()}

    @app.get("/api/learning")
    def learning(u: dict[str, Any] = Depends(user)) -> dict[str, Any]:
        del u
        labels = {it["id"]: it.get("label", it["id"]) for it in care_items()}
        stats, records = store.deid_derived(learning_stats)
        return {
            "items": [{"id": k, "label": labels.get(k, k), **v} for k, v in sorted(stats.items())],
            "records": records,
        }

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    return app


def _changed_since(row: dict[str, Any], brief: Brief, engine: RuleEngine) -> Section:
    """For Monitoring cases: facts that are new since the advisor's last review."""
    sec = Section(key="changed", title="What changed since your last review")
    if not row.get("review_snapshot_json") or not row.get("monitoring"):
        return sec
    seen = set(json.loads(row["review_snapshot_json"]))
    ctx = brief.context()
    for f in brief.visible_facts():
        if f.fact_id in seen or f.category.value == "encounter":
            continue
        s = Sentence(text=f"Day {f.hospital_day} {f.datetime:%H:%M}: {f.statement}.", fact_ids=[f.fact_id])
        if not engine.check_sentence(s, ctx, "secondary"):
            sec.sentences.append(s)
    if not sec.sentences:
        sec.sentences.append(Sentence(text="No new facts since your last review.", framing=True))
    return sec


def _retention_loop(store: Store, settings: Settings) -> None:
    while True:
        with contextlib.suppress(Exception):  # keep the loop alive; the next pass retries
            store.purge(settings.retention_days_after_final, settings.retention_max_age_days)
        time.sleep(6 * 3600)
