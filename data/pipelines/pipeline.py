"""Weekly Office/Programme Performance pipeline (Prefect 3). Specification: PIPELINE_DESIGN.md.

    telemetry_events (read only) -> extract -> validate -> transform -> load -> verify -> reporting.*

Run it from the repository root (needs DATABASE_URL, in the environment or in services/api/.env):

    uv run --project services/api python data/pipelines/pipeline.py                          # last closed week
    uv run --project services/api python data/pipelines/pipeline.py --week-start 2026-07-13  # a given week

Schedule: every Monday at 05:00 UTC (cron `0 5 * * 1`), when the ISO week has just closed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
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

import pandas as pd  # noqa: E402
from prefect import flow, get_run_logger, runtime, task  # noqa: E402
from prefect.cache_policies import NO_CACHE  # noqa: E402

from data.pipelines.weekly_office_program_performance import store  # noqa: E402
from data.pipelines.weekly_office_program_performance.store import FLOW_NAME, WEEK, ActiveRunError  # noqa: E402
from data.process import weekly_office_program_performance as process  # noqa: E402

EVAL_DIR = REPO_ROOT / "data" / "eval" / "weekly_office_program_performance"

# Three retries for anything that talks to Postgres: a dropped pooler connection recovers in seconds and a
# Supabase restart in a few minutes, and 30 s + 2 min + 8 min covers both. A longer outage needs a person, and
# more retries would only hold the lock of the window. Jitter keeps runs from reconnecting all at once.
DB_RETRIES = {"retries": 3, "retry_delay_seconds": [30, 120, 480], "retry_jitter_factor": 0.3}

# Bump when the aggregation rules change, so results cached under the old rules are not reused.
TRANSFORM_VERSION = "1"


class LoadError(RuntimeError):
    """The load failed after its retries; the rows of the committed batches stay (they are correct)."""


class VerificationError(RuntimeError):
    """The destination does not hold what this run computed."""


def _retry_unless_locked(_task: Any, _run: Any, state: Any) -> bool:
    """A window locked by another run is an answer, not a transient failure."""
    return not isinstance(state.result(raise_on_failure=False), ActiveRunError)


# --- Tasks ----------------------------------------------------------------------------------------


@task(name="open_pipeline_run", cache_policy=NO_CACHE, retry_condition_fn=_retry_unless_locked, **DB_RETRIES)
def open_pipeline_run(window_start: datetime, window_end: datetime, trigger_type: str) -> uuid.UUID:
    """Create the row in reporting.pipeline_runs, which is also the lock of the window."""
    return store.create_pending_run(window_start, window_end, trigger_type)


@task(name="plan_extraction", cache_policy=NO_CACHE, **DB_RETRIES)
def plan_extraction(run_id: uuid.UUID, window_start: datetime, window_end: datetime, lookback_weeks: int) -> dict[str, Any]:
    """Fix the snapshot and decide which weeks to recompute: window + lookback + weeks with late events."""
    snapshot_max_id = store.current_snapshot_id()
    store.start_run(run_id, snapshot_max_id, runtime.flow_run.id)

    first = window_start - lookback_weeks * WEEK
    weeks = {(first + n * WEEK).date() for n in range((window_end - first) // WEEK)}
    previous = store.last_completed_watermark()
    late_weeks: list[date] = []
    if previous:
        late_weeks = store.find_late_weeks(previous["snapshot_max_id"], snapshot_max_id, previous["window_end"])
    return {
        "snapshot_max_id": snapshot_max_id,
        "weeks": sorted(weeks.union(late_weeks)),
        "late_weeks": late_weeks,
        "invalidates_run_id": previous["run_id"] if late_weeks else None,
    }


@task(name="extract_telemetry_events", cache_policy=NO_CACHE, **DB_RETRIES)
def extract_telemetry_events(weeks: list[date], snapshot_max_id: int) -> pd.DataFrame:
    """The four business events of those weeks, up to the snapshot, in a READ ONLY transaction."""
    return store.read_events(weeks, snapshot_max_id)


# No retries: deterministic, a failure here is a defect and would fail again.
@task(name="validate_telemetry_events", cache_policy=NO_CACHE)
def validate_telemetry_events(raw_events: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """(valid events, rejected count by reason). Rejected events are counted, never hidden in a catch-all group."""
    valid, rejected = process.split_valid_rejected(process.normalize_events(raw_events))
    return valid, {reason: int(count) for reason, count in rejected["reason"].value_counts().items()}


def transform_cache_key(_context: Any, parameters: dict[str, Any]) -> str:
    """Cache key = version of the rules + SHA-256 of the validated events themselves.

    Keyed by content rather than by window: if one late event arrives the key changes and the week is recomputed,
    so a cached result can never be stale.
    """
    content = parameters["valid_events"].to_csv(index=False).encode()
    return f"transform-weekly-performance-v{TRANSFORM_VERSION}-{hashlib.sha256(content).hexdigest()}"


# Valid for one hour: the ticket asks not to repeat a task that succeeded within the last hour. It covers a retry or a
# manual re-run after a failed load; the next weekly run always computes again. No retries: pure function.
@task(
    name="transform_weekly_performance",
    cache_key_fn=transform_cache_key,
    cache_expiration=timedelta(hours=1),
    persist_result=True,
)
def transform_weekly_performance(valid_events: pd.DataFrame) -> pd.DataFrame:
    """One row per office x programme_id x week_start with the KPIs."""
    return process.aggregate_weekly(valid_events)


@task(name="load_weekly_performance", cache_policy=NO_CACHE, **DB_RETRIES)
def load_weekly_performance(weekly: pd.DataFrame, run_id: uuid.UUID) -> int:
    """Upsert on unique (office, programme_id, week_start). Retrying is safe: values are replaced, not added."""
    return store.upsert_weekly(weekly.to_dict(orient="records"), run_id)


# One retry: the data is already loaded, so this only has to survive a dropped connection.
@task(name="verify_weekly_performance", cache_policy=NO_CACHE, retries=1, retry_delay_seconds=30)
def verify_weekly_performance(weekly: pd.DataFrame) -> None:
    """Read back the rows of this run and compare every KPI. Raises VerificationError on any difference."""
    if weekly.empty:
        return

    def by_key(rows: list[dict[str, Any]]) -> dict[tuple, dict[str, Any]]:
        return {(row["office"], row["programme_id"], row["week_start"]): row for row in rows}

    stored = by_key(store.read_weekly(sorted(set(weekly["week_start"]))))
    expected = by_key(weekly.to_dict(orient="records"))
    different = [key for key, row in expected.items() if stored.get(key) != row]
    if different:
        raise VerificationError(f"{len(different)} of {len(expected)} rows are missing or differ in the destination")


# Same three retries but short: these are one-row updates between phases and must not stall the run.
@task(name="record_run_phase", cache_policy=NO_CACHE, retries=3, retry_delay_seconds=[2, 10, 30])
def record_run_phase(run_id: uuid.UUID, phase: str, **counters: Any) -> None:
    """Checkpoint in reporting.pipeline_runs."""
    store.update_run(run_id, last_completed_phase=phase, **counters)


@task(name="close_pipeline_run", cache_policy=NO_CACHE, retries=3, retry_delay_seconds=[2, 10, 30])
def close_pipeline_run(run_id: uuid.UUID, details: dict[str, Any]) -> None:
    store.finish_run(run_id, "completed", details=details)


@task(name="export_eval_snapshot", cache_policy=NO_CACHE)
def export_eval_snapshot(weekly: pd.DataFrame, run_id: uuid.UUID, details: dict[str, Any]) -> str:
    """OPTIONAL: a JSON copy of the result in data/eval/, for audits. Nothing downstream depends on it."""
    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    path = EVAL_DIR / f"{run_id}.json"
    content = {"run_id": str(run_id), "details": details, "rows": weekly.to_dict(orient="records")}
    path.write_text(json.dumps(content, default=str, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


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
    """extract -> validate -> transform -> load -> verify for [window_start, window_end) (default: last closed week).

    `run_id` is given when the caller already registered the run (POST /reporting/pipeline-runs).
    """
    logger = get_run_logger()
    if window_start is None or window_end is None:
        window_start, window_end = store.week_bounds(store.last_closed_week())
    _check_window(window_start, window_end)
    if lookback_weeks < 0:
        raise ValueError("lookback_weeks cannot be negative")

    if run_id is None:
        run_id = open_pipeline_run(window_start, window_end, trigger_type)

    details: dict[str, Any] = {}
    try:
        plan = plan_extraction(run_id, window_start, window_end, lookback_weeks)

        raw_events = extract_telemetry_events(plan["weeks"], plan["snapshot_max_id"])
        ids = {} if raw_events.empty else {"min_source_id": int(raw_events["id"].min()), "max_source_id": int(raw_events["id"].max())}
        record_run_phase(
            run_id, "extracted", records_extracted=len(raw_events), weeks_affected=plan["weeks"],
            invalidates_run_id=plan["invalidates_run_id"], **ids,
        )

        valid_events, rejected = validate_telemetry_events(raw_events)
        record_run_phase(run_id, "validated", records_rejected=sum(rejected.values()))
        if rejected:
            logger.warning("Rejected events by reason: %s", rejected)

        weekly = transform_weekly_performance(valid_events)
        record_run_phase(run_id, "transformed")
        details = {
            "rejected_by_reason": rejected,
            "total_material_cost_by_currency": process.totals_by_currency(weekly),
            "zero_activity": process.offices_without_activity(valid_events, (window_end - WEEK).date()),
            "late_weeks": [week.isoformat() for week in plan["late_weeks"]],
        }

        # Critical, but handled here instead of propagating: the run must say how much was committed before it stops.
        load_state = load_weekly_performance(weekly, run_id, return_state=True)
        if load_state.is_failed():
            cause = load_state.result(raise_on_failure=False)
            raise LoadError(f"Load failed after retries: {store.safe_error(cause)}") from cause
        records_loaded = load_state.result()
        record_run_phase(run_id, "loaded")

        verify_weekly_performance(weekly)
        record_run_phase(run_id, "verified")

        # Optional: a failure is recorded and the run still completes.
        export_state = export_eval_snapshot(weekly, run_id, details, return_state=True)
        if export_state.is_failed():
            warning = store.safe_error(export_state.result(raise_on_failure=False))
            logger.warning("Optional step export_eval_snapshot failed, the run continues: %s", warning)
            details["warnings"] = [f"export_eval_snapshot: {warning}"]

        close_pipeline_run(run_id, details)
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
