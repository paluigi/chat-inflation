"""Configuration: secrets from ``.env`` (pydantic-settings) + behaviour from ``config/app.toml``.

Two layers, deliberately separate: ``.env`` holds anything that must not be committed
(LLM endpoint credentials); the TOML file holds behaviour (schedule, scope, limits) and
is version-controlled. ``AppConfig.from_dict`` accepts exactly what ``tomllib.load``
produces so tests can build configs programmatically.
"""

import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_CONFIG_PATH = Path("config/app.toml")

ReleaseKind = Literal["hicp_flash", "hicp_final", "ppi", "import_prices"]


class Secrets(BaseSettings):
    """LLM provider credentials — the only values that come from the environment."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    llm_base_url: str
    llm_api_key: SecretStr
    llm_model: str


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8000
    web_dir: Path = Path("web")
    data_dir: Path = Path("data")


class EurostatConfig(BaseModel):
    base_url: str
    calendar_ics_url: str
    user_agent: str
    timeout_s: float = 180.0
    pause_s: float = 0.5


class CalendarConfig(BaseModel):
    events: list["CalendarEventRule"] = Field(default_factory=list)


class CalendarEventRule(BaseModel):
    title: str
    kind: ReleaseKind


class PpiMarket(BaseModel):
    name: str
    flow: str
    indicator: str


class ScopeConfig(BaseModel):
    exclude_geos: list[str] = Field(default_factory=list)
    hicp_units: list[str]
    first_release_units: list[str]
    # Flash estimates before 2026 live only in the legacy "first published" dataset (frozen).
    legacy_flash_units: list[str] = Field(default_factory=lambda: ["RCH_A", "RCH_M"])
    legacy_flash_max_period: str = "2025-12"
    ppi_units: list[str]
    import_units: list[str]
    import_flow: str = "sts_inpi_m"
    import_indicators: list[str] = Field(default_factory=lambda: ["PRC_IMP"])
    import_cpa: list[str]
    ppi_markets: list[PpiMarket] = Field(default_factory=list)
    ppi_nace: list[str]


class IngestConfig(BaseModel):
    lookback_months: int = 15
    full_refresh_cron: str = "0 3 * * 0"
    calendar_refresh_cron: str = "30 5 * * *"
    safety_check_cron: str = "0 14 * * *"
    release_delay_minutes: int = 15
    poll_interval_minutes: int = 10
    max_poll_hours: int = 6
    run_on_start: bool = True
    archive_raw: bool = True


class QueryConfig(BaseModel):
    max_rows: int = 5000
    timeout_s: float = 30.0


class LLMConfig(BaseModel):
    max_tokens: int = 6000
    temperature: float = 0.2
    global_per_minute: int = 90
    per_ip_per_minute: int = 20
    max_history_messages: int = 24


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    eurostat: EurostatConfig
    calendar: CalendarConfig = Field(default_factory=CalendarConfig)
    scope: ScopeConfig
    ingest: IngestConfig = Field(default_factory=IngestConfig)
    query: QueryConfig = Field(default_factory=QueryConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)

    @classmethod
    def from_dict(cls, raw: dict) -> "AppConfig":
        """Build from a plain dict shaped like the TOML file (shared parsing core)."""
        scope_raw = raw.get("scope", {})
        return cls.model_validate({**raw, "scope": scope_raw})


def load_config(path: Path | str = DEFAULT_CONFIG_PATH) -> AppConfig:
    """Read the TOML file and validate it; raises pydantic.ValidationError on bad values."""
    with Path(path).open("rb") as handle:
        return AppConfig.from_dict(tomllib.load(handle))
