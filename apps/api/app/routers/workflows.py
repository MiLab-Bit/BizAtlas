from __future__ import annotations

from bizatlas.auth.rbac import Action, Principal
from bizatlas.contracts.models import Envelope
from bizatlas.data import repo
from fastapi import APIRouter, Depends, HTTPException

from apps.api.app import engine
from apps.api.app.schemas import (
    AdvanceWorkflowRequest,
    ReviewRequest,
    StartWorkflowRequest,
)
from apps.api.auth_deps import guard, guard_review

router = APIRouter()

# 执行引擎（进程内 / Temporal）由 apps.api.app.engine 统一决定；
# 本文件只负责鉴权、请求形状与 Envelope，不再各写一遍 if 开关。


def _http_error(exc: engine.EngineError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.post("/v1/workflows/due-diligence")
async def start_workflow(
    req: StartWorkflowRequest, principal: Principal = Depends(guard(Action.DATA_WRITE))
) -> Envelope[dict]:
    try:
        data, engine_name = await engine.dd_start(req.model_dump())
    except engine.EngineError as exc:
        raise _http_error(exc) from exc
    return Envelope(ok=True, data=data, meta={"engine": engine_name})


@router.get("/v1/workflows")
def workflows(principal: Principal = Depends(guard(Action.ANALYZE))) -> Envelope[list[dict]]:
    return Envelope(ok=True, data=repo.list_workflows())


@router.get("/v1/workflows/{workflow_id}")
async def workflow_detail(
    workflow_id: str, principal: Principal = Depends(guard(Action.ANALYZE))
) -> Envelope[dict]:
    try:
        data, engine_name = await engine.dd_get(workflow_id)
    except engine.EngineError as exc:
        raise _http_error(exc) from exc
    return Envelope(ok=True, data=data, meta={"engine": engine_name})


@router.post("/v1/workflows/{workflow_id}/advance")
async def workflow_advance(
    workflow_id: str,
    req: AdvanceWorkflowRequest,
    principal: Principal = Depends(guard(Action.DATA_WRITE)),
) -> Envelope[dict]:
    """推进尽调状态机：提交环节单人即可放行（不设双人门禁），但记录 actor。"""
    try:
        data, engine_name = await engine.dd_advance(
            workflow_id,
            action=req.action,
            confirm=req.confirm,
            manual_flags=req.manual_flags,
            actor=principal.user_id,
        )
    except engine.EngineError as exc:
        raise _http_error(exc) from exc
    return Envelope(
        ok=True,
        data=data,
        meta={
            "action": req.action,
            "human_gate": req.action == "submit",
            "actor": principal.user_id,
            "engine": engine_name,
        },
    )


@router.post("/v1/workflows/{workflow_id}/review")
async def workflow_review(
    workflow_id: str,
    req: ReviewRequest,
    principal: Principal = Depends(guard_review()),
) -> Envelope[dict]:
    """人工复核状态机（阶段 0 内核）接入 RBAC：仅 reviewer/admin 可操作。"""
    try:
        data, engine_name = await engine.dd_review(
            workflow_id,
            decision=req.decision,
            comment=req.comment,
            reviewer=principal.user_id,
        )
    except engine.EngineError as exc:
        raise _http_error(exc) from exc
    return Envelope(
        ok=True,
        data=data,
        meta={
            "reviewer": principal.user_id,
            "decision": req.decision,
            "engine": engine_name,
        },
    )
