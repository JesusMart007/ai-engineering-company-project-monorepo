"""What services/reporting imports: read the KPIs, read the latest run, trigger a manual run.

Prefect is only imported when a run is executed, so the API does not pay for it at startup.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy.exc import ProgrammingError

from data.pipelines.weekly_office_program_performance import store
from data.pipelines.weekly_office_program_performance.store import FLOW_NAME, ActiveRunError

__all__ = [
    "FLOW_NAME", "ActiveRunError", "execute_pipeline_run", "get_latest_pipeline_run",
    "get_weekly_office_program_performance", "trigger_pipeline_run",
]

logger = logging.getLogger(__name__)


def get_weekly_office_program_performance(week_start: date | None = None) -> dict[str, Any]:
    """KPI rows of one week (default: the latest one computed). No rows is an empty list, not an error."""
    try:
        week = week_start or store.latest_week()
        entries = store.read_weekly([week]) if week else []
    except ProgrammingError as error:
        if not store.is_missing_table(error):
            raise
        week, entries = week_start, []  # the pipeline has never run against this database
    return {"week_start": week, "entries": entries}


def get_latest_pipeline_run(flow_name: str = FLOW_NAME) -> dict[str, Any] | None:
    try:
        return store.latest_run(flow_name)
    except ProgrammingError as error:
        if not store.is_missing_table(error):
            raise
        return None


def trigger_pipeline_run(week_start: date | None = None, trigger_type: str = "manual") -> dict[str, Any]:
    """Register the run (status `pending`) and take the lock; `execute_pipeline_run` then does the work.

    Raises ActiveRunError when a run is already active for that window.
    """
    window_start, window_end = store.week_bounds(week_start or store.last_closed_week())
    run_id = store.create_pending_run(window_start, window_end, trigger_type)
    return {"run_id": run_id, "status": "pending", "window_start": window_start, "window_end": window_end}


def execute_pipeline_run(run_id: uuid.UUID, window_start: datetime, window_end: datetime, trigger_type: str = "manual") -> None:
    """Run the flow for a registered run. Never raises: it runs in the background, after the response."""
    try:
        from data.pipelines.pipeline import weekly_office_program_performance_flow

        weekly_office_program_performance_flow(
            window_start=window_start, window_end=window_end, trigger_type=trigger_type, run_id=run_id
        )
    except Exception as error:
        logger.exception("Pipeline run %s failed", run_id)
        try:
            # No-op when the flow recorded its own failure; needed if Prefect failed before the flow body started.
            store.finish_run(run_id, "failed", store.safe_error(error))
        except Exception:
            logger.exception("Could not record the failure of run %s", run_id)
