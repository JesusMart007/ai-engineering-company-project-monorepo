"""Nightly job: target date, state machine, lock and idempotency.

    uv run --project services/api pytest scripts/tests/test_nightly_export.py

The tests with a database need a disposable LOCAL Postgres, which they empty (they are skipped without it):

    docker run -d --rm --name nexova-nightly-pg -e POSTGRES_PASSWORD=local -p 127.0.0.1:55432:5432 postgres:16-alpine
    PIPELINE_TEST_DATABASE_URL=postgresql://postgres:local@127.0.0.1:55432/postgres uv run --project services/api pytest scripts/tests/test_nightly_export.py
"""

from __future__ import annotations

import csv
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import nightly_export as job  # noqa: E402
from services import job_runner  # noqa: E402

URL = os.environ.get("PIPELINE_TEST_DATABASE_URL", "")
if URL and make_url(URL).host not in {"localhost", "127.0.0.1"}:
    raise RuntimeError("PIPELINE_TEST_DATABASE_URL must be a local, disposable database: these tests empty it")
needs_db = pytest.mark.skipif(not URL, reason="PIPELINE_TEST_DATABASE_URL is not set")

DAY = date(2026, 7, 14)


# --- Without a database ---------------------------------------------------------------------------


def test_default_target_is_yesterday_in_utc(monkeypatch):
    monkeypatch.delenv("TARGET_DATE", raising=False)
    # 00:30 in Madrid on the 16th is still the 15th in UTC.
    assert job.resolve_target_date(datetime.fromisoformat("2026-07-16T00:30:00+02:00")) == DAY


def test_target_date_overrides_the_default(monkeypatch):
    monkeypatch.setenv("TARGET_DATE", "2026-07-14")
    assert job.resolve_target_date() == DAY


@pytest.mark.parametrize("value", ["14/07/2026", "2026-02-30", "2026-07-20", "2026-07-21"])
def test_malformed_or_still_open_days_are_refused(monkeypatch, value):
    monkeypatch.setenv("TARGET_DATE", value)
    with pytest.raises(ValueError, match="TARGET_DATE"):
        job.resolve_target_date(datetime(2026, 7, 20, 12, tzinfo=UTC))


