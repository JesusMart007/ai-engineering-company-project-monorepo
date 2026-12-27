"""The /reporting contract, without a database. The KPI calculations are tested in tests/pipelines/ at the repository root."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from data.pipelines.weekly_office_program_performance import serving, store

MONDAY = date(2026, 7, 13)
RUN_ID = uuid.uuid4()


def test_last_closed_week():
    assert store.last_closed_week(datetime(2026, 7, 20, 5, tzinfo=UTC)) == MONDAY
    assert store.last_closed_week(datetime(2026, 7, 19, 23, tzinfo=UTC)) == date(2026, 7, 6)


def test_safe_error_hides_credentials_and_extra_lines():
    assert store.safe_error(ValueError("cannot reach postgresql://user:secret@host/db\nparameters: x")) == (
        "ValueError: cannot reach postgresql://***@host/db"
    )


# --- /reporting -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "/reporting/weekly-office-program-performance"), ("GET", "/reporting/pipeline-runs/latest"), ("POST", "/reporting/pipeline-runs")],
)
def test_reporting_needs_a_token(anon_client, method, path):
    assert anon_client.request(method, path).status_code == 401


def test_kpi_contract(auth_client, monkeypatch):
    row = {"office": "valencia", "programme_id": "b2b-sales", "week_start": MONDAY, "total_material_cost": Decimal("1240.50"),
           "kits_delivered_count": 18, "shortage_events_count": 1, "cost_variance_events_count": 0, "currency": "EUR"}
    asked = []
    monkeypatch.setattr(store, "latest_week", lambda: MONDAY)
    monkeypatch.setattr(store, "read_weekly", lambda weeks: asked.append(weeks) or [row])
    response = auth_client.get("/reporting/weekly-office-program-performance")
    assert response.status_code == 200
    assert response.json() == {
        "week_start": "2026-07-13",
        "entries": [{"office": "valencia", "programme_id": "b2b-sales", "total_material_cost": 1240.5, "kits_delivered_count": 18,
                     "shortage_events_count": 1, "cost_variance_events_count": 0, "currency": "EUR"}],
    }
    auth_client.get("/reporting/weekly-office-program-performance", params={"week_start": "2026-07-06"})
    assert asked == [[MONDAY], [date(2026, 7, 6)]]


def test_latest_run_and_404_when_none(auth_client, monkeypatch):
    start, end = store.week_bounds(MONDAY)
    run = {"run_id": RUN_ID, "flow_name": store.FLOW_NAME, "trigger_type": "scheduled", "status": "completed", "window_start": start,
           "window_end": end, "started_at": end, "finished_at": end + timedelta(seconds=39), "records_extracted": 3120,
           "records_rejected": 4, "records_loaded": 24, "last_completed_phase": "verified", "error_message": None, "invalidates_run_id": None}
    monkeypatch.setattr(store, "latest_run", lambda flow_name: run if flow_name == store.FLOW_NAME else None)
    body = auth_client.get("/reporting/pipeline-runs/latest").json()
    assert (body["status"], body["records_extracted"], body["finished_at"]) == ("completed", 3120, "2026-07-20T00:00:39Z")
    assert auth_client.get("/reporting/pipeline-runs/latest", params={"flow_name": "other"}).status_code == 404


def test_trigger_registers_the_run_and_executes_it_in_the_background(auth_client, monkeypatch):
    executed = []
    monkeypatch.setattr(store, "create_pending_run", lambda *window: RUN_ID)
    monkeypatch.setattr(serving, "execute_pipeline_run", lambda *arguments: executed.append(arguments))
    response = auth_client.post("/reporting/pipeline-runs", json={"trigger_type": "manual", "week_start": "2026-07-13"})
    assert response.status_code == 202
    assert response.json() == {"run_id": str(RUN_ID), "status": "pending",
                               "window_start": "2026-07-13T00:00:00Z", "window_end": "2026-07-20T00:00:00Z"}
    assert executed == [(RUN_ID, *store.week_bounds(MONDAY), "manual")]
    assert auth_client.post("/reporting/pipeline-runs").status_code == 202  # the body is optional


def test_trigger_answers_409_while_a_run_is_active(auth_client, monkeypatch):
    def locked(*_):
        raise store.ActiveRunError(RUN_ID)

    monkeypatch.setattr(store, "create_pending_run", locked)
    response = auth_client.post("/reporting/pipeline-runs", json={})
    assert response.status_code == 409
    assert response.json() == {"detail": "A run is already active for this window", "active_run_id": str(RUN_ID)}


@pytest.mark.parametrize("body", [{"week_start": "2026-07-14"}, {"week_start": "2999-01-07"}, {"trigger_type": "scheduled"}])
def test_trigger_rejects_invalid_requests(auth_client, body):
    assert auth_client.post("/reporting/pipeline-runs", json=body).status_code == 422
