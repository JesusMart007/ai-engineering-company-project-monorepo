"""/reporting: business KPIs and pipeline runs. Every route needs a token, like GET /telemetry/report.

No pipeline logic here: everything is imported from data/pipelines.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from data.pipelines.weekly_office_program_performance import serving
from dependencies import get_current_user
from reporting.schemas import ActiveRunConflict, PipelineRun, PipelineRunAccepted, PipelineRunRequest, WeeklyPerformance

router = APIRouter(prefix="/reporting", tags=["reporting"], dependencies=[Depends(get_current_user)])


@router.get("/weekly-office-program-performance", response_model=WeeklyPerformance)
def weekly_office_program_performance(week_start: date | None = None) -> dict[str, Any]:
    """KPIs per office and programme of one week (its Monday; default: the latest computed). EUR and USD are separate rows."""
    return serving.get_weekly_office_program_performance(week_start)


@router.get("/pipeline-runs/latest", response_model=PipelineRun)
def latest_pipeline_run(flow_name: str = serving.FLOW_NAME) -> dict[str, Any]:
    """Status and metadata of the latest run. 404 if the pipeline has never run."""
    run = serving.get_latest_pipeline_run(flow_name)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No pipeline runs found")
    return run


@router.post(
    "/pipeline-runs",
    response_model=PipelineRunAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    responses={status.HTTP_409_CONFLICT: {"model": ActiveRunConflict}},
)
def trigger_pipeline_run(background: BackgroundTasks, body: PipelineRunRequest | None = None) -> Any:
    """Start a manual run and return at once; follow it with GET /reporting/pipeline-runs/latest."""
    request = body or PipelineRunRequest()
    try:
        run = serving.trigger_pipeline_run(request.week_start, request.trigger_type)
    except serving.ActiveRunError as error:
        conflict = ActiveRunConflict(detail="A run is already active for this window", active_run_id=error.active_run_id)
        return JSONResponse(jsonable_encoder(conflict), status.HTTP_409_CONFLICT)
    background.add_task(
        serving.execute_pipeline_run, run["run_id"], run["window_start"], run["window_end"], request.trigger_type
    )
    return run
