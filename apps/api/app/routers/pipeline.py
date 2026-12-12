from __future__ import annotations

from typing import Literal

from bizatlas.auth.rbac import Action, Principal
from bizatlas.contracts.models import Envelope
from bizatlas.pipeline.errors import PipelineError, SourceDisabled, UnknownSource
from bizatlas.pipeline.service import PipelineService
from bizatlas.tenancy.context import current_org_id
from fastapi import APIRouter, Depends, HTTPException, Query

from apps.api.app.schemas import PipelineSyncRequest
from apps.api.auth_deps import guard

router = APIRouter()


def _service() -> PipelineService:
    return PipelineService()


def _call(func):
    try:
        return func()
    except UnknownSource as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SourceDisabled as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PipelineError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/v1/pipeline/sync")
def sync_pipeline(
    req: PipelineSyncRequest,
    principal: Principal = Depends(guard(Action.DATA_WRITE)),
) -> Envelope[dict]:
    data = _call(lambda: _service().sync(org_id=current_org_id(), **req.model_dump()))
    return Envelope(ok=data["summary"]["ok"], data=data)


@router.get("/v1/pipeline/sources")
def pipeline_sources(
    principal: Principal = Depends(guard(Action.ANALYZE)),
) -> Envelope[list[dict]]:
    return Envelope(ok=True, data=_service().sources(current_org_id()))


@router.get("/v1/pipeline/runs")
def pipeline_runs(
    source_id: str | None = None,
    record_type: Literal["company", "financial", "operation", "relation"] | None = None,
    status: Literal["running", "succeeded", "failed", "failed_partial"] | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    principal: Principal = Depends(guard(Action.ANALYZE)),
) -> Envelope[list[dict]]:
    store = _service().store
    return Envelope(ok=True, data=store.list_runs(
        current_org_id(), source_id=source_id, record_type=record_type, status=status, limit=limit,
    ))


@router.get("/v1/pipeline/runs/{run_id}")
def pipeline_run_detail(
    run_id: str,
    principal: Principal = Depends(guard(Action.ANALYZE)),
) -> Envelope[dict]:
    data = _service().store.run_detail(run_id, current_org_id())
    if not data:
        raise HTTPException(status_code=404, detail="同步任务不存在")
    return Envelope(ok=True, data=data)


@router.get("/v1/pipeline/runs/{run_id}/verify")
def verify_pipeline_run(
    run_id: str,
    principal: Principal = Depends(guard(Action.ANALYZE)),
) -> Envelope[dict]:
    data = _service().store.verify_run(run_id, current_org_id())
    if not data:
        raise HTTPException(status_code=404, detail="同步任务不存在")
    return Envelope(ok=data["verified"], data=data)


@router.get("/v1/pipeline/quarantine")
def pipeline_quarantine(
    source_id: str | None = None,
    run_id: str | None = None,
    status: Literal["quarantined", "resolved"] = "quarantined",
    limit: int = Query(default=100, ge=1, le=200),
    principal: Principal = Depends(guard(Action.ANALYZE)),
) -> Envelope[list[dict]]:
    data = _service().store.list_quarantine(
        current_org_id(), source_id=source_id, run_id=run_id, status=status, limit=limit,
    )
    return Envelope(ok=True, data=data)


@router.post("/v1/pipeline/quarantine/{quarantine_id}/retry")
def retry_quarantine(
    quarantine_id: str,
    principal: Principal = Depends(guard(Action.DATA_WRITE)),
) -> Envelope[dict]:
    data = _call(lambda: _service().retry_quarantine(quarantine_id, current_org_id()))
    return Envelope(ok=data["quarantine"]["status"] == "resolved", data=data)


@router.get("/v1/pipeline/records")
def pipeline_records(
    source_id: str | None = None,
    record_type: Literal["company", "financial", "operation", "relation"] | None = None,
    company_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=200),
    principal: Principal = Depends(guard(Action.ANALYZE)),
) -> Envelope[list[dict]]:
    data = _service().store.list_records(
        current_org_id(), source_id=source_id, record_type=record_type,
        company_id=company_id, limit=limit,
    )
    return Envelope(ok=True, data=data)
