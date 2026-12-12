"""研判 / 尽调的「执行引擎」适配层。

背景：路由里原先 8 处 `if settings.bizatlas_temporal_enabled:` 各写一遍 try/except
与 meta 拼接，两条路径的行为（404/409 判定、meta 字段、返回结构）只能靠人肉保持
一致。这里把它们收成一个入口：

- 开关判断只出现在本模块；
- 错误统一成 `EngineError(status_code, detail)`，路由只做一次 `except` 转换；
- 返回值固定 `(data, engine_label)`，路由拼 meta 不用再记「哪条路径带引擎名」。

Temporal 关闭时全部落回进程内实现，行为与拆分前一致。
"""

from __future__ import annotations

import threading
from typing import Any, AsyncIterator

from bizatlas.config import get_settings
from bizatlas.contracts.models import AnalyzeRequest


class EngineError(Exception):
    """执行引擎层面的可映射错误：路由据此产出 HTTP 状态码。"""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def temporal_enabled() -> bool:
    return bool(get_settings().bizatlas_temporal_enabled)


def _is_not_found(exc: Exception) -> bool:
    return "not found" in str(exc).lower() or "不存在" in str(exc)


def _advance_conflict(exc: Exception) -> int:
    """提交环节的前置条件不满足 → 409，其余按请求错误 400。"""
    text = str(exc)
    if "confirm" in text or "齐套" in text or "先" in text:
        return 409
    return 400


# ── 多 Agent 管线 ──────────────────────────────────────────────


async def run_pipeline(req: AnalyzeRequest) -> tuple[dict[str, Any], str]:
    """同步跑完管线并返回完整产出（含 trace），HTTP 请求期间等待。"""
    if temporal_enabled():
        from apps.api.app.temporal_gateway import start_pipeline_and_wait

        try:
            result = await start_pipeline_and_wait(req.model_dump())
        except Exception as exc:  # noqa: BLE001
            if _is_not_found(exc):
                raise EngineError(404, str(exc)) from exc
            raise
        return result, "temporal"

    from bizatlas.agents.pipeline import run_analysis_pipeline
    from bizatlas.orchestrator.trace import build_trace

    try:
        result = run_analysis_pipeline(req)
    except ValueError as exc:
        raise EngineError(404, str(exc)) from exc
    return {**result, "trace": build_trace(result)}, "in-process"


async def start_pipeline_async(req: AnalyzeRequest) -> tuple[dict[str, Any], str]:
    """异步启动：立刻拿 workflow_id。仅 Temporal 路径支持。"""
    if not temporal_enabled():
        raise EngineError(404, "Temporal 编排未启用（BIZATLAS_TEMPORAL_ENABLED=false）")
    from apps.api.app.temporal_gateway import start_pipeline

    return await start_pipeline(req.model_dump()), "temporal"


async def pipeline_status(workflow_id: str) -> tuple[dict[str, Any], str]:
    if not temporal_enabled():
        raise EngineError(404, "Temporal 编排未启用（BIZATLAS_TEMPORAL_ENABLED=false）")
    from apps.api.app.temporal_gateway import get_pipeline

    try:
        return await get_pipeline(workflow_id), "temporal"
    except Exception as exc:  # noqa: BLE001
        raise EngineError(404, str(exc)) from exc


async def pipeline_sse_payloads(
    *,
    company_id: str,
    task: str,
    fast: bool,
    workflow_id: str | None = None,
    cancel: "threading.Event | None" = None,
) -> AsyncIterator[dict[str, Any]]:
    """SSE 事件源（统一产出 dict，路由只负责套 `data: ` 帧）。

    两条路径的收尾事件已对齐为 `{"type": "done", "trace": ...}`。
    """
    options = {"skip_polish": fast, "fast": fast, "include_stress": not fast}

    if temporal_enabled():
        from apps.api.app.temporal_gateway import start_pipeline, stream_pipeline_events

        wid = workflow_id
        if not wid:
            out = await start_pipeline(
                {"company_id": company_id, "intent": task, "options": options}
            )
            wid = out["workflow_id"]
        async for ev in stream_pipeline_events(wid):
            yield ev
        return

    from bizatlas.orchestrator.stream import stream_analysis_pipeline

    req = AnalyzeRequest(company_id=company_id, intent=task, options=options)
    async for ev in _inprocess_events(req, stream_analysis_pipeline, cancel=cancel):
        yield ev


