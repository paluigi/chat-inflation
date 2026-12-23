"""FastAPI application: static SPA, status, guarded SQL query, server-side chat agent, scheduler."""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .agent import Agent
from .calendar import ReleaseCalendar
from .config import AppConfig, Secrets, load_config
from .db import Database
from .eurostat import EurostatClient
from .ingest import Ingestor
from .llm import LLMClient, LLMError, PromptBuilder, RateLimiter
from .query import QueryService
from .scheduler import Scheduler

logger = logging.getLogger(__name__)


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
    db = Database(
        secrets.database_url.get_secret_value(), archive_dir=Path(cfg.server.data_dir) / "raw"
    )
    client = EurostatClient(cfg.eurostat)
    calendar = ReleaseCalendar(cfg)
    ingestor = Ingestor(cfg, client, db, Path(cfg.server.data_dir))
    queries = QueryService(cfg, db)
    prompt_builder = PromptBuilder(cfg)
    llm = LLMClient(cfg, secrets)
    agent = Agent(cfg, llm, queries, db, prompt_builder.build({}, {}, queries.tables_description()))
    scheduler = Scheduler(cfg, ingestor, db, calendar)
    if enable_scheduler is None:
        enable_scheduler = os.environ.get("CHAT_INFLATION_SCHEDULER", "1") != "0"
    global_limiter = RateLimiter(cfg.agent.global_per_minute)
    per_ip: dict[str, RateLimiter] = {}

    async def refresh_context() -> None:
        """Reload prompt inputs from the database (after startup and after each ingest)."""
        labels = await db.read_labels()
        latest = await db.latest_periods()
        releases = await db.releases(since=datetime.now(UTC).date())
        meta = {
            "latest_periods": latest,
            "next_releases": [
                {"day": r["day"], "kind": r["kind"], "title": r["title"]} for r in releases[:12]
            ],
        }
        agent.set_prompt(prompt_builder.build(meta, labels, queries.tables_description()))

    scheduler.on_refresh(refresh_context)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await db.open()
        await refresh_context()
        if enable_scheduler:
            await scheduler.start()
        logger.info("chat-inflation %s ready (scheduler=%s)", __version__, enable_scheduler)
        yield
        scheduler.shutdown()
        await calendar.aclose()
        await llm.aclose()
        await db.close()

    app = FastAPI(title="chat-inflation", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.cfg = cfg
    app.state.db = db
    app.state.queries = queries
    app.state.agent = agent
    app.state.llm = llm
    app.state.scheduler = scheduler
    app.state.ingestor = ingestor

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type"],
    )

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
        today = datetime.now(UTC).date()
        releases = await db.releases(since=today)
        return {
            "version": __version__,
            "latest_periods": await db.latest_periods(),
            "dataset_updated": await db.stamps(),
            "tables": {
                t: await db.table_summary(t, "year" if t == "hicp_weights" else "period")
                for t in ("hicp_latest", "hicp_weights", "ppi", "import_prices")
            },
            "next_releases": [
                {"day": r["day"], "kind": r["kind"], "title": r["title"]} for r in releases[:12]
            ],
            "runs": await db.recent_runs(10),
            "jobs": scheduler.jobs if enable_scheduler else [],
        }

    @app.get("/api/labels")
    async def labels_route():
        return await db.read_labels()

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

    @app.post("/api/agent")
    async def agent_route(request: Request):
        ip = request.client.host if request.client else "unknown"
        if not global_limiter.allow():
            return JSONResponse(status_code=429, content={"error": "Rate limit exceeded, try again shortly."})
        limiter = per_ip.setdefault(ip, RateLimiter(cfg.agent.per_ip_per_minute))
        if len(per_ip) > 5000:
            per_ip.clear()
        if not limiter.allow():
            return JSONResponse(status_code=429, content={"error": "Rate limit exceeded, try again shortly."})
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"error": "Invalid JSON body."})
        messages = body.get("messages") if isinstance(body, dict) else None
        if not isinstance(messages, list) or not any(
            isinstance(m, dict) and m.get("role") == "user" for m in messages
        ):
            return JSONResponse(
                status_code=422,
                content={"error": "messages must be a list with at least one user message."},
            )

        labels = await db.read_labels()
        latest = await db.latest_periods()
        releases = await db.releases(since=datetime.now(UTC).date())
        next_releases = [{"day": r["day"], "kind": r["kind"], "title": r["title"]} for r in releases[:12]]
        queue: asyncio.Queue = asyncio.Queue()

        async def run() -> None:
            try:
                await agent.run(messages, labels, latest, next_releases, queue.put_nowait)
            except LLMError as error:
                queue.put_nowait({"type": "error", "message": str(error)})
            except Exception:  # noqa: BLE001 — never leak internals to the browser
                logger.exception("agent loop failed")
                queue.put_nowait({"type": "error", "message": "Internal error while answering."})
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(run())

        async def event_stream():
            try:
                while True:
                    event = await queue.get()
                    if event is None:
                        break
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            finally:
                await task

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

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

    if web_dir.exists():
        # Static SPA last: explicit routes above (/api/*, /healthz) take precedence.
        app.mount("/", StaticFiles(directory=web_dir, html=True), name="web")

    return app


app = create_app  # uvicorn calls this factory (``uvicorn chat_inflation.app:app``)


def main() -> None:  # pragma: no cover
    import uvicorn

    cfg = load_config()
    uvicorn.run(
        "chat_inflation.app:app", host=cfg.server.host, port=cfg.server.port, log_level="info"
    )
