from __future__ import annotations

import asyncio
import json
import logging
import threading

from bizatlas.auth.rbac import Action, Principal
from bizatlas.config import get_settings
from bizatlas.contracts.models import AnalyzeRequest, Envelope
from bizatlas.data import repo
from bizatlas.ingest.upload import ingest_metrics_file
from bizatlas.observability import observe
from bizatlas.orchestrator.analyze import run_analyze
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse

from apps.api.app import engine
from apps.api.app.upload_guard import validate_upload
from apps.api.auth_deps import guard

logger = logging.getLogger("bizatlas.api.analyze")
router = APIRouter()

@router.post("/v1/analyze")
@observe("api.analyze")
def analyze(
    req: AnalyzeRequest, principal: Principal = Depends(guard(Action.ANALYZE))
) -> Envelope[dict]:
    try:
        result = run_analyze(req)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    degraded = result.get("metrics_count", 0) == 0
    return Envelope(
        ok=True,
        data=result,
        meta={
            "request_id": result.get("task_id"),
            "mode": get_settings().bizatlas_mode,
            "degraded": degraded,
        },
    )

@router.post("/v1/analyze/pipeline")
@observe("api.analyze_pipeline")
async def analyze_pipeline(
    req: AnalyzeRequest, principal: Principal = Depends(guard(Action.ANALYZE))
) -> Envelope[dict]:
    """多 Agent 管线研判：确定性内核 + 分类/规划/研究/写作 Agent。

    返回管线完整产出与可视化执行迹 trace。执行引擎（进程内 / Temporal）由
    `apps.api.app.engine` 决定，**返回契约不随引擎变化**；需要异步拿 workflow_id
    时用 /v1/analyze/pipeline/async。
    """
    try:
        result, engine_name = await engine.run_pipeline(req)
    except engine.EngineError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    degraded = result.get("metrics_count", 0) == 0
    return Envelope(
        ok=True,
        data=result,
        meta={
            "request_id": result.get("task_id"),
            "mode": get_settings().bizatlas_mode,
            "pipeline_mode": result.get("pipeline_mode"),
            "degraded": degraded,
            "engine": engine_name,
        },
    )

@router.post("/v1/analyze/pipeline/async")
async def analyze_pipeline_async(
    req: AnalyzeRequest, principal: Principal = Depends(guard(Action.ANALYZE))
) -> Envelope[dict]:
    """异步研判：立即返回 {workflow_id, status}，客户端轮询 /v1/analyze/pipeline/{workflow_id}。

    仅当启用 Temporal 时可用。长任务且客户端可轮询时优先用这个 —— API 不必挂住连接，
    发版/重启也不会中断在途研判。
    """
    try:
        out, engine_name = await engine.start_pipeline_async(req)
    except engine.EngineError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return Envelope(ok=True, data=out, meta={"engine": engine_name})

@router.get("/v1/analyze/pipeline/stream")
async def analyze_pipeline_stream(
    company_id: str,
    task: str = "analyze_risk",
    fast: bool = False,
    workflow_id: str | None = None,
    request: Request = None,
    principal: Principal = Depends(guard(Action.ANALYZE)),
):
    """多 Agent 管线实时流（SSE）：逐步推送 Agent 状态/事件，收尾附完整 trace。

    前端用 EventSource 订阅（GET，便于经 vite 代理同源）。
    - 空闲 15s 发送注释心跳，避免 nginx 等中间层掐断长连接；
    - fast=true：评分内核跳过 LLM 润色，优先出 grade/score（演示控延迟）；
    - 事件源在 `engine.pipeline_sse_payloads` 里统一（进程内 / Temporal 收尾事件一致）。
    """
    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }

    cancel = threading.Event()

    async def watch_disconnect() -> None:
        """客户端断开（关标签页/断网）后置位取消，别让后台研判白跑到底。"""
        try:
            while not cancel.is_set():
                if request is not None and await request.is_disconnected():
                    cancel.set()
                    return
                await asyncio.sleep(1)
        except Exception:  # noqa: BLE001 — 监听失败不影响主流程
            return

    async def frames():
        watcher = asyncio.create_task(watch_disconnect())
        try:
            async for ev in engine.pipeline_sse_payloads(
                company_id=company_id, task=task, fast=fast, workflow_id=workflow_id,
                cancel=cancel,
            ):
                if cancel.is_set():
                    break
                if isinstance(ev, dict) and ev.get("type") == "error":
                    yield f"event: error\ndata: {json.dumps({'message': ev}, ensure_ascii=False)}\n\n"
                    continue
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        finally:
            watcher.cancel()
        yield "event: end\ndata: {}\n\n"

    return StreamingResponse(frames(), media_type="text/event-stream", headers=headers)


@router.get("/v1/analyze/pipeline/{workflow_id}")
async def analyze_pipeline_status(
    workflow_id: str, principal: Principal = Depends(guard(Action.ANALYZE))
) -> Envelope[dict]:
    """查询 Temporal 研判工作流进度/结果（进度事件供前端渲染）。"""
    try:
        data, engine_name = await engine.pipeline_status(workflow_id)
    except engine.EngineError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return Envelope(ok=True, data=data, meta={"engine": engine_name})

@router.post("/v1/quick/upload-analyze")
async def quick_upload_analyze(
    name: str = Form("上传企业"),
    industry: str = Form(""),
    file: UploadFile = File(...),
    request: Request = None,
    principal: Principal = Depends(guard(Action.DATA_WRITE)),
) -> Envelope[dict]:
    company = repo.create_company(name, industry)
    content = await validate_upload(file, request)
    try:
        ingested = ingest_metrics_file(company["id"], file.filename or "metrics.csv", content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    analyzed = run_analyze(
        AnalyzeRequest(company_id=company["id"], intent="gen_report", template_id="risk_onepager")
    )
    return Envelope(
        ok=True,
        data={"company": company, "ingest": ingested, "analyze": analyzed},
        meta={"degraded": analyzed.get("metrics_count", 0) == 0},
    )

