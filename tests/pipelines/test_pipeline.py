"""Unit tests of the tasks that compute the KPIs of the Weekly Office/Programme Performance report.

In memory only: no database, no API and no Prefect server (`task.fn` is the plain function behind a task).
From the repository root:

    uv run --project services/api python -m pytest tests/pipelines/test_pipeline.py
"""

from __future__ import annotations

import inspect
import uuid
from datetime import date
from decimal import Decimal

import pandas as pd
import pytest

from data.pipelines import pipeline
from data.pipelines.weekly_office_program_performance import subflows, tasks

MONDAY = date(2026, 7, 13)
CURRENCY = {"valencia": "EUR", "miami": "USD"}


def telemetry_event(event_type: str, office="valencia", programme_id="b2b-sales", when="2026-07-14T10:15:30.123Z", **tags) -> dict:
    """An event as extract_telemetry_events returns it: amounts arrive as text."""
    return {
        "id": 1, "event_id": str(uuid.uuid4()), "timestamp": when, "event_type": event_type, "office": office,
        "programme_id": programme_id, "currency": CURRENCY.get(office), "quantity": None, "unit_cost": None, "total_cost": None, **tags,
    }


def validate(*events: dict) -> tuple[pd.DataFrame, dict[str, int]]:
    return tasks.validate_telemetry_events.fn(pd.DataFrame(events))


def prepared(*events: dict) -> pd.DataFrame:
    valid, rejected = validate(*events)
    assert rejected == {}
    return tasks.prepare_office_program_events.fn(valid)


def by_office(kpi: pd.DataFrame, column: str) -> dict[str, object]:
    return dict(zip(kpi["office"], kpi[column], strict=True))


# --- One KPI each, with the expected value worked out by hand -------------------------------------


def test_total_material_cost_is_the_sum_of_inbound_orders_per_office_and_programme():
    """BRIEFING: «suma de los costos de inbound_order_created de la semana, en la moneda local de la oficina».

    By hand: Valencia 1240.50 + 0.10 + 0.20 = 1240.80 EUR. Miami 24.81 x 50 = 1240.50 USD (no total_cost, so unit x quantity).
    """
    kpi = tasks.calculate_total_material_cost.fn(prepared(
        telemetry_event("inbound_order_created", total_cost="1240.50"),
        telemetry_event("inbound_order_created", total_cost="0.10"),
        telemetry_event("inbound_order_created", total_cost="0.20"),
        telemetry_event("inbound_order_created", office="miami", unit_cost="24.81", quantity="50"),
        telemetry_event("outbound_order_created", total_cost="999"),  # a delivery is not a purchase
    ))
    assert by_office(kpi, "total_material_cost") == {"valencia": Decimal("1240.80"), "miami": Decimal("1240.50")}


def test_kits_delivered_count_counts_outbound_orders_not_units():
    """BRIEFING: «conteo de outbound_order_created de la semana»."""
    kpi = tasks.calculate_kits_delivered_count.fn(prepared(
        telemetry_event("outbound_order_created", quantity="30"),
        telemetry_event("outbound_order_created", quantity="1"),
        telemetry_event("outbound_order_created", office="miami"),
        telemetry_event("inbound_order_created", total_cost="5"),
    ))
    assert by_office(kpi, "kits_delivered_count") == {"valencia": 2, "miami": 1}


def test_shortage_events_count_counts_stock_threshold_triggered():
    """BRIEFING: «conteo de stock_threshold_triggered de la semana»."""
    kpi = tasks.calculate_shortage_events_count.fn(prepared(
        telemetry_event("stock_threshold_triggered"), telemetry_event("stock_threshold_triggered"),
        telemetry_event("kit_cost_variance_detected"),
    ))
    assert by_office(kpi, "shortage_events_count") == {"valencia": 2}


def test_cost_variance_events_count_counts_kit_cost_variance_detected():
    """BRIEFING: «conteo de kit_cost_variance_detected de la semana»."""
    kpi = tasks.calculate_cost_variance_events_count.fn(prepared(
        telemetry_event("kit_cost_variance_detected", office="miami"), telemetry_event("stock_threshold_triggered", office="miami"),
    ))
    assert by_office(kpi, "cost_variance_events_count") == {"miami": 1}


# --- Weekly rows ----------------------------------------------------------------------------------


