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
    from .config import Secrets
    from .db import Database
    from .eurostat import EurostatClient
    from .ingest import Ingestor
    from .scheduler import Scheduler

    cfg = load_config(args.config)
    secrets = Secrets()
    db = Database(
        secrets.database_url.get_secret_value(), archive_dir=cfg.server.data_dir / "raw"
    )
    calendar = ReleaseCalendar(cfg)
    ingestor = Ingestor(cfg, EurostatClient(cfg.eurostat), db, cfg.server.data_dir)
    scheduler = Scheduler(cfg, ingestor, db, calendar)
    await db.open()
    try:
        if args.calendar or not (cfg.server.data_dir / "scope.json").exists():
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
        return 0 if report.ok else 1
    finally:
        await calendar.aclose()
        await db.close()


async def _status() -> int:
    from .config import Secrets
    from .db import Database

    secrets = Secrets()
    db = Database(secrets.database_url.get_secret_value())
    await db.open()
    try:
        out = {
            "tables": {
                t: await db.table_summary(t, "year" if t == "hicp_weights" else "period")
                for t in ("hicp_latest", "hicp_weights", "ppi", "import_prices")
            },
            "latest_periods": await db.latest_periods(),
            "dataset_updated": await db.stamps(),
            "runs": await db.recent_runs(5),
        }
        print(json.dumps(out, indent=1))
        return 0
    finally:
        await db.close()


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
    return asyncio.run(_status())


if __name__ == "__main__":
    sys.exit(main())
