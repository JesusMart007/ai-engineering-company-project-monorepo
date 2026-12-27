"""Operational metrics over `telemetry_events`: one independent, side-effect-free function per question.

Every function follows the same formula, in this order:

    load (SQL) -> refine (Pandas) -> convert types -> group -> aggregate -> list of dicts

* The window `[start, end)` (UTC, start inclusive, end exclusive) is applied once, in SQL. The caller
  (the endpoint) resolves it; no function has a default window of its own and none re-filters dates in Pandas.
* Only the rows and columns a metric needs are loaded; event types are filtered in SQL.
* Timestamps become tz-aware datetimes *before* any temporal groupby (grouping strings that look like
  dates gives wrong groups without any error).
* No loops: only groupby / agg / count / sum / mean.
* Same parameters, same data -> same result. Results are lists of JSON-serializable dicts.

These are technical metrics (volume, errors, latency, availability of login). Business questions
(sales, conversion, revenue) belong to the data-pipelines milestone.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pandas as pd
from sqlalchemy import select
from sqlalchemy.engine import Engine

from database import get_engine
from telemetry_models import TelemetryEventRow

# Catalogue events (docs/telemetry/telemetry-plan.md) that signal something technically wrong.
ERROR_EVENT_TYPES = (
    "api_request_failed",
    "api_error_unhandled",
    "frontend_error_captured",
    "email_delivery_failed",
)
LATENCY_EVENT_TYPE = "api_latency_recorded"
LOGIN_FAILED = "login_failed"
LOGIN_SUCCEEDED = "login_succeeded"

_COLUMNS = {
    "timestamp": TelemetryEventRow.timestamp,
    "event_type": TelemetryEventRow.event_type,
    "tags": TelemetryEventRow.tags,
}


def _load(
    start: datetime,
    end: datetime,
    columns: tuple[str, ...],
    event_types: tuple[str, ...] | None = None,
    engine: Engine | None = None,
) -> pd.DataFrame:
    """SQL: the requested columns of the events in [start, end), optionally of some event types only."""
    statement = select(*(_COLUMNS[name] for name in columns)).where(
        TelemetryEventRow.timestamp >= start.astimezone(UTC),
        TelemetryEventRow.timestamp < end.astimezone(UTC),
    )
    if event_types is not None:
        statement = statement.where(TelemetryEventRow.event_type.in_(event_types))
    with (engine or get_engine()).connect() as connection:
        return pd.read_sql(statement, connection)


def _tag(tags: pd.Series, key: str) -> pd.Series:
    """Extract one key from the `tags` JSON column (a dict, or a JSON string on some drivers); missing -> NaN."""
    parsed = tags.map(lambda value: json.loads(value) if isinstance(value, str) else value)
    return pd.json_normalize(parsed.tolist()).reindex(columns=[key]).set_index(tags.index)[key]


def _with_day(df: pd.DataFrame) -> pd.DataFrame:
    """Convert type: timestamps -> UTC datetimes, then the UTC calendar day used to group."""
    df = df.copy()
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["date"] = df["timestamp"].dt.date.astype(str)
    return df


def events_per_day(start: datetime, end: datetime, engine: Engine | None = None) -> list[dict[str, Any]]:
    """System load: how many events were recorded each UTC day? -> [{date, event_count}]"""
    df = _load(start, end, ("timestamp",), engine=engine)
    if df.empty:
        return []
    df = _with_day(df)
    return df.groupby("date").agg(event_count=("timestamp", "count")).reset_index().to_dict(orient="records")


def error_rate_by_type(start: datetime, end: datetime, engine: Engine | None = None) -> list[dict[str, Any]]:
    """Reliability: which technical errors occur, how often, and what share of all events do they represent?

    -> [{event_type, error_count, error_rate}], error_rate = error_count / all events in the window.
    """
    df = _load(start, end, ("event_type",), engine=engine)
    if df.empty:
        return []
    total_events = len(df)
    errors = df[df["event_type"].isin(ERROR_EVENT_TYPES)]
    if errors.empty:
        return []
    result = errors.groupby("event_type").agg(error_count=("event_type", "count")).reset_index()
    result["error_rate"] = (result["error_count"] / total_events).round(4)
    return result.to_dict(orient="records")


def api_latency_by_route(start: datetime, end: datetime, engine: Engine | None = None) -> list[dict[str, Any]]:
    """Performance: how slow is each API route? -> [{route_template, request_count, avg_duration_ms, max_duration_ms}]

    Built from the (sampled) `api_latency_recorded` events.
    """
    df = _load(start, end, ("tags",), event_types=(LATENCY_EVENT_TYPE,), engine=engine)
    if df.empty:
        return []
    df["route_template"] = _tag(df["tags"], "route_template")
    df["duration_ms"] = pd.to_numeric(_tag(df["tags"], "duration_ms"), errors="coerce")
    df = df.dropna(subset=["route_template", "duration_ms"])
    if df.empty:
        return []
    result = (
        df.groupby("route_template")
        .agg(
            request_count=("duration_ms", "count"),
            avg_duration_ms=("duration_ms", "mean"),
            max_duration_ms=("duration_ms", "max"),
        )
        .reset_index()
    )
    result[["avg_duration_ms", "max_duration_ms"]] = result[["avg_duration_ms", "max_duration_ms"]].round(1)
    return result.sort_values("avg_duration_ms", ascending=False).to_dict(orient="records")


def auth_failure_rate(start: datetime, end: datetime, engine: Engine | None = None) -> list[dict[str, Any]]:
    """Login health: what fraction of the login attempts of each day failed?

    -> [{date, failed, attempts, failure_rate}], failure_rate = login_failed / (login_failed + login_succeeded).
    """
    df = _load(start, end, ("timestamp", "event_type"), event_types=(LOGIN_FAILED, LOGIN_SUCCEEDED), engine=engine)
    if df.empty:
        return []
    df = _with_day(df)
    df["is_failed"] = (df["event_type"] == LOGIN_FAILED).astype(int)
    result = (
        df.groupby("date")
        .agg(failed=("is_failed", "sum"), attempts=("is_failed", "count"), failure_rate=("is_failed", "mean"))
        .reset_index()
    )
    result["failure_rate"] = result["failure_rate"].round(4)
    return result.to_dict(orient="records")
