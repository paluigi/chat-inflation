"""Eurostat release calendar: ICS feed → release events that drive the ingest schedule.

Ported from congiuntura-live's ``EurostatCollector``. Eurostat events are date-only
(``DTSTART;VALUE=DATE``); releases are published at 11:00 Brussels time.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import httpx
import icalendar

from .config import AppConfig

logger = logging.getLogger(__name__)
BRUSSELS = ZoneInfo("Europe/Brussels")


@dataclass(frozen=True, slots=True)
class ReleaseEvent:
    day: date
    kind: str
    title: str
    at: datetime  # UTC instant of the release (11:00 Brussels)

    @property
    def uid(self) -> str:
        return f"{self.day.isoformat()}|{self.title}"


class ReleaseCalendar:
    def __init__(self, cfg: AppConfig) -> None:
        self._cfg = cfg
        self._rules = {rule.title: rule.kind for rule in cfg.calendar.events}
        self._client = httpx.AsyncClient(
            headers={"User-Agent": cfg.eurostat.user_agent}, timeout=60, follow_redirects=True
        )

    def parse(self, ics_text: str) -> list[ReleaseEvent]:
        """Pure parsing: every configured event in the feed, sorted by date."""
        events: list[ReleaseEvent] = []
        calendar = icalendar.Calendar.from_ical(ics_text)
        for component in calendar.walk("VEVENT"):
            summary = str(component.get("SUMMARY", "")).strip()
            kind = self._rules.get(summary)
            if kind is None:
                continue
            dtstart = component.get("DTSTART")
            if dtstart is None:
                continue
            start = dtstart.dt
            if isinstance(start, datetime):
                at = (
                    start.astimezone(UTC)
                    if start.tzinfo
                    else start.replace(tzinfo=BRUSSELS).astimezone(UTC)
                )
                day = at.date()
            else:
                day = start
                at = datetime.combine(day, time(11, 0), tzinfo=BRUSSELS).astimezone(UTC)
            events.append(ReleaseEvent(day=day, kind=kind, title=summary, at=at))
        return sorted(events, key=lambda e: (e.day, e.title))

    async def fetch(self) -> list[ReleaseEvent]:
        response = await self._client.get(self._cfg.eurostat.calendar_ics_url)
        response.raise_for_status()
        return self.parse(response.text)

    async def aclose(self) -> None:
        await self._client.aclose()
