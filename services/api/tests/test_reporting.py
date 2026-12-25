"""Business pipeline without a database: pure transformations (data/process) and the /reporting contract."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from data.pipelines.weekly_office_program_performance import serving, store
from data.process import weekly_office_program_performance as process

MONDAY = date(2026, 7, 13)
RUN_ID = uuid.uuid4()


def event(event_type: str, office="valencia", programme_id="b2b-sales", when="2026-07-14T10:00:00Z", event_id=None, **tags) -> dict:
    currency = tags.pop("currency", {"valencia": "EUR", "miami": "USD"}.get(office))
    row = {"id": 1, "event_id": event_id or str(uuid.uuid4()), "timestamp": when, "event_type": event_type, "office": office,
           "programme_id": programme_id, "currency": currency, "quantity": None, "unit_cost": None, "total_cost": None}
    return {**row, **tags}


def validate(*events: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    return process.split_valid_rejected(process.normalize_events(pd.DataFrame(events)))


def test_kpis_per_office_programme_and_week():
    valid, rejected = validate(
        event(process.INBOUND, total_cost="0.10"),
        event(process.INBOUND, total_cost="0.20"),
        event(process.INBOUND, office="miami", total_cost="99.99"),
        event(process.OUTBOUND, quantity="30"),
        event(process.OUTBOUND, quantity="1"),
        event(process.SHORTAGE),
        event(process.COST_VARIANCE, office="miami"),
    )
    assert rejected.empty
    rows = {row["office"]: row for row in process.aggregate_weekly(valid).to_dict(orient="records")}
    assert rows["valencia"] == {
        "office": "valencia", "programme_id": "b2b-sales", "week_start": MONDAY, "total_material_cost": Decimal("0.30"),
        "kits_delivered_count": 2, "shortage_events_count": 1, "cost_variance_events_count": 0, "currency": "EUR",
    }  # orders are counted, not units; cents add up exactly
    assert (rows["miami"]["total_material_cost"], rows["miami"]["currency"]) == (Decimal("99.99"), "USD")
    assert process.totals_by_currency(process.aggregate_weekly(valid)) == {"EUR": "0.30", "USD": "99.99"}


def test_events_are_rejected_with_their_reason():
    valid, rejected = validate(
        event(process.OUTBOUND, programme_id=None),
        event(process.OUTBOUND, programme_id="  "),
        event(process.OUTBOUND, office="madrid", currency="EUR"),
        event(process.OUTBOUND, currency="USD"),
        event(process.INBOUND, total_cost="abc"),
        event(process.INBOUND, total_cost="NaN"),
        event(process.INBOUND),
        event(process.OUTBOUND, total_cost="abc"),  # its cost is never used
    )
    assert rejected["reason"].value_counts().to_dict() == {
        "null_programme_id": 2, "unknown_office": 1, "currency_mismatch": 1, "non_numeric_cost": 3
    }
    assert len(valid) == 1


def test_missing_total_cost_falls_back_to_unit_cost_times_quantity():
    valid, _ = validate(event(process.INBOUND, unit_cost="24.81", quantity="50"))
    assert process.aggregate_weekly(valid)["total_material_cost"].tolist() == [Decimal("1240.50")]


def test_duplicates_and_week_boundaries():
    valid, _ = validate(
        event(process.OUTBOUND, event_id="same"),
        event(process.OUTBOUND, event_id="same"),
        event(process.OUTBOUND, when="2026-07-19T23:59:59.999Z"),
        event(process.OUTBOUND, when="2026-07-20T00:00:00Z"),
        event(process.OUTBOUND, when="2026-07-20T01:00:00+02:00"),  # still Sunday in UTC
    )
    weekly = process.aggregate_weekly(valid)
    assert dict(zip(weekly["week_start"], weekly["kits_delivered_count"], strict=True)) == {MONDAY: 3, date(2026, 7, 20): 1}


def test_no_events_gives_no_rows():
    valid, rejected = process.split_valid_rejected(process.normalize_events(pd.DataFrame([event(process.OUTBOUND)]).iloc[:0]))
    assert rejected.empty and process.aggregate_weekly(valid).empty
    assert process.offices_without_activity(valid, MONDAY) == ["miami", "valencia"]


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
