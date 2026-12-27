"""Assembles the technical report and caches it for 60 seconds.

The endpoint never runs the pipeline on every request: `get_report` serves a cached report for the
same `start_date` / `end_date` pair while it is younger than the TTL. A request without dates is keyed
as such, so "the last 7 days" is also cached (its window is fixed when the report is computed).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from cache import TTLCache
from telemetry import analysis

REPORT_TTL_SECONDS = 60
DEFAULT_WINDOW = timedelta(days=7)

_cache: TTLCache[dict[str, Any]] = TTLCache("telemetry_report", REPORT_TTL_SECONDS)


def resolve_period(start: datetime | None, end: datetime | None, now: datetime | None = None) -> tuple[datetime, datetime]:
    """The window, resolved once: defaults are end = now and start = end - 7 days, both UTC."""
    end = end or now or datetime.now(UTC)
    start = start or end - DEFAULT_WINDOW
    return start, end


def build_report(start: datetime, end: datetime) -> dict[str, Any]:
    """Run the pipeline for [start, end). Every metric receives the same, already resolved, window."""
    return {
        "period": {"from": start.isoformat(), "to": end.isoformat()},
        "metrics": {
            "events_per_day": analysis.events_per_day(start, end),
            "error_rate_by_type": analysis.error_rate_by_type(start, end),
            "api_latency_by_route": analysis.api_latency_by_route(start, end),
            "auth_failure_rate": analysis.auth_failure_rate(start, end),
        },
    }


def get_report(start: datetime | None, end: datetime | None) -> dict[str, Any]:
    key = (start.isoformat() if start else None, end.isoformat() if end else None)
    return _cache.get_or_load(key, lambda: build_report(*resolve_period(start, end)))


def clear_cache() -> None:
    _cache.invalidate()
