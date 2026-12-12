"""研判取消：断连后真的停掉后续 Agent，而不是只停转发。

此前的语义是「客户端断开 → 停止转发与入队，后台线程照跑到底」：整条多 Agent
管线（分类/规划/研究/写作，含逐 Agent 的 LLM 调用）会白跑完。现在把取消令牌
传进管线，在阶段边界抛 `Cancelled`。

限制要写明白：单次 LLM/HTTP 调用不可中断，所以最坏情况是「当前这步跑完再停」。
"""
from __future__ import annotations

import threading
from typing import Any

import pytest
from bizatlas.contracts.models import AnalyzeRequest
from bizatlas.orchestrator.cancel import Cancelled, cancelled_fn, raise_if_cancelled
from bizatlas.orchestrator.stream import stream_analysis_pipeline


def _req(company: str = "risky") -> AnalyzeRequest:
    return AnalyzeRequest(company_id=company, intent="analyze_risk", options={"fast": True})


def test_raise_if_cancelled_is_noop_without_token():
    raise_if_cancelled(None)
    assert cancelled_fn(None)() is False


def test_raise_if_cancelled_raises():
    ev = threading.Event()
    ev.set()
    with pytest.raises(Cancelled):
        raise_if_cancelled(ev)
    assert cancelled_fn(ev)() is True


def test_stream_aborts_before_scoring_when_already_cancelled():
    ev = threading.Event()
    ev.set()
    gen = stream_analysis_pipeline(_req(), cancel=ev)
    with pytest.raises(Cancelled):
        next(gen)


def test_stream_stops_after_current_stage(monkeypatch):
    """取消晚于评分阶段：评分跑完，但后续 Agent 一个都不应被调用。"""
    import bizatlas.orchestrator.stream as stream_mod

    called: list[str] = []

    def _spy(name, fn):
        def wrapper(*a, **kw):
            called.append(name)
            return fn(*a, **kw)

        return wrapper

    monkeypatch.setattr(stream_mod, "classify_company", _spy("classify", stream_mod.classify_company))
    monkeypatch.setattr(stream_mod, "plan_research", _spy("plan", stream_mod.plan_research))
    monkeypatch.setattr(stream_mod, "research", _spy("research", stream_mod.research))
    monkeypatch.setattr(stream_mod, "write_report", _spy("write", stream_mod.write_report))

    ev = threading.Event()
    gen = stream_analysis_pipeline(_req(), cancel=ev)
    # 消费到评分结束（agent_done scoring），然后置位取消
    for event in gen:
        if event.get("type") == "agent_done" and event.get("role") == "scoring":
            ev.set()
            break
    with pytest.raises(Cancelled):
        for _ in gen:
            pass
    assert called == [], f"取消后仍调用了后续 Agent：{called}"


def test_pipeline_aborts_at_boundary():
    from bizatlas.agents.pipeline import run_analysis_pipeline

    ev = threading.Event()
    ev.set()
    with pytest.raises(Cancelled):
        run_analysis_pipeline(_req(), cancel=ev)


def test_pipeline_runs_normally_without_token():
    from bizatlas.agents.pipeline import run_analysis_pipeline

    out = run_analysis_pipeline(_req())
    assert out["pipeline_status"] == "succeeded"
    assert out["risk"]["grade"]


@pytest.mark.anyio
async def test_engine_sse_stops_polling_on_cancel():
    """断连后事件源必须尽快返回，不能等后台跑完才收尾。"""
    import asyncio

    from apps.api.app import engine

    ev = threading.Event()

    def _slow_stream(req, *, cancel=None):
        # 模拟一个正在长调用里的 Agent：不产事件、也不看令牌
        import time

        time.sleep(1.5)
        yield {"type": "done"}

    req = _req()
    ev.set()
    started = asyncio.get_event_loop().time()
    got: list[Any] = []
    async for item in engine._inprocess_events(req, _slow_stream, cancel=ev):
        got.append(item)
    elapsed = asyncio.get_event_loop().time() - started
    assert got == []
    assert elapsed < 1.0, f"断连后应在心跳周期内收尾，实际等待 {elapsed:.2f}s"
