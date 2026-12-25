"""Request and response contracts of /reporting."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel

from data.pipelines.weekly_office_program_performance.store import last_closed_week


def _closed_week(value: date) -> date:
    if value.weekday() != 0:
        raise ValueError("week_start must be a Monday")
    if value > last_closed_week():
        raise ValueError("week_start must be a week that has already ended")
    return value


ClosedWeek = Annotated[date, AfterValidator(_closed_week)]


class WeeklyPerformanceEntry(BaseModel):
    office: str
    programme_id: str
    total_material_cost: float
    kits_delivered_count: int
    shortage_events_count: int
    cost_variance_events_count: int
    currency: str


class WeeklyPerformance(BaseModel):
    week_start: date | None
    entries: list[WeeklyPerformanceEntry]


class PipelineRun(BaseModel):
    run_id: UUID
    flow_name: str
    trigger_type: Literal["scheduled", "manual", "backfill"]
    status: Literal["pending", "running", "completed", "failed"]
    window_start: datetime
    window_end: datetime
    started_at: datetime
    finished_at: datetime | None
    records_extracted: int
    records_rejected: int
    records_loaded: int
    last_completed_phase: str | None
    error_message: str | None
    invalidates_run_id: UUID | None


class PipelineRunRequest(BaseModel):
    trigger_type: Literal["manual"] = "manual"
    week_start: ClosedWeek | None = None


class PipelineRunAccepted(BaseModel):
    run_id: UUID
    status: Literal["pending"]
    window_start: datetime
    window_end: datetime


class ActiveRunConflict(BaseModel):
    detail: str
    active_run_id: UUID | None
