"""Telemetry intake: validates each event on its own and stores the valid ones in one bulk insert.

Same path, envelope and status codes as the stub it replaces. Invalid events are counted in `rejected`
and never cancel their batch: the envelope is parsed loosely (`events` is a list of raw dicts) and each
item goes through `TelemetryEvent.model_validate`. Only a body that is not `{"events": [...]}` is a 422.

No authentication on purpose: events such as `login_failed` happen before there is a token,
and `navigator.sendBeacon` cannot send an Authorization header.
"""

from __future__ import annotations

import logging
from collections import Counter

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from dependencies import get_current_user
from telemetry.report import get_report
from telemetry_schemas import TelemetryBatch, TelemetryReceipt
from telemetry_service import store_batch

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/telemetry", tags=["telemetry"])


@router.post("/events", response_model=TelemetryReceipt)
async def receive_events(request: Request) -> TelemetryReceipt:
    # The body is parsed here, whatever its Content-Type: the browser sends it as text/plain because a
    # JSON content type makes sendBeacon trigger a CORS preflight, which Chrome drops while the page unloads.
    try:
        batch = TelemetryBatch.model_validate_json(await request.body())
    except ValidationError as error:
        raise RequestValidationError(error.errors(include_url=False, include_context=False, include_input=False)) from error
    # The database work is blocking: keep it off the event loop.
    result = await run_in_threadpool(store_batch, batch.events)
    # Counts only: never properties. `received - stored - rejected` = duplicates of an already stored eventId.
    types = Counter(e.get("event_type") for e in batch.events if isinstance(e, dict) and isinstance(e.get("event_type"), str))
    logger.info(
        "telemetry batch: received=%d stored=%d rejected=%d %s", result.received, result.stored, result.rejected, dict(types)
    )
    return TelemetryReceipt(received=result.received, stored=result.stored, rejected=result.rejected)


def _as_utc(value: datetime | None) -> datetime | None:
    """A date without offset is read as UTC; any other offset is converted to UTC."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@router.get("/report", dependencies=[Depends(get_current_user)])
def telemetry_report(start_date: datetime | None = None, end_date: datetime | None = None) -> dict[str, Any]:
    """Technical report of the stored events: volume, errors, latency and login failures.

    `start_date` / `end_date` (ISO 8601, optional) default to the last 7 days, UTC; the window is
    [start_date, end_date). The result is cached in memory for 60 seconds per start/end pair.
    Needs a token, unlike the intake: it exposes operational data to staff only.
    """
    start, end = _as_utc(start_date), _as_utc(end_date)
    if start and end and start >= end:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "start_date must be earlier than end_date")
    return get_report(start, end)
