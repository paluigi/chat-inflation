"""Eurostat dissemination API client: JSON-stat responses → long-format Polars frames.

The SDMX 2.1 REST endpoint serves XML only (it ignores the CSV ``Accept`` header),
so the JSON-stat API is used instead: every response carries the dataset's
``updated`` timestamp, which the ingest scheduler uses to detect fresh releases.
"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
import polars as pl

logger = logging.getLogger(__name__)

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


@dataclass(slots=True)
class JsonStatDataset:
    """A parsed JSON-stat dataset (sparse values keyed by flat index)."""

    flow: str
    label: str
    updated: datetime | None
    dims: list[str]
    categories: dict[str, list[str]]
    labels: dict[str, dict[str, str]]
    sizes: list[int]
    values: dict[str, float]
    status: dict[str, str] = field(default_factory=dict)

    @classmethod
    def parse(cls, flow: str, payload: dict[str, Any]) -> "JsonStatDataset":
        dims = list(payload["id"])
        sizes = list(payload["size"])
        categories: dict[str, list[str]] = {}
        labels: dict[str, dict[str, str]] = {}
        for dim, dim_payload in payload.get("dimension", {}).items():
            index = dim_payload["category"]["index"]
            categories[dim] = sorted(index, key=index.get)
            labels[dim] = dict(dim_payload["category"].get("label", {}))
        values = {k: float(v) for k, v in payload.get("value", {}).items()}
        status = dict(payload.get("status", {}) or {})
        updated_raw = payload.get("updated")
        updated = (
            datetime.fromisoformat(updated_raw.replace("Z", "+00:00")) if updated_raw else None
        )
        return cls(
            flow=flow,
            label=payload.get("label", ""),
            updated=updated,
            dims=dims,
            categories=categories,
            labels=labels,
            sizes=sizes,
            values=values,
            status=status,
        )

    def frame(
        self,
        *,
        rename: dict[str, str] | None = None,
        drop_dims: Sequence[str] = ("freq",),
    ) -> pl.DataFrame:
        """Expand the sparse cube into a long frame: one row per observation.

        Column names are the dimension names (optionally renamed); ``value`` holds the
        number and ``flag`` the Eurostat OBS status code (empty string when absent).
        """
        rename = rename or {}
        if not self.values:
            return pl.DataFrame()
        keys = pl.Series("key", list(self.values.keys()), dtype=pl.String).str.to_integer()
        # Stride of each dimension in the flat index: last dimension varies fastest.
        strides = []
        running = 1
        for size in reversed(self.sizes):
            strides.append(running)
            running *= size
        strides.reverse()
        columns: list[pl.Series] = []
        for dim, size, stride in zip(self.dims, self.sizes, strides, strict=True):
            if dim in drop_dims:
                continue
            codes = self.categories[dim]
            coord = ((keys // stride) % size).cast(pl.Int64) if size else keys[:0]
            codes_series = pl.Series(codes)
            columns.append(codes_series.gather(coord).rename(rename.get(dim, dim)))
        columns.append(pl.Series("value", list(self.values.values()), dtype=pl.Float64))
        columns.append(
            pl.Series(
                "flag",
                [self.status.get(k, "") for k in self.values],
                dtype=pl.String,
            )
        )
        return pl.DataFrame(columns)


class EurostatClient:
    """Async GET client with polite retries for the Eurostat statistics API."""

    def __init__(self, cfg) -> None:
        self._base_url = cfg.base_url.rstrip("/")
        self._headers = {"User-Agent": cfg.user_agent, "Accept": "application/json"}
        self._timeout = cfg.timeout_s
        self._pause = cfg.pause_s

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            headers=self._headers,
            timeout=self._timeout,
            follow_redirects=True,
        )

    @staticmethod
    def build_params(**filters: str | Sequence[str]) -> dict[str, Any]:
        params: dict[str, Any] = {"format": "JSON", "lang": "EN"}
        for key, value in filters.items():
            if isinstance(value, str):
                params[key] = value
            else:
                params[key] = [str(v) for v in value]
        return params

    async def fetch(
        self,
        flow: str,
        *,
        attempts: int = 5,
        raw_sink: Any | None = None,
        **filters: str | Sequence[str],
    ) -> JsonStatDataset:
        """Fetch one slice; ``raw_sink`` (callable taking bytes) receives the payload to archive."""
        params = self.build_params(**filters)
        async with self._client() as client:
            for attempt in range(1, attempts + 1):
                try:
                    response = await client.get(f"/{flow.lower()}", params=params)
                except httpx.TransportError as error:
                    if attempt == attempts:
                        raise
                    logger.warning(
                        "%s: transport error (%s), retry %d/%d", flow, error, attempt, attempts
                    )
                    await asyncio.sleep(min(60, 2**attempt))
                    continue
                if response.status_code == 200:
                    if raw_sink is not None:
                        raw_sink(response.content)
                    await asyncio.sleep(self._pause)
                    return JsonStatDataset.parse(flow, response.json())
                if response.status_code not in RETRYABLE_STATUS or attempt == attempts:
                    response.raise_for_status()
                logger.warning(
                    "%s: HTTP %d, retry %d/%d", flow, response.status_code, attempt, attempts
                )
                await asyncio.sleep(min(60, 2**attempt))
        raise RuntimeError("unreachable")

    async def fetch_updated(self, flow: str, probe: dict[str, Any]) -> datetime | None:
        """Cheap probe returning the dataset's ``updated`` timestamp."""
        params = {**self.build_params(), **probe}
        async with self._client() as client:
            response = await client.get(f"/{flow.lower()}", params=params)
            response.raise_for_status()
        return JsonStatDataset.parse(flow, response.json()).updated
