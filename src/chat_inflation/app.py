"""FastAPI application: static SPA + bundle, status, guarded SQL query, LLM proxy, scheduler."""

import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .calendar import ReleaseCalendar
from .config import AppConfig, Secrets, load_config
from .eurostat import EurostatClient
from .ingest import Ingestor
from .llm import LLMProxy, PromptBuilder
from .query import QueryService
from .scheduler import Scheduler
from .store import Store

logger = logging.getLogger(__name__)


class BundleState:
    """What the server needs from the latest web bundle: system prompt inputs + releases."""

    def __init__(self) -> None:
        self.meta: dict[str, Any] = {}
        self.labels: dict[str, dict[str, str]] = {}
        self.manifest: dict[str, Any] = {}


def _configure_logging() -> None:
    """Application logs at INFO with our own handler (uvicorn only configures its loggers)."""
    app_logger = logging.getLogger("chat_inflation")
    if not app_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        app_logger.addHandler(handler)
    app_logger.setLevel(logging.INFO)
    app_logger.propagate = False  # the CLI's basicConfig root handler would duplicate lines
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def create_app(cfg: AppConfig | None = None, *, enable_scheduler: bool | None = None) -> FastAPI:
    _configure_logging()
    cfg = cfg or load_config()
    secrets = Secrets()
    store = Store(cfg.server.data_dir)
    client = EurostatClient(cfg.eurostat)
    calendar = ReleaseCalendar(cfg)
    ingestor = Ingestor(cfg, client, store)
    queries = QueryService(cfg, store)
    prompt_builder = PromptBuilder(cfg)
    proxy = LLMProxy(cfg, secrets, prompt_builder.build({}, {}, {}))
    scheduler = Scheduler(cfg, ingestor, store, calendar)
    state = BundleState()
    if enable_scheduler is None:
        enable_scheduler = os.environ.get("CHAT_INFLATION_SCHEDULER", "1") != "0"

    def load_bundle_state() -> None:
        manifest_path = store.web_dir / "manifest.json"
        if not manifest_path.exists():
            return
        state.manifest = json.loads(manifest_path.read_text())
        files = state.manifest.get("files", {})
        meta_file = files.get("meta", {}).get("file")
        labels_file = files.get("labels", {}).get("file")
        if meta_file and (store.web_dir / meta_file).exists():
            state.meta = json.loads((store.web_dir / meta_file).read_text())
        if labels_file and (store.web_dir / labels_file).exists():
            state.labels = json.loads((store.web_dir / labels_file).read_text())
        proxy.set_prompt(
            prompt_builder.build(state.meta, state.labels, queries.tables_description())
        )

    async def on_bundle(manifest: dict[str, Any]) -> None:
        load_bundle_state()
        await _refresh_query_engine()

    async def _refresh_query_engine() -> None:
        await _to_thread(queries.refresh)
        releases = [
            {"day": e.day.isoformat(), "kind": e.kind, "title": e.title, "at": e.at.isoformat()}
            for e in await store.releases()
        ]
        await _to_thread(queries.set_releases, releases)
        proxy.set_prompt(
            prompt_builder.build(state.meta, state.labels, queries.tables_description())
        )

    scheduler.on_bundle(on_bundle)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await _to_thread(queries.open)
        load_bundle_state()
        await _refresh_query_engine()
        if enable_scheduler:
            await scheduler.start()
        logger.info("chat-inflation %s ready (scheduler=%s)", __version__, enable_scheduler)
        yield
        scheduler.shutdown()
        await proxy.aclose()
        await calendar.aclose()

    app = FastAPI(
        title="chat-inflation",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
    )
    app.state.cfg = cfg
    app.state.store = store
    app.state.queries = queries
    app.state.proxy = proxy
    app.state.scheduler = scheduler
    app.state.ingestor = ingestor
    app.state.bundle = state

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type"],
    )

    @app.middleware("http")
    async def cache_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/data/"):
            if request.url.path.endswith("manifest.json"):
                response.headers["Cache-Control"] = "no-cache"
            else:
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

    web_dir: Path = cfg.server.web_dir
    index = web_dir / "index.html"

    if not index.exists():

        @app.get("/", include_in_schema=False)
        async def index_route():
            return JSONResponse(
                {"name": "chat-inflation", "version": __version__, "hint": "web/ not built yet"}
            )

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "version": __version__}

    @app.get("/api/status")
    async def status():
        return {
            "version": __version__,
            "generated_at": state.meta.get("generated_at"),
            "latest_periods": state.meta.get("latest_periods"),
            "dataset_updated": state.meta.get("dataset_updated"),
            "tables": state.meta.get("tables"),
            "next_releases": state.meta.get("next_releases"),
            "runs": await store.recent_runs(10),
            "jobs": scheduler.jobs if enable_scheduler else [],
        }

    @app.post("/api/query")
    async def query_route(request: Request):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"error": "Invalid JSON body."})
        sql = body.get("sql") if isinstance(body, dict) else None
        if not isinstance(sql, str) or not sql.strip():
            return JSONResponse(status_code=422, content={"error": "sql (string) is required."})
        result = await queries.execute(sql)
        return JSONResponse(result.to_json())

    @app.post("/api/chat")
    async def chat_route(request: Request):
        return await proxy.chat(request)

    @app.post("/api/admin/refresh")
    async def admin_refresh(request: Request):
        token = os.environ.get("ADMIN_TOKEN", "")
        supplied = request.headers.get("X-Admin-Token", "")
        if not token or supplied != token:
            return JSONResponse(status_code=403, content={"error": "Forbidden."})
        body = await request.json() if request.headers.get("content-length", "0") != "0" else {}
        if isinstance(body, dict) and body.get("full"):
            await scheduler.full_refresh()
            return {"started": "full refresh done"}
        await scheduler.refresh_calendar()
        await scheduler.safety_check()
        return {"status": "done", "jobs": scheduler.jobs}

    if store.web_dir.exists():
        app.mount("/data", StaticFiles(directory=store.web_dir), name="bundle")
    if web_dir.exists():
        # Static SPA last: explicit routes above (/api/*, /healthz, /data/*) take precedence.
        app.mount("/", StaticFiles(directory=web_dir, html=True), name="web")

    return app


async def _to_thread(fn, *args):
    import asyncio

    return await asyncio.to_thread(fn, *args)


app = create_app  # uvicorn calls this factory (``uvicorn chat_inflation.app:app``)


def main() -> None:  # pragma: no cover
    import uvicorn

    cfg = load_config()
    uvicorn.run(
        "chat_inflation.app:app", host=cfg.server.host, port=cfg.server.port, log_level="info"
    )
