from __future__ import annotations

import time

from bizatlas.config import get_settings
from bizatlas.contracts.models import Envelope, HealthData
from bizatlas.data.db import get_connection
from bizatlas.data.registry import provider_health_list
from bizatlas.ingest.fixtures import list_fixtures
from bizatlas.llm.client import llm_configured
from bizatlas.observability.metrics import default_metrics
from bizatlas.rules.store import load_all_rules
from bizatlas.service.health import liveness, readiness
from fastapi import APIRouter, Response
from fastapi.responses import PlainTextResponse

from apps.api.app.meta import API_VERSION

router = APIRouter()

@router.get("/v1/healthz")
def healthz() -> dict:
    # liveness 探针：不查 DB/外部依赖，供 k8s/systemd 存活检测（公开，见 _PUBLIC_PATHS）。
    return {"status": "ok", "service": "bizatlas", "version": API_VERSION, "time": time.time()}

@router.get("/v1/health")
def health() -> Envelope[HealthData]:
    db_ok = False
    try:
        # 探活只做一句只读查询：init_db 会跑整套 DDL 与迁移，绝不能挂在每次健康检查上
        # （探针 10s 一次 = 每分钟全量 DDL，还会和写入抢锁）。
        get_connection().execute("SELECT 1").fetchone()
        db_ok = True
    except Exception:  # noqa: BLE001
        db_ok = False

    data = HealthData(
        mode=get_settings().bizatlas_mode,
        providers=provider_health_list(),
        db_ok=db_ok,
        rules_loaded=len(load_all_rules()),
        llm_configured=llm_configured(),
        llm_model=get_settings().llm_model if llm_configured() else "",
    )
    return Envelope(
        ok=True,
        data=data,
        meta={"request_id": "health", "mode": get_settings().bizatlas_mode, "degraded": False},
    )

@router.get("/v1/fixtures")
def fixtures() -> Envelope[list[str]]:
    return Envelope(ok=True, data=list_fixtures(), meta={"mode": get_settings().bizatlas_mode})

@router.get("/v1/health/live")
def health_live() -> Envelope[dict]:
    return Envelope(ok=True, data=liveness(), meta={"mode": get_settings().bizatlas_mode})

@router.get("/v1/health/ready")
def health_ready() -> Envelope[dict]:
    data = readiness()
    return Envelope(ok=data["status"] == "ok", data=data, meta={"mode": get_settings().bizatlas_mode})

@router.get("/v1/metrics")
def metrics(fmt: str = "prometheus") -> Response:
    """可观测指标：默认 Prometheus 文本格式，?fmt=json 返回结构化快照。"""
    m = default_metrics()
    if fmt == "json":
        from fastapi.responses import JSONResponse

        return JSONResponse(m.snapshot())

    return PlainTextResponse(m.as_prometheus(), media_type="text/plain; version=0.0.4")

