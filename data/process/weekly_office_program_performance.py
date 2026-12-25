"""Pure transformations of the weekly office/programme performance pipeline (no I/O, no Prefect).

raw events -> normalize_events -> split_valid_rejected -> aggregate_weekly (dedupe, week, group)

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
COUNT_COLUMNS = {
    "kits_delivered_count": OUTBOUND,
    "shortage_events_count": SHORTAGE,
    "cost_variance_events_count": COST_VARIANCE,
}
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


def aggregate_weekly(valid_events: pd.DataFrame) -> pd.DataFrame:
    """One row per office x programme_id x week_start with the four KPIs.

    `office` is part of the key and fixes the currency, so EUR and USD are never added together.
    """
    if valid_events.empty:
        return pd.DataFrame(columns=WEEKLY_COLUMNS)
    df = assign_week_start(dedupe_by_event_id(valid_events))
    is_inbound = df["event_type"] == INBOUND
    df["total_material_cost"] = df["total_cost"].where(is_inbound, ZERO)
    for column, event_type in COUNT_COLUMNS.items():
        df[column] = (df["event_type"] == event_type).astype(int)
    weekly = df.groupby(KEY_COLUMNS, as_index=False, sort=True)[["total_material_cost", *COUNT_COLUMNS]].sum()
    weekly["currency"] = weekly["office"].map(OFFICE_CURRENCY)
    return weekly[WEEKLY_COLUMNS]


def totals_by_currency(weekly: pd.DataFrame) -> dict[str, str]:
    """Control sum per currency, as text to keep it exact in JSON."""
    if weekly.empty:
        return {}
    return {currency: str(total) for currency, total in weekly.groupby("currency")["total_material_cost"].sum().items()}


def offices_without_activity(valid_events: pd.DataFrame, week_start: date) -> list[str]:
    """Offices with no valid business event that week: reported explicitly instead of just being absent."""
    if valid_events.empty:
        return sorted(OFFICE_CURRENCY)
    df = assign_week_start(valid_events)
    active = set(df.loc[df["week_start"] == week_start, "office"])
    return sorted(set(OFFICE_CURRENCY) - active)
