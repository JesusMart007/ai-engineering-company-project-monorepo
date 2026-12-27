"""Weekly Office/Programme Performance pipeline (Prefect 3). Specification: PIPELINE_DESIGN.md.

    telemetry_events (read only) -> extract -> transform -> load -> reporting.*      (+ optional export)

This file is the main flow and the CLI. Each stage is a subflow (weekly_office_program_performance/subflows.py).

Run it from the repository root (needs DATABASE_URL, in the environment or in services/api/.env):

    uv run --project services/api python data/pipelines/pipeline.py                          # last closed week
    uv run --project services/api python data/pipelines/pipeline.py --week-start 2026-07-13  # a given week

Schedule: every Monday at 05:00 UTC (cron `0 5 * * 1`), when the ISO week has just closed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.append(str(REPO_ROOT))  # `python data/pipelines/pipeline.py` only adds this file's folder

# Without PREFECT_API_URL, Prefect starts a temporary local server. Its default 20 s are not enough on a cold or busy
# machine (the first start also creates its database), and the run would fail before doing anything.
os.environ.setdefault("PREFECT_SERVER_EPHEMERAL_STARTUP_TIMEOUT_SECONDS", "120")
if __name__ == "__main__":
    # That server is stopped as soon as the script ends, often while it is still saving its own task history, which prints
    # tracebacks after a successful run. The record of each run is reporting.pipeline_runs, so that history is not kept.
    os.environ.setdefault("PREFECT_SERVER_SERVICES_TASK_RUN_RECORDER_ENABLED", "false")
    # Nor usage statistics sent to Prefect.
    os.environ.setdefault("PREFECT_SERVER_ANALYTICS_ENABLED", "false")

from prefect import flow, get_run_logger  # noqa: E402

from data.pipelines.weekly_office_program_performance import store, tasks  # noqa: E402
from data.pipelines.weekly_office_program_performance.store import FLOW_NAME, WEEK  # noqa: E402
from data.pipelines.weekly_office_program_performance.subflows import (  # noqa: E402
    export_weekly_office_program_performance_flow,
    extract_office_program_events_flow,
    load_weekly_office_program_performance_flow,
    transform_office_program_kpis_flow,
)
from data.process import weekly_office_program_performance as process  # noqa: E402


class LoadError(RuntimeError):
    """The load or its verification failed; the rows of the committed batches stay (they are correct)."""


# --- Flow -----------------------------------------------------------------------------------------


def _check_window(window_start: datetime, window_end: datetime) -> None:
    for moment in (window_start, window_end):
        if moment.tzinfo is None or moment != store.week_bounds(moment.astimezone(UTC).date())[0] or moment.astimezone(UTC).weekday():
            raise ValueError("The window must start and end on a Monday at 00:00 UTC")
    if not window_start < window_end <= datetime.now(UTC):
        raise ValueError("The window must contain closed weeks only")


@flow(name=FLOW_NAME)
def weekly_office_program_performance_flow(
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    trigger_type: Literal["scheduled", "manual", "backfill"] = "scheduled",
    lookback_weeks: int = 2,
    run_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Coordinates the subflows for [window_start, window_end) (default: last closed week) and keeps the run log.

    `run_id` is given when the caller already registered the run (POST /reporting/pipeline-runs).
    """
    logger = get_run_logger()
    if window_start is None or window_end is None:
        window_start, window_end = store.week_bounds(store.last_closed_week())
    _check_window(window_start, window_end)
    if lookback_weeks < 0:
        raise ValueError("lookback_weeks cannot be negative")

    if run_id is None:
        run_id = tasks.open_pipeline_run(window_start, window_end, trigger_type)

    details: dict[str, Any] = {}
    try:
        plan = tasks.plan_extraction(run_id, window_start, window_end, lookback_weeks)

        raw_events = extract_office_program_events_flow(plan["weeks"], plan["snapshot_max_id"])
        ids = {} if raw_events.empty else {"min_source_id": int(raw_events["id"].min()), "max_source_id": int(raw_events["id"].max())}
        tasks.record_run_phase(
            run_id, "extracted", records_extracted=len(raw_events), weeks_affected=plan["weeks"],
            invalidates_run_id=plan["invalidates_run_id"], **ids,
        )

        weekly, rejected, inactive_offices = transform_office_program_kpis_flow(raw_events, (window_end - WEEK).date())
        tasks.record_run_phase(run_id, "transformed", records_rejected=sum(rejected.values()))
        if rejected:
            logger.warning("Rejected events by reason: %s", rejected)
        details = {
            "rejected_by_reason": rejected,
            "total_material_cost_by_currency": process.totals_by_currency(weekly),
            "zero_activity": inactive_offices,
            "late_weeks": [week.isoformat() for week in plan["late_weeks"]],
        }

        # Critical, but handled here instead of propagating: the run must say what failed before it stops.
        load_state = load_weekly_office_program_performance_flow(weekly, run_id, return_state=True)
        if load_state.is_failed():
            cause = load_state.result(raise_on_failure=False)
            raise LoadError(f"Load failed after retries: {store.safe_error(cause)}") from cause
        records_loaded = load_state.result()
        tasks.record_run_phase(run_id, "verified")

        # Optional: a failure is recorded and the run still completes.
        export_state = export_weekly_office_program_performance_flow(weekly, run_id, details, return_state=True)
        if export_state.is_failed():
            warning = store.safe_error(export_state.result(raise_on_failure=False))
            logger.warning("Optional export failed, the run continues: %s", warning)
            details["warnings"] = [f"export_eval_snapshot: {warning}"]

        tasks.close_pipeline_run(run_id, details)
    except Exception as error:
        message = store.safe_error(error)
        logger.error("Run %s failed: %s", run_id, message)
        try:
            store.finish_run(run_id, "failed", message, details)
        except Exception as record_error:  # the database may be what failed: keep the original error
            logger.error("Could not record the failure: %s", store.safe_error(record_error))
        raise

    summary = {
        "run_id": str(run_id), "status": "completed", "records_extracted": len(raw_events),
        "records_rejected": sum(rejected.values()), "records_loaded": records_loaded,
    }
    logger.info("Run finished: %s", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Weekly office/programme performance pipeline")
    parser.add_argument("--week-start", type=date.fromisoformat, help="Monday of the week to compute (default: last closed week)")
    parser.add_argument("--lookback-weeks", type=int, default=2, help="previous weeks to recompute (default: 2)")
    parser.add_argument("--trigger-type", choices=["scheduled", "manual", "backfill"], default="manual")
    options = parser.parse_args()
    window_start, window_end = store.week_bounds(options.week_start or store.last_closed_week())
    try:
        summary = weekly_office_program_performance_flow(
            window_start=window_start, window_end=window_end,
            trigger_type=options.trigger_type, lookback_weeks=options.lookback_weeks,
        )
    except Exception as error:
        print(f"Pipeline failed: {store.safe_error(error)}", file=sys.stderr)
        return 1
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
