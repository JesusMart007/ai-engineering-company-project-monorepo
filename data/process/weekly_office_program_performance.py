"""Pure transformations of the weekly office/programme performance pipeline (no I/O, no Prefect).

raw events -> normalize_events -> split_valid_rejected -> prepare_events -> one function per KPI -> combine_kpis

Money is `Decimal` from end to end, so a sum of cents is exact and can be compared with Postgres `numeric`.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

import pandas as pd

OFFICE_CURRENCY = {"valencia": "EUR", "miami": "USD"}

INBOUND = "inbound_order_created"
OUTBOUND = "outbound_order_created"
SHORTAGE = "stock_threshold_triggered"
COST_VARIANCE = "kit_cost_variance_detected"
BUSINESS_EVENT_TYPES = (INBOUND, OUTBOUND, SHORTAGE, COST_VARIANCE)

KEY_COLUMNS = ["office", "programme_id", "week_start"]
COUNT_COLUMNS = ["kits_delivered_count", "shortage_events_count", "cost_variance_events_count"]
WEEKLY_COLUMNS = [*KEY_COLUMNS, "total_material_cost", *COUNT_COLUMNS, "currency"]

ZERO = Decimal(0)


def _to_decimal(value: Any) -> Decimal | None:
    """A finite Decimal, or None for missing and non-numeric values."""
    if value is None or pd.isna(value):
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _clean_text(value: Any) -> str | None:
    if value is None or pd.isna(value):
        return None
    return str(value).strip() or None


def normalize_events(events: pd.DataFrame) -> pd.DataFrame:
    """Types and spelling only: UTC timestamps, trimmed text, Decimal amounts. Drops nothing."""
    df = events.copy()
    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True, format="ISO8601")
    for column, change_case in (("office", str.lower), ("programme_id", str), ("currency", str.upper)):
        values = [_clean_text(value) for value in df[column]]
        df[column] = pd.Series([v if v is None else change_case(v) for v in values], index=df.index, dtype=object)
    for column in ("quantity", "unit_cost", "total_cost"):
        df[column] = pd.Series([_to_decimal(value) for value in df[column]], index=df.index, dtype=object)

    # An order without total_cost can still be costed from its own unit_cost x quantity.
    costs = [
        total if total is not None else (unit * quantity if unit is not None and quantity is not None else None)
        for total, unit, quantity in zip(df["total_cost"], df["unit_cost"], df["quantity"], strict=True)
    ]
    df["total_cost"] = pd.Series(costs, index=df.index, dtype=object)
    return df


def split_valid_rejected(events: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(valid, rejected) normalized events; `rejected` carries the first `reason` each event failed."""
    reason = pd.Series(None, index=events.index, dtype=object)

    def reject(mask: pd.Series, name: str) -> None:
        reason[mask & reason.isna()] = name

    reject(~events["office"].isin(list(OFFICE_CURRENCY)), "unknown_office")
    reject(events["programme_id"].isna(), "null_programme_id")
    reject(events["currency"] != events["office"].map(OFFICE_CURRENCY), "currency_mismatch")
    # Only inbound orders carry the cost KPI: the other events are counted, never summed.
    reject((events["event_type"] == INBOUND) & events["total_cost"].isna(), "non_numeric_cost")

    valid = events[reason.isna()]
    rejected = events[reason.notna()].assign(reason=reason[reason.notna()])
    return valid.reset_index(drop=True), rejected.reset_index(drop=True)


def dedupe_by_event_id(events: pd.DataFrame) -> pd.DataFrame:
    """`event_id` is already unique in telemetry_events; this is the second line of defence."""
    return events.drop_duplicates("event_id", keep="first")


def assign_week_start(events: pd.DataFrame) -> pd.DataFrame:
    """The Monday (UTC) of the week in which the event happened."""
    timestamp = events["timestamp"]
    monday = timestamp.dt.normalize() - pd.to_timedelta(timestamp.dt.day_of_week, unit="D")
    return events.assign(week_start=monday.dt.date)


def prepare_events(valid_events: pd.DataFrame) -> pd.DataFrame:
    """Valid events ready to be grouped: one row per event, with its week."""
    return assign_week_start(dedupe_by_event_id(valid_events))


# --- One function per KPI of the BRIEFING. Input: prepared events. Output: KEY_COLUMNS + the KPI. ---


def total_material_cost(events: pd.DataFrame) -> pd.DataFrame:
    """Costo de material por oficina/programa: sum of the cost of the week's inbound orders, in local currency."""
    inbound = events[events["event_type"] == INBOUND]
    return inbound.groupby(KEY_COLUMNS, as_index=False)["total_cost"].sum().rename(columns={"total_cost": "total_material_cost"})


def _count_events(events: pd.DataFrame, event_type: str, kpi: str) -> pd.DataFrame:
    return events[events["event_type"] == event_type].groupby(KEY_COLUMNS, as_index=False).size().rename(columns={"size": kpi})


def kits_delivered_count(events: pd.DataFrame) -> pd.DataFrame:
    """Kits entregados: number of outbound orders of the week (orders, not units)."""
    return _count_events(events, OUTBOUND, "kits_delivered_count")


def shortage_events_count(events: pd.DataFrame) -> pd.DataFrame:
    """Frecuencia de escasez: times the stock fell below the configured minimum."""
    return _count_events(events, SHORTAGE, "shortage_events_count")


def cost_variance_events_count(events: pd.DataFrame) -> pd.DataFrame:
    """Frecuencia de variación de costo: times a supplier's cost rose abnormally."""
    return _count_events(events, COST_VARIANCE, "cost_variance_events_count")


def combine_kpis(*kpis: pd.DataFrame) -> pd.DataFrame:
    """One row per office x programme_id x week_start. A KPI without events that week is 0, not a missing row.

    `office` is part of the key and fixes the currency, so EUR and USD are never added together.
    """
    values: dict[tuple, dict[str, Any]] = {}
    for kpi in kpis:
        for row in kpi.to_dict(orient="records"):
            key = tuple(row.pop(column) for column in KEY_COLUMNS)
            values.setdefault(key, {"total_material_cost": ZERO, **dict.fromkeys(COUNT_COLUMNS, 0)}).update(row)
    rows = [
        {**dict(zip(KEY_COLUMNS, key, strict=True)), **values[key], "currency": OFFICE_CURRENCY[key[0]]} for key in sorted(values)
    ]
    return pd.DataFrame(rows, columns=WEEKLY_COLUMNS)


def totals_by_currency(weekly: pd.DataFrame) -> dict[str, str]:
    """Control sum per currency, as text to keep it exact in JSON."""
    if weekly.empty:
        return {}
    return {currency: str(total) for currency, total in weekly.groupby("currency")["total_material_cost"].sum().items()}


def offices_without_activity(events: pd.DataFrame, week_start: date | None) -> list[str]:
    """Offices with no valid business event that week: reported explicitly instead of just being absent."""
    active = set(events.loc[events["week_start"] == week_start, "office"]) if len(events) else set()
    return sorted(set(OFFICE_CURRENCY) - active)