async def _inprocess_events(
    req: AnalyzeRequest,
    stream_fn,
    *,
    cancel: "threading.Event | None" = None,
) -> AsyncIterator[dict[str, Any]]:
    """把同步生成器搬进线程，避免阻塞事件循环；异常统一成 error 事件。

    cancel 被置位（客户端断开）后：1) 停止转发与入队（释放连接侧资源）；
    2) 把令牌传进管线，在阶段边界抛 `Cancelled` 真正停掉后续 Agent
    （单次 LLM 调用不可中断，最坏情况是当前这步跑完）。
    """
    import asyncio
    import contextvars

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    ctx = contextvars.copy_context()

    def _cancelled() -> bool:
        return cancel is not None and cancel.is_set()

    def _run() -> None:
        from bizatlas.orchestrator.cancel import Cancelled

        try:
            for ev in stream_fn(req, cancel=cancel):
                if _cancelled():
                    return
                loop.call_soon_threadsafe(queue.put_nowait, ev)
        except Cancelled:
            # 客户端已断开：不再产事件，也不再进入下一个 Agent
            return
        except Exception as exc:  # noqa: BLE001
            import logging

            logging.getLogger("bizatlas.engine").exception("研判流式任务失败")
            loop.call_soon_threadsafe(
                queue.put_nowait,
                {
                    "type": "error",
                    "error": "ANALYSIS_FAILED",
                    "message": "研判失败，请稍后重试",
                    "cause": type(exc).__name__,
                },
            )
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    ctx.run(lambda: loop.run_in_executor(None, _run))
    while True:
        if _cancelled():
            return
        try:
            # 带超时等待：断连时即便后台还在长调用里，也能在一个心跳周期内收尾，
            # 而不是干等到下一个事件到来才发现没人要了。
            ev = await asyncio.wait_for(queue.get(), timeout=1.0)
        except TimeoutError:
            continue
        if ev is None or _cancelled():
            return
        yield ev


# ── 贷前尽调工作流 ────────────────────────────────────────────


async def dd_start(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    if temporal_enabled():
        from apps.api.app.temporal_gateway import start_due_diligence_wf

        try:
            return await start_due_diligence_wf(payload), "temporal"
        except (ValueError, FileNotFoundError) as exc:
            raise EngineError(400, str(exc)) from exc

    from bizatlas.workflow.due_diligence import start_due_diligence

    try:
        data = start_due_diligence(
            company_id=payload.get("company_id"),
            fixture_id=payload.get("fixture_id"),
            name=payload.get("name"),
            industry=payload.get("industry") or "",
        )
    except (ValueError, FileNotFoundError) as exc:
        raise EngineError(400, str(exc)) from exc
    return data, "in-process"


async def dd_get(workflow_id: str) -> tuple[dict[str, Any], str]:
    if temporal_enabled():
        from apps.api.app.temporal_gateway import get_due_diligence_wf

        try:
            return await get_due_diligence_wf(workflow_id), "temporal"
        except Exception as exc:  # noqa: BLE001
            raise EngineError(404, str(exc)) from exc

    from bizatlas.workflow.due_diligence import get_due_diligence

    try:
        return get_due_diligence(workflow_id), "in-process"
    except ValueError as exc:
        raise EngineError(404, str(exc)) from exc


async def dd_advance(
    workflow_id: str,
    *,
    action: str,
    confirm: bool,
    manual_flags: dict[str, bool] | None,
    actor: str,
) -> tuple[dict[str, Any], str]:
    if temporal_enabled():
        from apps.api.app.temporal_gateway import advance_due_diligence_wf

        try:
            data = await advance_due_diligence_wf(
                workflow_id,
                action=action,
                confirm=confirm,
                manual_flags=manual_flags,
                actor=actor,
            )
            return data, "temporal"
        except Exception as exc:  # noqa: BLE001
            raise EngineError(_advance_conflict(exc), str(exc)) from exc

    from bizatlas.workflow.due_diligence import advance_due_diligence

    try:
        data = advance_due_diligence(
            workflow_id,
            action=action,
            confirm=confirm,
            manual_flags=manual_flags,
            actor=actor,
        )
    except ValueError as exc:
        raise EngineError(_advance_conflict(exc), str(exc)) from exc
    return data, "in-process"


async def dd_review(
    workflow_id: str, *, decision: str, comment: str, reviewer: str
) -> tuple[dict[str, Any], str]:
    if temporal_enabled():
        from apps.api.app.temporal_gateway import review_due_diligence_wf

        try:
            return (
                await review_due_diligence_wf(
                    workflow_id, decision=decision, comment=comment, reviewer=reviewer
                ),
                "temporal",
            )
        except Exception as exc:  # noqa: BLE001
            raise EngineError(404, str(exc)) from exc

    from bizatlas.workflow.due_diligence import review_due_diligence

    try:
        return (
            review_due_diligence(
                workflow_id, reviewer=reviewer, decision=decision, comment=comment
            ),
            "in-process",
        )
    except ValueError as exc:
        raise EngineError(404, str(exc)) from exc
