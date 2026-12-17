"""Background brief builder (spec 5: precompute). One worker, since the Spark runs one model."""

from __future__ import annotations

import json
import logging
import queue
import threading
from collections.abc import Callable

from advisor_prep.config import Settings
from advisor_prep.extract.heuristic import HeuristicExtractor
from advisor_prep.models import ChartBundle, RawFact, RequestType
from advisor_prep.pipeline import Brief, Extractor, build_brief
from advisor_prep.storage import Store

log = logging.getLogger(__name__)


def make_extractor(settings: Settings) -> Extractor:
    if settings.extractor == "llm":
        from advisor_prep.extract.llm import LLMClient, LLMExtractor

        return LLMExtractor(LLMClient(settings))
    return HeuristicExtractor()


class _CachedExtractor:
    """Replays previously extracted facts so a request-type change re-renders without re-running the model."""

    def __init__(self, name: str, raws: list[RawFact]):
        self.name = name
        self.raws = raws
        self.errors: list[str] = []

    def extract(self, bundle: ChartBundle) -> list[RawFact]:
        del bundle
        return self.raws


class _RecordingExtractor:
    def __init__(self, inner: Extractor):
        self.inner = inner
        self.name = inner.name
        self.raws: list[RawFact] = []

    @property
    def errors(self) -> list[str]:
        return list(getattr(self.inner, "errors", []))

    def extract(self, bundle: ChartBundle) -> list[RawFact]:
        self.raws = self.inner.extract(bundle)
        return self.raws


def effective_settings(base: Settings, store: Store) -> Settings:
    return base.with_model_overrides(store.get_setting("model")).with_fhir_overrides(store.get_setting("fhir"))


def build_case(
    store: Store,
    settings: Settings,
    case_id: str,
    extractor_factory: Callable[[], Extractor],
    reuse_extraction: bool = False,
) -> Brief | None:
    row = store.get_case(case_id)
    if not row:
        return None
    store.update_case(case_id, status="building", error=None)
    try:
        current = effective_settings(settings, store)
        bundle = ChartBundle.model_validate_json(row["bundle_json"])
        cached = row.get("raw_facts_json")
        if reuse_extraction and cached:
            data = json.loads(cached)
            ext: Extractor = _CachedExtractor(data["extractor"], [RawFact.model_validate(r) for r in data["raws"]])
            recorder = None
        else:
            recorder = _RecordingExtractor(extractor_factory())
            ext = recorder
        brief = build_brief(bundle, ext, RequestType(row["request_type"]), current)
        fields: dict[str, object] = {
            "status": "ready",
            "brief_json": brief.model_dump_json(),
            "payer": brief.payer,
            "payer_type": brief.payer_type,
            "hospital_day": brief.secondary.header.hospital_day,
        }
        if recorder is not None:
            fields["raw_facts_json"] = json.dumps(
                {"extractor": recorder.name, "raws": [r.model_dump(mode="json") for r in recorder.raws]}
            )
            store.log_rejections(case_id, brief.extractor, [v.model_dump() for v in brief.rejections])
        store.update_case(case_id, **fields)
        return brief
    except Exception as e:  # the case must show the error instead of hanging in "building"
        log.exception("brief build failed for %s", case_id)
        store.update_case(case_id, status="error", error=f"{type(e).__name__}: {e}")
        return None


class BriefWorker:
    def __init__(
        self, store: Store, settings: Settings, extractor_factory: Callable[[], Extractor], sync: bool = False
    ):
        self.store = store
        self.settings = settings
        self.factory = extractor_factory
        self.sync = sync
        self.q: queue.Queue[tuple[str, bool]] = queue.Queue()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self.sync or self._thread:
            return
        self._thread = threading.Thread(target=self._run, name="brief-worker", daemon=True)
        self._thread.start()

    def submit(self, case_id: str, reuse_extraction: bool = False) -> None:
        if self.sync:
            build_case(self.store, self.settings, case_id, self.factory, reuse_extraction)
        else:
            self.q.put((case_id, reuse_extraction))

    def _run(self) -> None:
        while True:
            case_id, reuse = self.q.get()
            build_case(self.store, self.settings, case_id, self.factory, reuse)
            self.q.task_done()
