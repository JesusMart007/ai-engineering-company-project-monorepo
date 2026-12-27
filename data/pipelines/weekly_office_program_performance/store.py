"""Database access of the pipeline: reads telemetry_events, writes only to the `reporting` schema.

TELEMETRY_READER_DATABASE_URL and REPORTING_WRITER_DATABASE_URL allow one least-privilege role each;
both fall back to DATABASE_URL (real environment first, then services/api/.env).
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError, IntegrityError, ProgrammingError

from data.process.weekly_office_program_performance import BUSINESS_EVENT_TYPES

FLOW_NAME = "weekly-office-program-performance"
READER_URL_ENV = "TELEMETRY_READER_DATABASE_URL"
WRITER_URL_ENV = "REPORTING_WRITER_DATABASE_URL"
LOAD_BATCH_SIZE = 200
# A run still active after this long is dead (killed process, restarted container): it must not hold the lock.
MAX_RUN_AGE = timedelta(minutes=60)
WEEK = timedelta(days=7)

REPO_ROOT = Path(__file__).resolve().parents[3]
SQL_DIR = Path(__file__).resolve().parent / "sql"
UNDEFINED_TABLE = "42P01"

RUN_COLUMNS = (
    "run_id, flow_name, trigger_type, status, window_start, window_end, started_at, finished_at, records_extracted, "
    "records_rejected, records_loaded, last_completed_phase, error_message, invalidates_run_id"
)


class ActiveRunError(RuntimeError):
    """Another run holds the lock of this window."""

    def __init__(self, active_run_id: uuid.UUID | None) -> None:
        super().__init__(f"A run is already active for this window: {active_run_id}")
        self.active_run_id = active_run_id


def _sql(name: str) -> str:
    return (SQL_DIR / name).read_text(encoding="utf-8")


def _database_url(name: str) -> str:
    load_dotenv(REPO_ROOT / "services" / "api" / ".env")  # never overrides the real environment
    url = (os.environ.get(name) or os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        raise RuntimeError(f"Set DATABASE_URL (or {name}) in the environment or in services/api/.env")
    return re.sub(r"^postgres(ql)?://", "postgresql+psycopg2://", url)


@lru_cache(maxsize=1)
def reader_engine() -> Engine:
    """Every transaction is READ ONLY: Postgres itself rejects a write to telemetry_events."""
    return create_engine(
        _database_url(READER_URL_ENV), pool_pre_ping=True, pool_size=1, max_overflow=1,
        execution_options={"postgresql_readonly": True},
    )


@lru_cache(maxsize=1)
def writer_engine() -> Engine:
    return create_engine(_database_url(WRITER_URL_ENV), pool_pre_ping=True, pool_size=1, max_overflow=2)


def safe_error(error: BaseException) -> str:
    """One line fit for `error_message`: no SQL parameters (event data) and no credentials."""
    source = error.orig if isinstance(error, DBAPIError) and error.orig is not None else error
    lines = str(source).strip().splitlines()
    message = re.sub(r"://[^@\s]+@", "://***@", lines[0] if lines else "")
    return f"{type(error).__name__}: {message}"[:500]


def week_bounds(week_start: date) -> tuple[datetime, datetime]:
    """[Monday 00:00, next Monday 00:00) UTC."""
    start = datetime.combine(week_start, time(), UTC)
    return start, start + WEEK


def last_closed_week(now: datetime | None = None) -> date:
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    return today - timedelta(days=today.weekday()) - WEEK


# --- Source (read only) ---------------------------------------------------------------------------


def current_snapshot_id() -> int:
    with reader_engine().connect() as connection:
        return connection.execute(text("select coalesce(max(id), 0) from telemetry_events")).scalar_one()


def find_late_weeks(after_id: int, snapshot_max_id: int, before: datetime) -> list[date]:
    """Weeks already published that received events since the last completed run (`id` = arrival order)."""
    statement = text(
        "select distinct date_trunc('week', timestamp at time zone 'UTC')::date as week from telemetry_events "
        "where event_type = any(:types) and id > :after_id and id <= :snapshot and timestamp < :before order by week"
    )
    parameters = {"types": list(BUSINESS_EVENT_TYPES), "after_id": after_id, "snapshot": snapshot_max_id, "before": before}
    with reader_engine().connect() as connection:
        return list(connection.execute(statement, parameters).scalars())


def read_events(weeks: list[date], snapshot_max_id: int) -> pd.DataFrame:
    parameters = {
        "event_types": list(BUSINESS_EVENT_TYPES),
        "first_moment": week_bounds(min(weeks))[0],
        "last_moment": week_bounds(max(weeks))[1],
        "weeks": weeks,
        "snapshot_max_id": snapshot_max_id,
    }
    with reader_engine().connect() as connection:
        return pd.read_sql(text(_sql("extract.sql")), connection, params=parameters)


# --- Control table --------------------------------------------------------------------------------


def ensure_reporting_schema() -> None:
    with writer_engine().begin() as connection:
        # Serializes two first runs: `create ... if not exists` is not safe against itself.
        connection.execute(text("select pg_advisory_xact_lock(hashtext('reporting.schema'))"))
        connection.execute(text(_sql("schema.sql")))


def _release_dead_runs(connection: Connection) -> None:
    connection.execute(
        text(
            "update reporting.pipeline_runs set status = 'failed', finished_at = now(), "
            "error_message = 'Run abandoned: exceeded the maximum duration' "
            "where flow_name = :flow and status in ('pending', 'running') and started_at < now() - :max_age"
        ),
        {"flow": FLOW_NAME, "max_age": MAX_RUN_AGE},
    )


def create_pending_run(window_start: datetime, window_end: datetime, trigger_type: str) -> uuid.UUID:
    """Insert the run and take the lock of its window. Raises ActiveRunError if it is taken."""
    ensure_reporting_schema()
    run_id = uuid.uuid4()
    window = {"flow": FLOW_NAME, "start": window_start, "end": window_end}
    with writer_engine().begin() as connection:
        _release_dead_runs(connection)
    try:
        with writer_engine().begin() as connection:
            connection.execute(
                text(
                    "insert into reporting.pipeline_runs (run_id, flow_name, trigger_type, window_start, window_end, status) "
                    "values (:run_id, :flow, :trigger, :start, :end, 'pending')"
                ),
                {**window, "run_id": run_id, "trigger": trigger_type},
            )
    except IntegrityError as error:
        if getattr(error.orig, "pgcode", None) != "23505":  # unique_violation: the lock index
            raise
        with writer_engine().connect() as connection:
            active = connection.execute(
                text(
                    "select run_id from reporting.pipeline_runs where flow_name = :flow and window_start = :start "
                    "and window_end = :end and status in ('pending', 'running')"
                ),
                window,
            ).scalar_one_or_none()
        raise ActiveRunError(active) from None
    return run_id


def start_run(run_id: uuid.UUID, snapshot_max_id: int, prefect_flow_run_id: uuid.UUID | None) -> None:
    with writer_engine().begin() as connection:
        updated = connection.execute(
            text(
                "update reporting.pipeline_runs set status = 'running', started_at = now(), last_completed_phase = 'started', "
                "snapshot_max_id = :snapshot, prefect_flow_run_id = :prefect_id "
                # A retry after a lost connection finds the row already running: same run, same effect.
                "where run_id = :run_id and status in ('pending', 'running')"
            ),
            {"run_id": run_id, "snapshot": snapshot_max_id, "prefect_id": prefect_flow_run_id},
        ).rowcount
    if updated != 1:
        raise RuntimeError(f"Run {run_id} is not active")


def last_completed_watermark() -> dict[str, Any] | None:
    """Newest snapshot and window end over the completed runs, and the id of the latest one."""
    with writer_engine().connect() as connection:
        row = connection.execute(
            text(
                "select run_id, max(snapshot_max_id) over () as snapshot_max_id, max(window_end) over () as window_end "
                "from reporting.pipeline_runs where flow_name = :flow and status = 'completed' "
                "order by started_at desc limit 1"
            ),
            {"flow": FLOW_NAME},
        ).mappings().one_or_none()
    return dict(row) if row else None


_UPDATABLE = {
    "last_completed_phase", "records_extracted", "records_rejected", "min_source_id", "max_source_id",
    "weeks_affected", "invalidates_run_id",
}


def update_run(run_id: uuid.UUID, **fields: Any) -> None:
    unknown = set(fields) - _UPDATABLE
    if unknown:
        raise ValueError(f"Not updatable: {sorted(unknown)}")
    assignments = ", ".join(f"{name} = :{name}" for name in fields)
    with writer_engine().begin() as connection:
        connection.execute(
            text(f"update reporting.pipeline_runs set {assignments} where run_id = :run_id"), {**fields, "run_id": run_id}
        )


def finish_run(run_id: uuid.UUID, status: str, error_message: str | None = None, details: dict[str, Any] | None = None) -> None:
    """Close the run and release its lock. A run that is already closed keeps its result."""
    with writer_engine().begin() as connection:
        connection.execute(
            text(
                "update reporting.pipeline_runs set status = :status, finished_at = now(), error_message = :error, "
                "details = cast(:details as jsonb) where run_id = :run_id and status in ('pending', 'running')"
            ),
            {"run_id": run_id, "status": status, "error": error_message, "details": json.dumps(details or {})},
        )


# --- Destination ----------------------------------------------------------------------------------


def upsert_weekly(rows: list[dict[str, Any]], run_id: uuid.UUID | None = None) -> int:
    """Upsert in batches, one transaction each. `records_loaded` moves in the same transaction as its batch,
    so after a crash it says exactly how many rows were committed."""
    upsert = text(_sql("upsert.sql"))
    loaded = 0
    for offset in range(0, len(rows), LOAD_BATCH_SIZE):
        batch = rows[offset : offset + LOAD_BATCH_SIZE]
        with writer_engine().begin() as connection:
            connection.execute(upsert, batch)
            if run_id is not None:
                connection.execute(
                    text("update reporting.pipeline_runs set records_loaded = :loaded where run_id = :run_id"),
                    {"loaded": loaded + len(batch), "run_id": run_id},
                )
        loaded += len(batch)
    return loaded


_KPI_SELECT = (
    "select office, programme_id, week_start, total_material_cost, kits_delivered_count, shortage_events_count, "
    "cost_variance_events_count, currency from reporting.weekly_office_program_performance "
)


def read_weekly(weeks: list[date]) -> list[dict[str, Any]]:
    with writer_engine().connect() as connection:
        rows = connection.execute(
            text(_KPI_SELECT + "where week_start = any(:weeks) order by week_start, office desc, programme_id"), {"weeks": weeks}
        ).mappings()
        return [dict(row) for row in rows]


def latest_week() -> date | None:
    with writer_engine().connect() as connection:
        return connection.execute(text("select max(week_start) from reporting.weekly_office_program_performance")).scalar()


def latest_run(flow_name: str) -> dict[str, Any] | None:
    with writer_engine().connect() as connection:
        row = connection.execute(
            text(f"select {RUN_COLUMNS} from reporting.pipeline_runs where flow_name = :flow order by started_at desc limit 1"),
            {"flow": flow_name},
        ).mappings().one_or_none()
    return dict(row) if row else None


def is_missing_table(error: ProgrammingError) -> bool:
    return getattr(error.orig, "pgcode", None) == UNDEFINED_TABLE
