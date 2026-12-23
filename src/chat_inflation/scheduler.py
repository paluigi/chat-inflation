"""Scheduler: calendar-driven release jobs, daily safety check, weekly full refresh."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from .calendar import ReleaseCalendar, ReleaseEvent
from .config import AppConfig
from .ingest import HICP_GROUP_FOR_KIND, Ingestor
from .store import Store

logger = logging.getLogger(__name__)


async def _run_logged(store: Store, mode: str, group: str, coro) -> Any:
    run_id = await store.start_run(mode, group)
    try:
        result = await coro()
    except Exception as error:  # noqa: BLE001 — the loop must survive any job failure
        logger.exception("%s %s failed", mode, group)
        await store.finish_run(run_id, "error", 0, str(error))
        return None
    rows = getattr(result, "rows", 0)
    message = "" if not hasattr(result, "errors") else "; ".join(result.errors[:5])
    await store.finish_run(run_id, "ok" if not message else "partial", rows, message)
    return result


class Scheduler:
    def __init__(
        self, cfg: AppConfig, ingestor: Ingestor, store: Store, calendar: ReleaseCalendar
    ) -> None:
        self._cfg = cfg
        self._ing = ingestor
        self._store = store
        self._calendar = calendar
        self._scheduler = AsyncIOScheduler(timezone="UTC")
        self._on_bundle: Any = None  # async callback(manifest) after each rebuild

    def on_bundle(self, callback) -> None:
        self._on_bundle = callback

    async def rebuild_bundle(self) -> None:
        manifest = await self._ing.build_web_bundle(await self._store.releases())
        if self._on_bundle:
            await self._on_bundle(manifest)
        return manifest

    # --- jobs ------------------------------------------------------------------------------

    async def refresh_calendar(self) -> list[ReleaseEvent]:
        events = await self._calendar.fetch()
        await self._store.save_releases(events)
        self.schedule_release_jobs(events)
        logger.info("calendar refreshed: %d events", len(events))
        return events

    async def release_job(self, event: ReleaseEvent) -> None:
        """Poll Eurostat until the dataset for this release is newer than our last ingest."""
        ing_cfg = self._cfg.ingest
        group = HICP_GROUP_FOR_KIND.get(event.kind)
        if group is None:
            return
        deadline = datetime.now(UTC) + timedelta(hours=ing_cfg.max_poll_hours)
        while datetime.now(UTC) < deadline:
            stale = await self._ing.stale_flows(group)
            if stale:
                logger.info("release %s %s: fresh data in %s", event.kind, event.day, stale)
                await _run_logged(
                    self._store, "release", group, lambda: self._ing.ingest(group, full=False)
                )
                await self.rebuild_bundle()
                return
            await asyncio.sleep(ing_cfg.poll_interval_minutes * 60)
        logger.warning(
            "release %s %s: no fresh data after %sh", event.kind, event.day, ing_cfg.max_poll_hours
        )

    async def safety_check(self) -> list[str]:
        stale = await self._ing.stale_flows("all")
        groups = sorted({self._group_for_flow(flow) for flow in stale} - {None})
        for group in groups:
            await _run_logged(
                self._store, "safety", group, lambda g=group: self._ing.ingest(g, full=False)
            )
        if groups:
            await self.rebuild_bundle()
        return stale

    async def full_refresh(self) -> None:
        await _run_logged(self._store, "full", "all", lambda: self._ing.ingest("all", full=True))
        await self.rebuild_bundle()

    def _group_for_flow(self, flow: str) -> str | None:
        for group in ("hicp", "ppi", "import_prices"):
            if flow in self._ing.flows_for_group(group):
                return group
        return None

    # --- wiring ----------------------------------------------------------------------------

    def schedule_release_jobs(self, events: list[ReleaseEvent] | None = None) -> int:
        """One-shot jobs at (release time + delay) for every event in the next 60 days."""
        if events is None:
            return 0
        now = datetime.now(UTC)
        delay = timedelta(minutes=self._cfg.ingest.release_delay_minutes)
        scheduled = 0
        for event in events:
            run_at = event.at + delay
            if run_at < now or run_at > now + timedelta(days=60):
                continue
            self._scheduler.add_job(
                self.release_job,
                trigger=DateTrigger(run_date=run_at),
                args=[event],
                id=f"release:{event.uid}",
                replace_existing=True,
                misfire_grace_time=3600,
                max_instances=1,
                coalesce=True,
            )
            scheduled += 1
        return scheduled

    async def start(self) -> None:
        ing = self._cfg.ingest
        self._scheduler.add_job(
            self.refresh_calendar,
            CronTrigger.from_crontab(ing.calendar_refresh_cron, timezone="UTC"),
            id="calendar",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
        self._scheduler.add_job(
            self.safety_check,
            CronTrigger.from_crontab(ing.safety_check_cron, timezone="UTC"),
            id="safety",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
        self._scheduler.add_job(
            self.full_refresh,
            CronTrigger.from_crontab(ing.full_refresh_cron, timezone="UTC"),
            id="full",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
        self._scheduler.start()
        if ing.run_on_start:
            self._scheduler.add_job(
                self.on_start,
                trigger=DateTrigger(run_date=datetime.now(UTC) + timedelta(seconds=5)),
                id="on_start",
                replace_existing=True,
            )
        logger.info("scheduler started")

    async def on_start(self) -> None:
        """Boot: calendar → full refresh if the mirror is empty → bundle → release jobs."""
        try:
            events = await self.refresh_calendar()
            if not self._store.partition_geos("hicp_latest"):
                await self.full_refresh()
            else:
                await self.safety_check()
            self.schedule_release_jobs(events)
        except Exception:  # noqa: BLE001
            logger.exception("startup sequence failed")

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    @property
    def jobs(self) -> list[dict[str, Any]]:
        out = []
        for job in self._scheduler.get_jobs():
            out.append(
                {
                    "id": job.id,
                    "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
                }
            )
        return out
