"""执行引擎适配层：进程内 / Temporal 两条路径的契约必须一致。"""
from __future__ import annotations

import pytest
from bizatlas.config import get_settings
from bizatlas.contracts.models import AnalyzeRequest

from apps.api.app import engine

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _schema():
    from bizatlas.data.db import init_db

    init_db()


def _set_temporal(on: bool) -> None:
    get_settings().bizatlas_temporal_enabled = on


@pytest.fixture(autouse=True)
def _restore_flag():
    before = get_settings().bizatlas_temporal_enabled
    yield
    _set_temporal(before)


async def test_inprocess_pipeline_carries_engine_label_and_trace():
    _set_temporal(False)
    data, name = await engine.run_pipeline(AnalyzeRequest(company_id="risky", intent="gen_report"))
    assert name == "in-process"
    assert "trace" in data and data["trace"]
    assert data["metrics_count"] > 0


async def test_inprocess_unknown_company_is_404():
    _set_temporal(False)
    with pytest.raises(engine.EngineError) as info:
        await engine.run_pipeline(AnalyzeRequest(company_id="no-such-co", intent="gen_report"))
    assert info.value.status_code == 404


async def test_async_start_requires_temporal():
    _set_temporal(False)
    with pytest.raises(engine.EngineError) as info:
        await engine.start_pipeline_async(AnalyzeRequest(company_id="risky", intent="gen_report"))
    assert info.value.status_code == 404
    assert "Temporal" in info.value.detail


async def test_temporal_pipeline_uses_gateway(monkeypatch):
    from apps.api.app import temporal_gateway

    async def fake_wait(payload):
        return {"task_id": "wf-1", "metrics_count": 3, "pipeline_mode": "temporal"}

    monkeypatch.setattr(temporal_gateway, "start_pipeline_and_wait", fake_wait)
    _set_temporal(True)
    data, name = await engine.run_pipeline(AnalyzeRequest(company_id="risky", intent="gen_report"))
    assert name == "temporal"
    assert data["task_id"] == "wf-1"


async def test_temporal_not_found_maps_to_404(monkeypatch):
    from apps.api.app import temporal_gateway

    async def boom(payload):
        raise RuntimeError("company not found: x")

    monkeypatch.setattr(temporal_gateway, "start_pipeline_and_wait", boom)
    _set_temporal(True)
    with pytest.raises(engine.EngineError) as info:
        await engine.run_pipeline(AnalyzeRequest(company_id="x", intent="gen_report"))
    assert info.value.status_code == 404


async def test_advance_conflict_status_is_shared_by_both_engines(monkeypatch):
    """提交前置条件不满足 → 409，这条判定只应有一份。"""
    from apps.api.app import temporal_gateway

    async def boom(*args, **kwargs):
        raise ValueError("请先补齐资料再提交（confirm=true）")

    monkeypatch.setattr(temporal_gateway, "advance_due_diligence_wf", boom)
    _set_temporal(True)
    with pytest.raises(engine.EngineError) as info:
        await engine.dd_advance("w-1", action="submit", confirm=False, manual_flags=None, actor="u")
    assert info.value.status_code == 409


def test_stream_route_is_not_shadowed():
    """`/pipeline/stream` 不能被 `/{workflow_id}` 吃掉：真实请求应拿到事件流而不是 404。"""
    from fastapi.testclient import TestClient

    from apps.api.app.main import app

    _set_temporal(False)
    with TestClient(app) as client:
        resp = client.get(
            "/v1/analyze/pipeline/stream",
            params={"company_id": "risky", "fast": "true"},
        )
    assert resp.status_code == 200, resp.text[:200]
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert "event: end" in resp.text


async def test_sse_cancel_stops_forwarding():
    """客户端断开后取消：不再继续转发后续事件（避免无人消费的队列堆积）。"""
    import threading

    from bizatlas.orchestrator.stream import stream_analysis_pipeline

    cancel = threading.Event()

    async def fake_stream(req):
        for i in range(50):
            if i == 3:
                cancel.set()
            yield {"type": "stage", "i": i}

    req = AnalyzeRequest(company_id="risky", intent="gen_report")
    seen = []
    async for ev in engine._inprocess_events(req, fake_stream, cancel=cancel):
        seen.append(ev)
    assert len(seen) <= 5, seen
    # 真实现仍可用（保持签名兼容）
    assert callable(stream_analysis_pipeline)
