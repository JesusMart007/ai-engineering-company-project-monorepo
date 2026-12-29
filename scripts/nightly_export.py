"""Nightly telemetry job: backs up one day of `telemetry_events` to CSV and launches the business pipeline.

    python scripts/nightly_export.py                          # yesterday (UTC)
    TARGET_DATE=2026-07-14 python scripts/nightly_export.py   # any closed day

A process of its own, never part of the API. Its state lives in `job_runs` (services/job_runner.py).

* The CSV (data/raw/telemetry_YYYY-MM-DD.csv) is a backup: the pipeline reads the database, never this file.
* The pipeline is weekly, so it receives the last week that was closed when `target_date` ended.

Exit codes: 0 completed, already done or another instance running; 1 failed; 2 invalid TARGET_DATE;
128 + n interrupted by signal n.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time as clock
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.append(str(REPO_ROOT))  # `python scripts/nightly_export.py` only adds this file's folder

from sqlalchemy import text  # noqa: E402

from data.pipelines.weekly_office_program_performance import store  # noqa: E402
from services import job_runner  # noqa: E402

JOB_NAME = "nightly_export"
RAW_DIR = REPO_ROOT / "data" / "raw"
PIPELINE = [sys.executable, str(REPO_ROOT / "data" / "pipelines" / "pipeline.py")]
PIPELINE_TIMEOUT_SECONDS = 3600  # well below job_runner.MAX_RUN_AGE: a live run is never taken for an abandoned one
CSV_COLUMNS = ("id", "event_id", "timestamp", "event_type", "service", "user_id", "session_id", "tags")

logger = logging.getLogger(JOB_NAME)


class PipelineError(RuntimeError):
    """The pipeline subprocess did not finish correctly."""


def configure_logging() -> None:
    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03dZ %(levelname)s job=%(name)s status=%(status)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S"
    )
    formatter.converter = clock.gmtime
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logger.handlers = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False


def log(level: int, status: str, message: str, *arguments: object) -> None:
    logger.log(level, message, *arguments, extra={"status": status})


def resolve_target_date(now: datetime | None = None) -> date:
    """TARGET_DATE, or yesterday in UTC. Only closed days: a partial day would be marked as completed forever."""
    today = (now or datetime.now(UTC)).astimezone(UTC).date()
    raw = os.environ.get("TARGET_DATE", "").strip()
    if not raw:
        return today - timedelta(days=1)
    try:
        target_date = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"TARGET_DATE must be a date in YYYY-MM-DD format, not {raw!r}") from None
    if target_date >= today:
        raise ValueError(f"TARGET_DATE must be before today in UTC ({today}), not {target_date}")
    return target_date


def export_csv(target_date: date) -> Path:
    """The day's events, only if the file does not exist. Written aside and renamed, so it is never half a file."""
    path = RAW_DIR / f"telemetry_{target_date}.csv"
    if path.exists():
        log(logging.INFO, "processing", "target_date=%s CSV already exists, kept: %s", target_date, path.name)
        return path
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    start = datetime.combine(target_date, time(), UTC)
    query = text(
        f"select {', '.join(CSV_COLUMNS)} from telemetry_events where timestamp >= :start and timestamp < :end order by id"
    )
    partial = path.with_suffix(".csv.partial")
    count = 0
    try:
        with partial.open("w", encoding="utf-8", newline="") as file, store.reader_engine().connect() as connection:
            writer = csv.writer(file)
            writer.writerow(CSV_COLUMNS)
            rows = connection.execution_options(stream_results=True).execute(query, {"start": start, "end": start + timedelta(days=1)})
            for row in rows.mappings():
                writer.writerow({
                    **row,
                    "timestamp": row["timestamp"].astimezone(UTC).isoformat(),
                    "tags": json.dumps(row["tags"], ensure_ascii=False, sort_keys=True),
                }.values())
                count += 1
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)
    log(logging.INFO, "processing", "target_date=%s CSV exported: %s (%d rows)", target_date, path.name, count)
    return path


