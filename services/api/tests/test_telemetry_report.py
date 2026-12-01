"""Technical metrics (telemetry/analysis.py) and GET /telemetry/report (window, shape, 60 s cache, auth)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import Session

import database
from telemetry import analysis, report
from telemetry_models import TelemetryEventRow

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
WEEK_AGO = NOW - timedelta(days=7)


@pytest.fixture(autouse=True)
def clean_report_cache():
    database.create_db_and_tables()  # fresh in-memory SQLite per test (see conftest)
    report.clear_cache()
    yield
    report.clear_cache()


def add(event_type: str, when: datetime, **tags) -> None:
    with Session(database.get_engine()) as session:
        session.add(
            TelemetryEventRow(
                event_id=str(uuid.uuid4()), timestamp=when, event_type=event_type, service="api",
                user_id="u", session_id="s", tags=tags,
            )
        )
        session.commit()


def seed() -> None:
    day1, day2 = datetime(2026, 11, 29, 23, 30, tzinfo=UTC), datetime(2026, 11, 30, 0, 30, tzinfo=UTC)
    add("page_viewed", day1, route_template="/")
    add("page_viewed", day2, route_template="/")
    add("api_request_failed", day2, kind="http", http_status=500)
    add("api_request_failed", day2, kind="timeout", http_status=0)
    add("frontend_error_captured", day2, source="boundary")
    add("api_latency_recorded", day2, route_template="/inventory/products", duration_ms=100)
    add("api_latency_recorded", day2, route_template="/inventory/products", duration_ms=300)
    add("api_latency_recorded", day2, route_template="/suppliers", duration_ms=50)
    add("api_latency_recorded", day2, http_status=200)  # no route / duration: dropped, not a group of NaN
    add("login_failed", day1, reason="bad_password")
    add("login_succeeded", day1, method="password")
    add("login_succeeded", day2, method="password")
    add("page_viewed", WEEK_AGO - timedelta(seconds=1), route_template="/")  # before the window
    add("page_viewed", NOW, route_template="/")  # end is exclusive


def test_events_per_day_groups_by_utc_day_inside_the_window():
    seed()
    result = analysis.events_per_day(WEEK_AGO, NOW)
    assert result == [{"date": "2026-11-29", "event_count": 3}, {"date": "2026-11-30", "event_count": 9}]
    json.dumps(result)


def test_error_rate_by_type_is_share_of_all_events():
    seed()
    result = {row["event_type"]: row for row in analysis.error_rate_by_type(WEEK_AGO, NOW)}
    assert set(result) == {"api_request_failed", "frontend_error_captured"}
    assert result["api_request_failed"]["error_count"] == 2
    assert result["api_request_failed"]["error_rate"] == round(2 / 12, 4)


def test_api_latency_by_route_drops_rows_without_dimension():
    seed()
    result = analysis.api_latency_by_route(WEEK_AGO, NOW)
    assert result == [
        {"route_template": "/inventory/products", "request_count": 2, "avg_duration_ms": 200.0, "max_duration_ms": 300.0},
        {"route_template": "/suppliers", "request_count": 1, "avg_duration_ms": 50.0, "max_duration_ms": 50.0},
    ]


def test_auth_failure_rate_per_day():
    seed()
    assert analysis.auth_failure_rate(WEEK_AGO, NOW) == [
        {"date": "2026-11-29", "failed": 1, "attempts": 2, "failure_rate": 0.5},
        {"date": "2026-11-30", "failed": 0, "attempts": 1, "failure_rate": 0.0},
    ]


def test_metrics_are_idempotent_and_empty_windows_give_empty_lists():
    seed()
    assert analysis.events_per_day(WEEK_AGO, NOW) == analysis.events_per_day(WEEK_AGO, NOW)
    far = NOW + timedelta(days=30)
    for metric in (analysis.events_per_day, analysis.error_rate_by_type, analysis.api_latency_by_route, analysis.auth_failure_rate):
        assert metric(far, far + timedelta(days=1)) == []


def test_report_requires_a_token(anon_client):
    assert anon_client.get("/telemetry/report").status_code == 401


def test_report_shape_and_default_window(auth_client):
    add("page_viewed", datetime.now(UTC) - timedelta(days=1))
    add("page_viewed", datetime.now(UTC) - timedelta(days=10))
    body = auth_client.get("/telemetry/report").json()
    assert set(body) == {"period", "metrics"}
    assert set(body["metrics"]) == {"events_per_day", "error_rate_by_type", "api_latency_by_route", "auth_failure_rate"}
    span = datetime.fromisoformat(body["period"]["to"]) - datetime.fromisoformat(body["period"]["from"])
    assert span == timedelta(days=7)
    assert sum(row["event_count"] for row in body["metrics"]["events_per_day"]) == 1


def test_report_accepts_dates_and_rejects_bad_ones(auth_client):
    seed()
    ok = auth_client.get("/telemetry/report", params={"start_date": "2026-11-29T00:00:00Z", "end_date": "2026-12-01T00:00:00Z"})
    assert ok.status_code == 200
    assert ok.json()["period"]["from"].startswith("2026-11-29T00:00:00")
    assert auth_client.get("/telemetry/report", params={"start_date": "yesterday"}).status_code == 422
    inverted = auth_client.get("/telemetry/report", params={"start_date": "2026-12-01", "end_date": "2026-11-01"})
    assert inverted.status_code == 422


def test_report_is_cached_for_60_seconds_per_window(auth_client, monkeypatch):
    calls = []
    real = report.build_report
    monkeypatch.setattr(report, "build_report", lambda s, e: calls.append((s, e)) or real(s, e))
    params = {"start_date": "2026-11-01T00:00:00Z", "end_date": "2026-12-01T00:00:00Z"}
    first = auth_client.get("/telemetry/report", params=params).json()
    assert auth_client.get("/telemetry/report", params=params).json() == first
    assert len(calls) == 1
    auth_client.get("/telemetry/report", params={**params, "start_date": "2026-11-02T00:00:00Z"})
    assert len(calls) == 2
    auth_client.get("/telemetry/report")
    auth_client.get("/telemetry/report")
    assert len(calls) == 3