def weekly(*events: dict) -> list[dict]:
    events_ = prepared(*events)
    return tasks.transform_weekly_performance.fn(
        tasks.calculate_total_material_cost.fn(events_), tasks.calculate_kits_delivered_count.fn(events_),
        tasks.calculate_shortage_events_count.fn(events_), tasks.calculate_cost_variance_events_count.fn(events_),
    ).to_dict(orient="records")


def test_weekly_rows_keep_eur_and_usd_apart_and_fill_missing_kpis_with_zero():
    assert weekly(
        telemetry_event("inbound_order_created", total_cost="100"),
        telemetry_event("inbound_order_created", office="miami", total_cost="100"),
        telemetry_event("stock_threshold_triggered", programme_id="leadership"),
    ) == [
        {"office": "miami", "programme_id": "b2b-sales", "week_start": MONDAY, "total_material_cost": Decimal(100), "kits_delivered_count": 0,
         "shortage_events_count": 0, "cost_variance_events_count": 0, "currency": "USD"},
        {"office": "valencia", "programme_id": "b2b-sales", "week_start": MONDAY, "total_material_cost": Decimal(100), "kits_delivered_count": 0,
         "shortage_events_count": 0, "cost_variance_events_count": 0, "currency": "EUR"},
        {"office": "valencia", "programme_id": "leadership", "week_start": MONDAY, "total_material_cost": Decimal(0), "kits_delivered_count": 0,
         "shortage_events_count": 1, "cost_variance_events_count": 0, "currency": "EUR"},
    ]


def test_iso_week_starts_on_monday_utc_and_repeated_events_count_once():
    rows = weekly(
        telemetry_event("outbound_order_created", event_id="same"),
        telemetry_event("outbound_order_created", event_id="same"),
        telemetry_event("outbound_order_created", when="2026-07-19T23:59:59.999Z"),
        telemetry_event("outbound_order_created", when="2026-07-20T00:00:00Z"),
        telemetry_event("outbound_order_created", when="2026-07-20T01:00:00+02:00"),  # still Sunday in UTC
    )
    assert {row["week_start"]: row["kits_delivered_count"] for row in rows} == {MONDAY: 3, date(2026, 7, 20): 1}


def test_a_week_without_events_gives_no_rows():
    no_events = pd.DataFrame([telemetry_event("outbound_order_created")]).iloc[:0]
    valid, rejected = tasks.validate_telemetry_events.fn(no_events)
    events = tasks.prepare_office_program_events.fn(valid)
    result = tasks.transform_weekly_performance.fn(
        tasks.calculate_total_material_cost.fn(events), tasks.calculate_kits_delivered_count.fn(events)
    )
    assert rejected == {} and result.empty


# --- Invalid input --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("broken", "reason"),
    [
        (telemetry_event("outbound_order_created", programme_id=None), "null_programme_id"),
        (telemetry_event("outbound_order_created", programme_id="  "), "null_programme_id"),
        (telemetry_event("outbound_order_created", office="madrid", currency="EUR"), "unknown_office"),
        (telemetry_event("outbound_order_created", office=None), "unknown_office"),
        (telemetry_event("outbound_order_created", currency="USD"), "currency_mismatch"),
        (telemetry_event("inbound_order_created", total_cost="abc"), "non_numeric_cost"),
        (telemetry_event("inbound_order_created", total_cost="NaN"), "non_numeric_cost"),
        (telemetry_event("inbound_order_created"), "non_numeric_cost"),
    ],
)
def test_malformed_events_are_rejected_with_a_reason_and_do_not_stop_the_rest(broken, reason):
    valid, rejected = validate(broken, telemetry_event("inbound_order_created", total_cost="10"))
    assert rejected == {reason: 1}
    kpi = tasks.calculate_total_material_cost.fn(tasks.prepare_office_program_events.fn(valid))
    assert kpi["total_material_cost"].tolist() == [Decimal(10)]


# --- Topology -------------------------------------------------------------------------------------


def test_main_flow_coordinates_one_subflow_per_stage():
    source = inspect.getsource(pipeline.weekly_office_program_performance_flow.fn)
    stages = [
        subflows.extract_office_program_events_flow, subflows.transform_office_program_kpis_flow,
        subflows.load_weekly_office_program_performance_flow, subflows.export_weekly_office_program_performance_flow,
    ]
    positions = [source.index(f"{stage.fn.__name__}(") for stage in stages]
    assert positions == sorted(positions)
