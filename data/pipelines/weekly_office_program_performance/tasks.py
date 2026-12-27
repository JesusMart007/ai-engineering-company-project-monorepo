"""Prefect tasks of the pipeline. Subflows (subflows.py) and the main flow (pipeline.py) put them together."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
from prefect import runtime, task
from prefect.cache_policies import NO_CACHE

from data.pipelines.weekly_office_program_performance import store
from data.pipelines.weekly_office_program_performance.store import REPO_ROOT, WEEK, ActiveRunError
from data.process import weekly_office_program_performance as process

EVAL_DIR = REPO_ROOT / "data" / "eval" / "weekly_office_program_performance"

# Three retries for anything that talks to Postgres: a dropped pooler connection recovers in seconds and a
# Supabase restart in a few minutes, and 30 s + 2 min + 8 min covers both. A longer outage needs a person, and
# more retries would only hold the lock of the window. Jitter keeps runs from reconnecting all at once.
DB_RETRIES = {"retries": 3, "retry_delay_seconds": [30, 120, 480], "retry_jitter_factor": 0.3}

# Bump when the aggregation rules change, so results cached under the old rules are not reused.
TRANSFORM_VERSION = "1"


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


def kpi_cache_key(context: Any, parameters: dict[str, Any]) -> str:
    """Cache key = task (the KPI) + version of the rules + SHA-256 of the events themselves.

    Keyed by content rather than by window: if one late event arrives the key changes and the KPI is recomputed,
    so a cached result can never be stale.
    """
    content = parameters["events"].to_csv(index=False).encode()
    return f"{context.task.name}-v{TRANSFORM_VERSION}-{hashlib.sha256(content).hexdigest()}"


# Valid for one hour: the ticket asks not to repeat a task that succeeded within the last hour. It covers a retry or a
# manual re-run after a failed load; the next weekly run always computes again. No retries: pure functions.
KPI_CACHE = {"cache_key_fn": kpi_cache_key, "cache_expiration": timedelta(hours=1), "persist_result": True}


@task(name="prepare_office_program_events", cache_policy=NO_CACHE)
def prepare_office_program_events(valid_events: pd.DataFrame) -> pd.DataFrame:
    """Drop repeated event_id and assign each event to its week."""
    return process.prepare_events(valid_events)


@task(name="calculate_total_material_cost", **KPI_CACHE)
def calculate_total_material_cost(events: pd.DataFrame) -> pd.DataFrame:
    """KPI: Costo de material por oficina/programa."""
    return process.total_material_cost(events)


@task(name="calculate_kits_delivered_count", **KPI_CACHE)
def calculate_kits_delivered_count(events: pd.DataFrame) -> pd.DataFrame:
    """KPI: Kits entregados."""
    return process.kits_delivered_count(events)


@task(name="calculate_shortage_events_count", **KPI_CACHE)
def calculate_shortage_events_count(events: pd.DataFrame) -> pd.DataFrame:
    """KPI: Frecuencia de escasez."""
    return process.shortage_events_count(events)


@task(name="calculate_cost_variance_events_count", **KPI_CACHE)
def calculate_cost_variance_events_count(events: pd.DataFrame) -> pd.DataFrame:
    """KPI: Frecuencia de variación de costo."""
    return process.cost_variance_events_count(events)


@task(name="transform_weekly_performance", cache_policy=NO_CACHE)
def transform_weekly_performance(*kpis: pd.DataFrame) -> pd.DataFrame:
    """Join the KPIs into one row per office x programme_id x week_start."""
    return process.combine_kpis(*kpis)


@task(name="load_weekly_performance", cache_policy=NO_CACHE, **DB_RETRIES)
def load_weekly_performance(weekly: pd.DataFrame, run_id: uuid.UUID | None = None) -> int:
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
