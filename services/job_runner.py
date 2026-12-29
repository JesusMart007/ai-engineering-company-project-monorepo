"""State of the scheduled jobs: the `job_runs` table (services/migrations/001_job_runs.sql).

    pending -> processing -> completed
                         \\-> failed

A row in `processing` IS the lock of its job: there is no other locking mechanism. Leaving that status, for better or
worse, releases it. Independent of the API: nothing here imports FastAPI or services/api.
"""

from __future__ import annotations

import os
import re
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

SERVICES_DIR = Path(__file__).resolve().parent
MIGRATION = SERVICES_DIR / "migrations" / "001_job_runs.sql"
# A run still open after this long is dead (kill -9, power cut): it must not hold the lock forever.
MAX_RUN_AGE = timedelta(hours=3)
UNIQUE_VIOLATION = "23505"


class JobLockedError(RuntimeError):
    """Another run of the same job is in `processing`."""


class AlreadyCompletedError(RuntimeError):
    """The job already completed for that date."""


@lru_cache(maxsize=1)
def engine() -> Engine:
    load_dotenv(SERVICES_DIR / "api" / ".env")  # never overrides the real environment
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("Set DATABASE_URL in the environment or in services/api/.env")
    return create_engine(
        re.sub(r"^postgres(ql)?://", "postgresql+psycopg2://", url),
        pool_pre_ping=True, pool_size=1, max_overflow=1, connect_args={"connect_timeout": 10},
    )


def ensure_schema() -> None:
    with engine().begin() as connection:
        # Serializes two first runs: `create ... if not exists` is not safe against itself.
        connection.execute(text("select pg_advisory_xact_lock(hashtext('job_runs.schema'))"))
        connection.execute(text(MIGRATION.read_text(encoding="utf-8")))


# --- Queries --------------------------------------------------------------------------------------


def has_processing_lock(job_name: str) -> bool:
    with engine().connect() as connection:
        return connection.execute(
            text("select exists(select 1 from job_runs where job_name = :job and status = 'processing')"), {"job": job_name}
        ).scalar_one()


_COMPLETED = text(
    "select exists(select 1 from job_runs where job_name = :job and target_date = :target and status = 'completed')"
)


def has_completed_for_date(job_name: str, target_date: date) -> bool:
    with engine().connect() as connection:
        return connection.execute(_COMPLETED, {"job": job_name, "target": target_date}).scalar_one()


# --- Transitions ----------------------------------------------------------------------------------


def create_run(job_name: str, target_date: date) -> int:
    """Register the run as `pending`, before any work."""
    with engine().begin() as connection:
        return connection.execute(
            text("insert into job_runs (job_name, target_date) values (:job, :target) returning id"),
            {"job": job_name, "target": target_date},
        ).scalar_one()


def start_run(run_id: int) -> None:
    """pending -> processing: takes the lock.

    Raises JobLockedError if another run holds it, or AlreadyCompletedError if one finished that date in the meantime.
    In both cases the row stays `pending`.
    """
    try:
        with engine().begin() as connection:
            run = connection.execute(
                text(
                    "update job_runs set status = 'processing', started_at = now() "
                    "where id = :id and status = 'pending' returning job_name, target_date"
                ),
                {"id": run_id},
            ).one_or_none()
            if run is None:
                raise RuntimeError(f"Job run {run_id} is not pending")
            # Checked again with the lock held: another instance may have completed since the first check.
            if connection.execute(_COMPLETED, {"job": run.job_name, "target": run.target_date}).scalar_one():
                raise AlreadyCompletedError(f"{run.job_name} already completed for {run.target_date}")
    except IntegrityError as error:
        if getattr(error.orig, "pgcode", None) != UNIQUE_VIOLATION:
            raise
        raise JobLockedError(f"Job run {run_id}: another run is processing") from None


def discard_run(run_id: int) -> None:
    """Remove a run that never started because it lost the race for the lock."""
    with engine().begin() as connection:
        connection.execute(text("delete from job_runs where id = :id and status = 'pending'"), {"id": run_id})


def mark_completed(run_id: int) -> None:
    """processing -> completed: releases the lock."""
    with engine().begin() as connection:
        updated = connection.execute(
            text("update job_runs set status = 'completed', finished_at = now() where id = :id and status = 'processing'"),
            {"id": run_id},
        ).rowcount
    if updated != 1:
        raise RuntimeError(f"Job run {run_id} is not processing")


def mark_failed(run_id: int, error_message: str) -> None:
    """-> failed: releases the lock. A run that is already closed keeps its result."""
    with engine().begin() as connection:
        connection.execute(
            text(
                "update job_runs set status = 'failed', finished_at = now(), error_message = :error "
                "where id = :id and status in ('pending', 'processing')"
            ),
            {"id": run_id, "error": error_message},
        )


def release_abandoned_runs(job_name: str) -> int:
    """Close as `failed` the runs whose process died without being able to do it. Returns how many."""
    with engine().begin() as connection:
        return connection.execute(
            text(
                "update job_runs set status = 'failed', finished_at = now(), "
                "error_message = 'Run abandoned: exceeded the maximum duration' where job_name = :job "
                "and status in ('pending', 'processing') and coalesce(started_at, created_at) < now() - :max_age"
            ),
            {"job": job_name, "max_age": MAX_RUN_AGE},
        ).rowcount
