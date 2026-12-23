"""Command-line entry point: serve the app or run ingest tasks by hand."""

import argparse
import asyncio
import json
import logging
import sys

from .config import load_config


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def _ingest(args: argparse.Namespace) -> int:
    from .calendar import ReleaseCalendar
    from .eurostat import EurostatClient
    from .ingest import Ingestor
    from .scheduler import Scheduler
    from .store import Store

    cfg = load_config(args.config)
    store = Store(cfg.server.data_dir)
    calendar = ReleaseCalendar(cfg)
    ingestor = Ingestor(cfg, EurostatClient(cfg.eurostat), store)
    scheduler = Scheduler(cfg, ingestor, store, calendar)
    try:
        if args.calendar or not (store.root / "scope.json").exists():
            await scheduler.refresh_calendar()
        tables = tuple(args.tables.split(",")) if args.tables else None
        report = await ingestor.ingest(args.group, full=not args.incremental, only_tables=tables)
        print(
            json.dumps(
                {
                    "group": report.group,
                    "mode": report.mode,
                    "rows": report.rows,
                    "slices": report.slices,
                    "errors": report.errors,
                    "updated": report.updated,
                    "seconds": round(
                        (report.finished_at or report.started_at).timestamp()
                        - report.started_at.timestamp(),
                        1,
                    ),
                },
                indent=1,
            )
        )
        if not args.no_bundle:
            manifest = await scheduler.rebuild_bundle()
            print("bundle:", {k: v["file"] for k, v in manifest["files"].items()})
        return 0 if report.ok else 1
    finally:
        await calendar.aclose()


async def _status(args: argparse.Namespace) -> int:
    from .store import Store

    cfg = load_config(args.config)
    store = Store(cfg.server.data_dir)
    manifest_path = store.web_dir / "manifest.json"
    out: dict = {
        "partitions": {
            t: len(store.partition_geos(t))
            for t in (
                "hicp_latest",
                "hicp_first_release",
                "hicp_weights",
                "hicp_contributions",
                "ppi",
                "import_prices",
            )
        }
    }
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        meta_file = manifest["files"]["meta"]["file"]
        out["meta"] = json.loads((store.web_dir / meta_file).read_text())
    out["runs"] = await store.recent_runs(5)
    print(json.dumps(out, indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="chat-inflation", description="Eurostat price-statistics mirror + chat"
    )
    parser.add_argument("--config", default="config/app.toml")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the web app")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--no-scheduler", action="store_true")
    ingest = sub.add_parser("ingest", help="download data (full by default)")
    ingest.add_argument("--group", default="all", choices=["all", "hicp", "ppi", "import_prices"])
    ingest.add_argument("--tables", default=None, help="comma-separated table names")
    ingest.add_argument("--incremental", action="store_true")
    ingest.add_argument(
        "--calendar", action="store_true", help="refresh the release calendar first"
    )
    ingest.add_argument("--no-bundle", action="store_true")
    sub.add_parser("status", help="show mirror status")
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    if args.command == "serve":
        import os

        import uvicorn

        cfg = load_config(args.config)
        if args.no_scheduler:
            os.environ["CHAT_INFLATION_SCHEDULER"] = "0"
        uvicorn.run(
            "chat_inflation.app:app",
            host=args.host or cfg.server.host,
            port=args.port or cfg.server.port,
            log_level="info",
        )
        return 0
    if args.command == "ingest":
        return asyncio.run(_ingest(args))
    return asyncio.run(_status(args))


if __name__ == "__main__":
    sys.exit(main())
