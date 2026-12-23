"""Release calendar parsing from a real Eurostat ICS excerpt."""

from datetime import UTC, date, datetime
from pathlib import Path

from chat_inflation.calendar import ReleaseCalendar
from chat_inflation.config import AppConfig, CalendarEventRule

FIXTURE = Path(__file__).parent / "fixtures" / "eurostat_calendar.ics"


def calendar(tmp_path) -> ReleaseCalendar:
    cfg = AppConfig.from_dict(
        {
            "server": {"data_dir": str(tmp_path)},
            "eurostat": {"base_url": "x", "calendar_ics_url": "x", "user_agent": "t"},
            "calendar": {
                "events": [
                    {"title": "Flash estimate inflation euro area", "kind": "hicp_flash"},
                    {"title": "Inflation (HICP)", "kind": "hicp_final"},
                    {"title": "Industrial producer prices, external & total", "kind": "ppi"},
                    {"title": "Industrial import prices", "kind": "import_prices"},
                ]
            },
            "scope": {
                "hicp_units": ["RCH_A"],
                "first_release_units": ["RCH_A"],
                "ppi_units": ["PCH_SM"],
                "import_units": ["PCH_SM"],
                "import_cpa": ["CPA_B-D"],
                "ppi_nace": ["B-D"],
            },
        }
    )
    return ReleaseCalendar(cfg)


def test_parse_known_events_with_brussels_release_time(tmp_path):
    events = calendar(tmp_path).parse(FIXTURE.read_text())
    kinds = {e.kind for e in events}
    assert {"hicp_flash", "hicp_final"} <= kinds
    assert all(isinstance(e.day, date) for e in events)
    # Winter release: 11:00 CET == 10:00 UTC; summer release: 11:00 CEST == 09:00 UTC.
    final_jan = next(e for e in events if e.kind == "hicp_final" and e.day == date(2027, 1, 19))
    assert final_jan.at == datetime(2027, 1, 19, 10, 0, tzinfo=UTC)
    summer = next(e for e in events if e.kind == "hicp_flash" and e.day == date(2027, 7, 1))
    assert summer.at == datetime(2027, 7, 1, 9, 0, tzinfo=UTC)
    assert summer.uid == "2027-07-01|Flash estimate inflation euro area"


def test_unrelated_titles_are_ignored_and_output_sorted(tmp_path):
    events = calendar(tmp_path).parse(FIXTURE.read_text())
    assert events == sorted(events, key=lambda e: (e.day, e.title))
    assert not any("Services producer prices" in e.title for e in events)


def test_config_round_trip(tmp_path):
    from chat_inflation.config import load_config

    cfg = load_config(Path(__file__).parents[1] / "config" / "app.toml")
    assert cfg.scope.ppi_markets[0].flow == "sts_inpp_m"
    assert cfg.scope.ppi_nace[0] == "B-D"
    assert cfg.ingest.lookback_months >= 12
    kinds = {r.kind for r in cfg.calendar.events}
    assert kinds == {"hicp_flash", "hicp_final", "ppi", "import_prices"}
    assert CalendarEventRule(title="x", kind="ppi").kind == "ppi"
