"""The whole flow against a real Postgres (upsert, partial index and jsonb do not exist on SQLite).

Skipped unless PIPELINE_TEST_DATABASE_URL points to a disposable LOCAL database, which it empties:

    docker run -d --rm --name nexova-pipeline-pg -e POSTGRES_PASSWORD=local -p 127.0.0.1:55432:5432 postgres:16-alpine
    PIPELINE_TEST_DATABASE_URL=postgresql://postgres:local@127.0.0.1:55432/postgres uv run pytest tests/test_pipeline_integration.py
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

URL = os.environ.get("PIPELINE_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="PIPELINE_TEST_DATABASE_URL is not set")
if URL and make_url(URL).host not in {"localhost", "127.0.0.1"}:
    raise RuntimeError("PIPELINE_TEST_DATABASE_URL must be a local, disposable database: these tests empty it")

from data.pipelines import pipeline  # noqa: E402
from data.pipelines.weekly_office_program_performance import serving, store, subflows, tasks  # noqa: E402

WEEK = date(2026, 7, 13)
START, END = store.week_bounds(WEEK)
KPIS = "select office, programme_id, week_start, total_material_cost, kits_delivered_count, shortage_events_count, " \
       "cost_variance_events_count, currency from reporting.weekly_office_program_performance order by 1, 2, 3"


@pytest.fixture(scope="module", autouse=True)
def prefect_server():
    from prefect.testing.utilities import prefect_test_harness

    with prefect_test_harness(server_startup_timeout=120):
        yield


@pytest.fixture(autouse=True)
def db(monkeypatch, tmp_path):
    monkeypatch.setenv(store.READER_URL_ENV, URL)
    monkeypatch.setenv(store.WRITER_URL_ENV, URL)
    monkeypatch.setattr(tasks, "EVAL_DIR", tmp_path / "eval")
    # Same number of retries, no waiting.
    for name in ("open_pipeline_run", "plan_extraction", "extract_telemetry_events", "load_weekly_performance",
                 "verify_weekly_performance", "record_run_phase", "close_pipeline_run"):
        monkeypatch.setattr(tasks, name, getattr(tasks, name).with_options(retry_delay_seconds=0, retry_jitter_factor=0))
    store.reader_engine.cache_clear()
    store.writer_engine.cache_clear()

    from telemetry_models import TelemetryEventRow

    engine = create_engine(URL.replace("postgresql://", "postgresql+psycopg2://", 1))
    with engine.begin() as connection:
        connection.execute(text("drop schema if exists reporting cascade"))
        connection.execute(text("drop table if exists telemetry_events"))
        TelemetryEventRow.__table__.create(connection)
    yield engine
    store.reader_engine().dispose()
    store.writer_engine().dispose()
    store.reader_engine.cache_clear()
    store.writer_engine.cache_clear()
    engine.dispose()


def add(db, event_type: str, when: datetime = START + timedelta(days=1), office="valencia", **tags) -> None:
    from telemetry_models import TelemetryEventRow

    tags = {"office": office, "programme_id": "b2b-sales", "currency": {"valencia": "EUR", "miami": "USD"}[office], **tags}
    with db.begin() as connection:
        connection.execute(TelemetryEventRow.__table__.insert().values(
            event_id=str(uuid.uuid4()), timestamp=when, event_type=event_type, service="backend", user_id="u", session_id="s", tags=tags))


def seed(db) -> None:
    add(db, "inbound_order_created", quantity=50, unit_cost=24.81, total_cost=1240.50)
    add(db, "inbound_order_created", office="miami", quantity=1, total_cost=1105)
    add(db, "outbound_order_created", quantity=3)
    add(db, "stock_threshold_triggered", level="low")
    add(db, "kit_cost_variance_detected", office="miami", direction="up")
    add(db, "outbound_order_created", programme_id=None)
    add(db, "inbound_order_created", total_cost="broken")
    add(db, "page_viewed")
    add(db, "outbound_order_created", when=END)  # next week


def run(**options):
    return pipeline.weekly_office_program_performance_flow(window_start=START, window_end=END, trigger_type="manual", **options)


def query(db, sql: str) -> list[dict]:
    with db.connect() as connection:
        return [dict(row) for row in connection.execute(text(sql)).mappings()]


def last_run(db) -> dict:
    return query(db, "select * from reporting.pipeline_runs order by started_at desc limit 1")[0]


def test_two_runs_leave_the_same_rows_and_do_not_touch_telemetry(db):
    seed(db)
    events = query(db, "select * from telemetry_events order by id")
    first = run()
    rows = query(db, KPIS)
    assert [(r["office"], r["total_material_cost"], r["kits_delivered_count"], r["shortage_events_count"], r["cost_variance_events_count"], r["currency"]) for r in rows] == [
        ("miami", Decimal("1105"), 0, 0, 1, "USD"),
        ("valencia", Decimal("1240.5"), 1, 1, 0, "EUR"),
    ]
    second = run()
    assert query(db, KPIS) == rows
    assert first["run_id"] != second["run_id"]
    assert query(db, "select * from telemetry_events order by id") == events

    record = last_run(db)
    assert (record["status"], record["last_completed_phase"], record["error_message"]) == ("completed", "verified", None)
    assert (record["records_extracted"], record["records_rejected"], record["records_loaded"]) == (7, 2, 2)
    assert record["started_at"] < record["finished_at"]
    assert record["details"]["rejected_by_reason"] == {"null_programme_id": 1, "non_numeric_cost": 1}
    assert len(list(tasks.EVAL_DIR.iterdir())) == 2


def test_kpis_are_cached_until_the_events_change(db, monkeypatch):
    calls = []
    count_kits = tasks.process.kits_delivered_count
    monkeypatch.setattr(tasks.process, "kits_delivered_count", lambda events: calls.append(1) or count_kits(events))
    add(db, "outbound_order_created")
    run()
    run()
    assert len(calls) == 1
    add(db, "outbound_order_created")
    run()
    assert len(calls) == 2
    assert query(db, KPIS)[0]["kits_delivered_count"] == 2


def test_optional_step_failure_does_not_stop_the_run(db, monkeypatch, tmp_path):
    seed(db)
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setattr(tasks, "EVAL_DIR", blocker / "eval")
    assert run()["status"] == "completed"
    assert last_run(db)["details"]["warnings"][0].startswith("export_eval_snapshot: NotADirectoryError")
    assert len(query(db, KPIS)) == 2


def test_transient_extraction_errors_are_retried(db, monkeypatch):
    seed(db)
    read, attempts = store.read_events, []

    def flaky(*arguments):
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectionError("connection reset")
        return read(*arguments)

    monkeypatch.setattr(store, "read_events", flaky)
    assert run()["status"] == "completed"
    assert len(attempts) == 3


def test_failure_in_the_middle_of_the_load_is_recorded_and_the_next_run_repairs_it(db, monkeypatch):
    for n in range(5):
        add(db, "outbound_order_created", programme_id=f"p{n}")
    monkeypatch.setattr(store, "LOAD_BATCH_SIZE", 2)
    with db.begin() as connection:
        store.ensure_reporting_schema()
        connection.execute(text("alter table reporting.weekly_office_program_performance add constraint boom check (programme_id <> 'p2')"))
    with pytest.raises(pipeline.LoadError):
        run()
    failed = last_run(db)
    assert (failed["status"], failed["last_completed_phase"], failed["records_loaded"]) == ("failed", "transformed", 2)
    assert failed["finished_at"] and "LoadError" in failed["error_message"]
    assert len(query(db, KPIS)) == 2  # whole batches only

    with db.begin() as connection:
        connection.execute(text("alter table reporting.weekly_office_program_performance drop constraint boom"))
    assert run()["records_loaded"] == 5  # the failed run released the lock
    assert len(query(db, KPIS)) == 5


def test_one_active_run_per_window_and_dead_runs_are_released(db):
    active = serving.trigger_pipeline_run(WEEK)
    with pytest.raises(store.ActiveRunError) as error:
        run()
    assert error.value.active_run_id == active["run_id"]
    with db.begin() as connection:
        connection.execute(text("update reporting.pipeline_runs set started_at = now() - interval '61 minutes'"))
    assert run()["status"] == "completed"
    statuses = {row["run_id"]: row["status"] for row in query(db, "select run_id, status from reporting.pipeline_runs")}
    assert statuses[active["run_id"]] == "failed" and len(statuses) == 2


def test_late_events_recompute_their_week_beyond_the_lookback(db):
    old = START - timedelta(weeks=6)
    add(db, "outbound_order_created", when=old + timedelta(days=1))
    pipeline.weekly_office_program_performance_flow(window_start=old, window_end=old + timedelta(weeks=1), trigger_type="backfill")
    first = run()
    add(db, "outbound_order_created", when=old + timedelta(days=2))
    run()
    assert query(db, KPIS)[0]["kits_delivered_count"] == 2
    record = last_run(db)
    assert old.date() in record["weeks_affected"] and str(record["invalidates_run_id"]) == first["run_id"]


def test_the_reader_cannot_write(db):
    with pytest.raises(DBAPIError, match="read-only transaction"), store.reader_engine().begin() as connection:
        connection.execute(text("delete from telemetry_events"))


def test_open_week_is_refused(db):
    start, end = store.week_bounds(store.last_closed_week() + timedelta(weeks=1))
    with pytest.raises(ValueError, match="closed weeks"):
        pipeline.weekly_office_program_performance_flow(window_start=start, window_end=end)


def test_api_from_empty_database_to_kpis(db, auth_client):
    empty = auth_client.get("/reporting/weekly-office-program-performance")
    assert (empty.status_code, empty.json()) == (200, {"week_start": None, "entries": []})
    assert auth_client.get("/reporting/pipeline-runs/latest").status_code == 404

    seed(db)
    accepted = auth_client.post("/reporting/pipeline-runs", json={"week_start": WEEK.isoformat()})
    assert accepted.status_code == 202
    latest = auth_client.get("/reporting/pipeline-runs/latest").json()  # TestClient waits for background tasks
    assert (latest["run_id"], latest["status"], latest["records_loaded"]) == (accepted.json()["run_id"], "completed", 2)
    entries = auth_client.get("/reporting/weekly-office-program-performance").json()["entries"]
    assert [(e["office"], e["total_material_cost"]) for e in entries] == [("valencia", 1240.5), ("miami", 1105.0)]


def test_each_subflow_runs_on_its_own(db):
    seed(db)
    store.ensure_reporting_schema()
    raw_events = subflows.extract_office_program_events_flow([WEEK])
    assert len(raw_events) == 7
    result = subflows.transform_office_program_kpis_flow(raw_events)
    assert result.rejected_by_reason == {"null_programme_id": 1, "non_numeric_cost": 1}
    assert subflows.load_weekly_office_program_performance_flow(result.weekly) == 2
    assert [row["office"] for row in query(db, KPIS)] == ["miami", "valencia"]
    assert query(db, "select count(*) as n from reporting.pipeline_runs") == [{"n": 0}]


def test_a_large_week_goes_through_the_subflows(db):
    """The events travel between subflows as parameters: Prefect must not choke on their size."""
    with db.begin() as connection:
        connection.execute(text(
            "insert into telemetry_events (event_id, timestamp, event_type, service, user_id, session_id, tags) "
            "select 'big-' || n, :when, 'outbound_order_created', 'backend', 'u', 's', "
            "jsonb_build_object('office', 'valencia', 'programme_id', 'p' || (n % 300), 'currency', 'EUR') from generate_series(1, 20000) n"
        ), {"when": START})
    assert run()["records_loaded"] == 300
    assert query(db, "select sum(kits_delivered_count) as n from reporting.weekly_office_program_performance") == [{"n": 20000}]
