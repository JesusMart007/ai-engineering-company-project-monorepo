"""Subflows: one per stage of PIPELINE_DESIGN.md.

Each one receives everything it needs as parameters and returns its result: no globals shared between them and no
knowledge of the main flow, so any of them can run on its own. For example, to see the KPIs of a week without loading:

    raw_events = extract_office_program_events_flow([date(2026, 7, 13)])
    weekly, rejected, _ = transform_office_program_kpis_flow(raw_events)
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any, NamedTuple

import pandas as pd
from prefect import flow

from data.pipelines.weekly_office_program_performance import store, tasks
from data.process import weekly_office_program_performance as process


class WeeklyKpis(NamedTuple):
    weekly: pd.DataFrame  # one row per office x programme_id x week_start
    rejected_by_reason: dict[str, int]
    inactive_offices: list[str]  # no valid event in the most recent of the weeks


@flow(name="extract-office-program-events")
def extract_office_program_events_flow(weeks: list[date], snapshot_max_id: int | None = None) -> pd.DataFrame:
    """telemetry_events -> the four business events of those weeks (read only).

    `snapshot_max_id` fixes the last event to read, so a retry sees the same data; without it, everything stored so far.
    """
    if snapshot_max_id is None:
        snapshot_max_id = store.current_snapshot_id()
    return tasks.extract_telemetry_events(weeks, snapshot_max_id)


@flow(name="transform-office-program-kpis")
def transform_office_program_kpis_flow(raw_events: pd.DataFrame, latest_week: date | None = None) -> WeeklyKpis:
    """Raw events -> the KPIs of the BRIEFING per office, programme and week. No database access."""
    valid_events, rejected = tasks.validate_telemetry_events(raw_events)
    events = tasks.prepare_office_program_events(valid_events)
    weekly = tasks.transform_weekly_performance(
        tasks.calculate_total_material_cost(events),
        tasks.calculate_kits_delivered_count(events),
        tasks.calculate_shortage_events_count(events),
        tasks.calculate_cost_variance_events_count(events),
    )
    week = latest_week or (events["week_start"].max() if len(events) else None)
    return WeeklyKpis(weekly, rejected, process.offices_without_activity(events, week))


@flow(name="load-weekly-office-program-performance")
def load_weekly_office_program_performance_flow(weekly: pd.DataFrame, run_id: uuid.UUID | None = None) -> int:
    """KPI rows -> reporting.weekly_office_program_performance, then read back and compared. Returns the rows loaded.

    With `run_id` the progress is also recorded in reporting.pipeline_runs.
    """
    records_loaded = tasks.load_weekly_performance(weekly, run_id)
    if run_id is not None:
        tasks.record_run_phase(run_id, "loaded")
    tasks.verify_weekly_performance(weekly)
    return records_loaded


@flow(name="export-weekly-office-program-performance")
def export_weekly_office_program_performance_flow(weekly: pd.DataFrame, run_id: uuid.UUID, details: dict[str, Any]) -> str:
    """OPTIONAL: a copy of the result in data/eval/. The main flow calls it with return_state=True."""
    return tasks.export_eval_snapshot(weekly, run_id, details)