def test_the_job_does_not_load_the_api():
    code = "import sys; sys.path.insert(0, 'scripts'); import nightly_export; print('fastapi' in sys.modules or 'main' in sys.modules)"
    result = subprocess.run([sys.executable, "-c", code], cwd=SCRIPTS.parent, capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "False"


@pytest.mark.parametrize(("target", "week"), [("2026-07-18", "2026-07-06"), ("2026-07-19", "2026-07-13"), ("2026-07-20", "2026-07-13")])
def test_the_pipeline_gets_the_last_week_closed_at_the_end_of_the_day(monkeypatch, tmp_path, target, week):
    received = tmp_path / "arguments"
    monkeypatch.setattr(job, "PIPELINE", [sys.executable, "-c", f"import sys; open({str(received)!r}, 'w').write(' '.join(sys.argv[1:]))"])
    monkeypatch.delenv("TARGET_DATE", raising=False)
    job.run_pipeline(date.fromisoformat(target))
    assert received.read_text() == f"--week-start {week} --trigger-type scheduled"


def test_a_pipeline_that_never_ends_is_stopped(monkeypatch):
    monkeypatch.setattr(job, "PIPELINE", [sys.executable, "-c", "import time; time.sleep(60)"])
    monkeypatch.setattr(job, "PIPELINE_TIMEOUT_SECONDS", 0.5)
    with pytest.raises(job.PipelineError, match="longer than"):
        job.run_pipeline(DAY)


# --- With Postgres --------------------------------------------------------------------------------


@pytest.fixture()
def db(monkeypatch, tmp_path):
    for name in ("DATABASE_URL", job.store.READER_URL_ENV, job.store.WRITER_URL_ENV):
        monkeypatch.setenv(name, URL)
    monkeypatch.setenv("TARGET_DATE", DAY.isoformat())
    monkeypatch.setattr(job, "RAW_DIR", tmp_path / "raw")
    launches = tmp_path / "launches"
    monkeypatch.setattr(job, "PIPELINE", [sys.executable, "-c", f"open({str(launches)!r}, 'a').write('x')"])
    job_runner.engine.cache_clear()
    job.store.reader_engine.cache_clear()
    engine = create_engine(URL.replace("postgresql://", "postgresql+psycopg2://", 1))
    with engine.begin() as connection:
        connection.execute(text("drop table if exists job_runs, telemetry_events"))
        connection.execute(text(
            "create table telemetry_events (id bigserial primary key, event_id text unique, timestamp timestamptz, "
            "event_type text, service text, user_id text, session_id text, tags jsonb)"
        ))
        for event_id, moment in [("before", "2026-07-13T23:59:59.999Z"), ("first", "2026-07-14T00:00:00Z"),
                                 ("last", "2026-07-14T23:59:59.999Z"), ("after", "2026-07-15T00:00:00Z")]:
            connection.execute(
                text("insert into telemetry_events (event_id, timestamp, event_type, service, user_id, session_id, tags) "
                     "values (:id, :moment, 'page_viewed', 'backoffice', 'u', 's', '{\"page\": \"ñ, \\\"x\\\"\"}')"),
                {"id": event_id, "moment": moment},
            )
    job_runner.ensure_schema()
    engine.launches = lambda: len(launches.read_text()) if launches.exists() else 0
    yield engine
    for each in (engine, job_runner.engine(), job.store.reader_engine()):
        each.dispose()
    job_runner.engine.cache_clear()
    job.store.reader_engine.cache_clear()


def runs(db) -> list[dict]:
    with db.connect() as connection:
        return [dict(row) for row in connection.execute(text("select * from job_runs order by id")).mappings()]


@needs_db
def test_success_exports_the_day_and_is_recorded(db):
    assert job.run(DAY) == 0
    with (job.RAW_DIR / "telemetry_2026-07-14.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert [row["event_id"] for row in rows] == ["first", "last"]
    assert rows[0]["timestamp"] == "2026-07-14T00:00:00+00:00"
    assert job.json.loads(rows[0]["tags"]) == {"page": 'ñ, "x"'}
    [record] = runs(db)
    assert (record["status"], record["target_date"], record["error_message"]) == ("completed", DAY, None)
    assert record["created_at"] <= record["started_at"] <= record["finished_at"]


@needs_db
def test_second_run_of_the_same_day_changes_nothing(db):
    job.run(DAY)
    path = job.RAW_DIR / "telemetry_2026-07-14.csv"
    before, records = path.stat().st_mtime_ns, runs(db)
    assert job.run(DAY) == 0
    assert (path.stat().st_mtime_ns, runs(db), db.launches()) == (before, records, 1)
    assert job.run(date(2026, 7, 13)) == 0  # another day is another run
    assert db.launches() == 2


@needs_db
def test_an_existing_csv_is_kept(db):
    job.RAW_DIR.mkdir()
    path = job.RAW_DIR / "telemetry_2026-07-14.csv"
    path.write_text("kept")
    assert job.run(DAY) == 0
    assert path.read_text() == "kept" and db.launches() == 1


@needs_db
def test_pipeline_failure_ends_as_failed_and_can_be_retried(db, monkeypatch):
    working = job.PIPELINE
    monkeypatch.setattr(job, "PIPELINE", [sys.executable, "-c", "print('Pipeline failed: boom'); print('noise'); raise SystemExit(1)"])
    assert job.run(DAY) == 1
    [record] = runs(db)
    assert record["status"] == "failed" and record["finished_at"]
    assert record["error_message"] == "PipelineError: Pipeline exited with code 1. Pipeline failed: boom"
    monkeypatch.setattr(job, "PIPELINE", working)
    assert job.run(DAY) == 0
    assert [record["status"] for record in runs(db)] == ["failed", "completed"]


@needs_db
def test_export_failure_leaves_no_partial_file(db, monkeypatch):
    with db.begin() as connection:
        connection.execute(text("alter table telemetry_events drop column tags"))
    assert job.run(DAY) == 1
    assert runs(db)[0]["status"] == "failed"
    assert list(job.RAW_DIR.iterdir()) == [] and db.launches() == 0


@needs_db
def test_the_failure_is_recorded_even_if_the_first_attempt_cannot(db, monkeypatch):
    attempts, mark_failed = [], job_runner.mark_failed

    def flaky(*arguments):
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("connection reset")
        mark_failed(*arguments)

    monkeypatch.setattr(job_runner, "mark_failed", flaky)
    monkeypatch.setattr(job.clock, "sleep", lambda _: None)
    monkeypatch.setattr(job, "export_csv", lambda _: 1 / 0)
    assert job.run(DAY) == 1
    assert runs(db)[0]["error_message"] == "ZeroDivisionError: division by zero"


@needs_db
def test_a_processing_row_blocks_any_date_and_leaves_no_trace(db):
    job_runner.start_run(job_runner.create_run(job.JOB_NAME, date(2026, 7, 1)))
    assert job.run(DAY) == 0
    assert [record["status"] for record in runs(db)] == ["processing"]
    assert db.launches() == 0


@needs_db
def test_simultaneous_starts_have_a_single_winner(db):
    ids = [job_runner.create_run(job.JOB_NAME, DAY) for _ in range(2)]
    barrier, results = threading.Barrier(2), []

    def start(run_id):
        barrier.wait()
        try:
            job_runner.start_run(run_id)
            results.append("won")
        except job_runner.JobLockedError:
            results.append("locked")

    threads = [threading.Thread(target=start, args=(run_id,)) for run_id in ids]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert sorted(results) == ["locked", "won"]


@needs_db
@pytest.mark.parametrize("winner_finished", [False, True])
def test_losing_the_race_after_the_checks_discards_the_run(db, monkeypatch, winner_finished):
    winner = job_runner.create_run(job.JOB_NAME, DAY)
    job_runner.start_run(winner)
    if winner_finished:
        job_runner.mark_completed(winner)
    monkeypatch.setattr(job_runner, "has_processing_lock", lambda _: False)
    monkeypatch.setattr(job_runner, "has_completed_for_date", lambda *_: False)
    assert job.run(DAY) == 0
    assert [record["id"] for record in runs(db)] == [winner]
    assert db.launches() == 0


@needs_db
def test_abandoned_runs_do_not_hold_the_lock_forever(db):
    job_runner.start_run(job_runner.create_run(job.JOB_NAME, DAY))
    with db.begin() as connection:
        connection.execute(text("update job_runs set started_at = now() - interval '4 hours'"))
    assert job.run(DAY) == 0
    assert [record["status"] for record in runs(db)] == ["failed", "completed"]


@needs_db
def test_sigterm_closes_the_run_as_failed(db, tmp_path):
    code = (
        "import sys, pathlib; sys.path.insert(0, 'scripts'); import nightly_export as job; "
        f"job.RAW_DIR = pathlib.Path({str(tmp_path)!r}); "
        "job.PIPELINE = [sys.executable, '-c', 'import time; time.sleep(60)']; sys.exit(job.main())"
    )
    process = subprocess.Popen([sys.executable, "-c", code], cwd=SCRIPTS.parent, stderr=subprocess.PIPE, text=True)
    for line in process.stderr:
        if "pipeline started" in line:
            break
    time.sleep(0.5)
    process.send_signal(signal.SIGTERM)
    process.communicate(timeout=30)
    assert process.returncode == 128 + signal.SIGTERM
    [record] = runs(db)
    assert record["status"] == "failed" and "Interrupted" in record["error_message"]


@needs_db
def test_every_log_line_has_timestamp_job_and_status(db, capfd):
    assert job.main() == 0
    assert job.main() == 0
    lines = capfd.readouterr().err.splitlines()
    pattern = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z (INFO|ERROR) job=nightly_export status=\w+ .+"
    assert lines and all(re.fullmatch(pattern, line) for line in lines)
    assert "status=skipped" in lines[-1]