def run_pipeline(target_date: date) -> None:
    """The weekly pipeline, as a subprocess. It keeps its own record in reporting.pipeline_runs."""
    week_start = store.last_closed_week(datetime.combine(target_date + timedelta(days=1), time(), UTC))
    trigger = "backfill" if os.environ.get("TARGET_DATE", "").strip() else "scheduled"
    log(logging.INFO, "processing", "target_date=%s pipeline started: week_start=%s trigger=%s", target_date, week_start, trigger)
    process = subprocess.Popen(
        [*PIPELINE, "--week-start", week_start.isoformat(), "--trigger-type", trigger],
        cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
    )
    timed_out = threading.Event()
    timer = threading.Timer(PIPELINE_TIMEOUT_SECONDS, lambda: (timed_out.set(), process.kill()))
    timer.daemon = True
    timer.start()
    last_line, cause = "no output", None
    try:
        # Line by line: the pipeline may wait minutes between retries, and the log must show it while it happens.
        for line in filter(None, map(str.strip, process.stdout)):
            log(logging.INFO, "processing", "target_date=%s pipeline> %s", target_date, line)
            last_line = line
            if line.startswith("Pipeline failed:"):
                cause = line
        returncode = process.wait()
    finally:
        timer.cancel()
        if process.poll() is None:  # interrupted by a signal: never leave the pipeline running on its own
            process.kill()
            process.wait()
        process.stdout.close()
    if timed_out.is_set():
        raise PipelineError(f"Pipeline stopped: longer than {PIPELINE_TIMEOUT_SECONDS} s")
    if returncode != 0:
        # The pipeline prints its cause as "Pipeline failed: ..."; if it died earlier, its last line is the best clue.
        raise PipelineError(f"Pipeline exited with code {returncode}. {cause or last_line}")


def record_failure(run_id: int, message: str, attempts: int = 3) -> None:
    """No run may stay in `processing`. Retried, because a dropped connection may be what made the job fail."""
    for attempt in range(1, attempts + 1):
        try:
            job_runner.mark_failed(run_id, message)
            return
        except Exception as error:
            log(logging.ERROR, "failed", "run_id=%s could not record the failure (%d/%d): %s", run_id, attempt, attempts, store.safe_error(error))
            if attempt < attempts:
                clock.sleep(2 * attempt)
    # Database unreachable: the next execution closes this run (job_runner.release_abandoned_runs).


def run(target_date: date) -> int:
    job_runner.ensure_schema()
    if released := job_runner.release_abandoned_runs(JOB_NAME):
        log(logging.ERROR, "failed", "closed %d abandoned run(s) of a process that died", released)

    if job_runner.has_completed_for_date(JOB_NAME, target_date):
        log(logging.INFO, "skipped", "target_date=%s duplicate: already completed, nothing to do", target_date)
        return 0
    if job_runner.has_processing_lock(JOB_NAME):
        log(logging.INFO, "cancelled", "target_date=%s another instance is processing, nothing to do", target_date)
        return 0

    run_id = job_runner.create_run(JOB_NAME, target_date)
    failure: str | None = "Interrupted"
    try:
        log(logging.INFO, "pending", "target_date=%s run_id=%s registered", target_date, run_id)
        job_runner.start_run(run_id)
        log(logging.INFO, "processing", "target_date=%s run_id=%s started", target_date, run_id)
        export_csv(target_date)
        run_pipeline(target_date)
        job_runner.mark_completed(run_id)
        failure = None
        log(logging.INFO, "completed", "target_date=%s run_id=%s finished", target_date, run_id)
        return 0
    except (job_runner.JobLockedError, job_runner.AlreadyCompletedError) as reason:
        # Both checks above passed, but another instance started at the same time and was faster.
        job_runner.discard_run(run_id)
        failure = None
        status = "cancelled" if isinstance(reason, job_runner.JobLockedError) else "skipped"
        log(logging.INFO, status, "target_date=%s run_id=%s discarded: another instance was faster", target_date, run_id)
        return 0
    except Exception as error:
        failure = store.safe_error(error)
        log(logging.ERROR, "failed", "target_date=%s run_id=%s %s", target_date, run_id, failure)
        return 1
    except BaseException as error:  # a signal: recorded too, then the process ends
        failure = f"Interrupted ({type(error).__name__}: {error})"
        log(logging.ERROR, "failed", "target_date=%s run_id=%s %s", target_date, run_id, failure)
        raise
    finally:
        if failure is not None:
            record_failure(run_id, failure)


def _stop(signum: int, _frame: object) -> None:
    """Turns a signal (docker stop, Ctrl+C) into an exception, so the run is closed as failed. Only the first one."""
    for each in (signal.SIGTERM, signal.SIGINT):
        signal.signal(each, signal.SIG_IGN)
    raise SystemExit(128 + signum)


def main() -> int:
    configure_logging()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, _stop)
    try:
        target_date = resolve_target_date()
    except ValueError as error:
        log(logging.ERROR, "failed", "%s", error)
        return 2
    try:
        return run(target_date)
    except Exception as error:  # before there was a row to update: usually, no database
        log(logging.ERROR, "failed", "target_date=%s %s", target_date, store.safe_error(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
